"""把本地文件上传到自己的 115。先按 SHA1 秒传，未命中再走 OSS 分片。"""

import base64
import hashlib
import hmac
import json
import time
import xml.etree.ElementTree as ET
from email.utils import formatdate
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests

from .pan115_cipher import decode_upload_response, make_upload_payload

UPLOAD_APP_VERSION = "36.2.28"
UPLOAD_BASE = "https://uplb.115.com"
OSS_BUCKET = "fhnfile"
OSS_ENDPOINT = "https://oss-cn-shenzhen.aliyuncs.com"
OSS_MIN_PART = 100 * 1024
PART_SIZE = 10 * 1024 * 1024
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)
CLIENT_UA = (
    f"Mozilla/5.0 115disk/{UPLOAD_APP_VERSION} "
    f"115Browser/{UPLOAD_APP_VERSION} "
    f"115wangpan_android/{UPLOAD_APP_VERSION}"
)

_user_cache = {}


class UploadRateLimited(Exception):
    """115 上传接口限流。调用方应停下后续文件。"""


class UploadFailed(Exception):
    pass


def _session():
    session = requests.Session()
    session.trust_env = False
    return session


def _decode_body(content):
    raw = content or b""
    stripped = raw.lstrip()
    if stripped.startswith(b"{") or stripped.startswith(b"["):
        payload = json.loads(raw.decode("utf-8"))
        return payload if isinstance(payload, dict) else {}
    return decode_upload_response(raw)


def _xml_text(root, name):
    for node in root.iter():
        if str(node.tag).split("}")[-1] == name:
            return node.text or ""
    return ""


def get_upload_info(cookie, http=None):
    cookie = str(cookie or "").strip()
    if not cookie:
        raise UploadFailed("115 Cookie 未配置")
    cached = _user_cache.get(cookie)
    if cached and cached[0] > time.time():
        return cached[1], cached[2]
    getter = http or _session()
    response = getter.get(
        "https://proapi.115.com/app/uploadinfo",
        headers={"Cookie": cookie, "User-Agent": BROWSER_UA, "Referer": "https://115.com/"},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json() if response.content else {}
    data = payload if isinstance(payload, dict) else {}
    nested = data.get("data") if isinstance(data.get("data"), dict) else {}
    userid = int(data.get("user_id") or data.get("userid") or nested.get("user_id") or nested.get("userid") or 0)
    userkey = str(data.get("userkey") or data.get("user_key") or nested.get("userkey") or nested.get("user_key") or "").strip()
    if not userid or not userkey:
        raise UploadFailed("115 登录已失效，请更新 Cookie 后重试")
    _user_cache[cookie] = (time.time() + 6 * 3600, userid, userkey)
    return userid, userkey


def _init_upload(cookie, userid, userkey, payload, http=None):
    packed = make_upload_payload({
        "userid": userid,
        "userkey": userkey,
        "appversion": UPLOAD_APP_VERSION,
        "appid": 0,
        "topupload": "true",
        **payload,
    })
    poster = http or _session()
    response = poster.post(
        f"{UPLOAD_BASE}/4.0/initupload.php",
        params=packed["params"],
        data=packed["data"],
        headers={
            "Cookie": cookie,
            "content-type": "application/x-www-form-urlencoded",
            "user-agent": CLIENT_UA,
            "Referer": "https://115.com/",
        },
        timeout=60,
    )
    if response.status_code in (405, 429):
        raise UploadRateLimited(f"115 上传接口限流（HTTP {response.status_code}）")
    response.raise_for_status()
    try:
        return _decode_body(response.content)
    except (ValueError, json.JSONDecodeError) as exc:
        raise UploadFailed("115 上传响应无法解析，请稍后重试") from exc


def _fields(resp):
    flat = dict(resp or {})
    nested = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else {}
    for key in ("status", "pickcode", "pick_code", "bucket", "object", "callback", "sign_key", "sign_check"):
        flat.setdefault(key, nested.get(key))
    return flat


def _error_text(resp):
    message = str((resp or {}).get("error_msg") or (resp or {}).get("msg") or (resp or {}).get("error") or "").strip()
    status = int(_fields(resp).get("status") or 0)
    if status == 7 or "二次验证" in message:
        return "115 账号开启了二次验证，无法自动完成上传"
    if "频繁" in message or "风控" in message or "稍后" in message:
        return "115 操作过于频繁，请稍后再试"
    if "登录" in message or "权限" in message:
        return "115 登录已失效，请更新 Cookie 后重试"
    return message or "115 上传失败，请稍后重试"


def _sign_range(path, sign_check):
    try:
        start_text, end_text = str(sign_check).split("-", 1)
        start, end = int(start_text), int(end_text)
    except (TypeError, ValueError) as exc:
        raise UploadFailed("115 二次验证参数无效") from exc
    length = end - start + 1
    if start < 0 or length <= 0:
        raise UploadFailed("115 二次验证参数无效")
    with open(path, "rb") as handle:
        handle.seek(start)
        data = handle.read(length)
    if len(data) != length:
        raise UploadFailed("115 二次验证读取文件片段失败")
    return hashlib.sha1(data).hexdigest().upper()


def _get_token(cookie, http=None):
    getter = http or _session()
    response = getter.get(
        f"{UPLOAD_BASE}/3.0/gettoken.php",
        headers={"Cookie": cookie, "User-Agent": CLIENT_UA, "Referer": "https://115.com/"},
        timeout=30,
    )
    if response.status_code in (405, 429):
        raise UploadRateLimited(f"115 token 接口限流（HTTP {response.status_code}）")
    response.raise_for_status()
    token = response.json()
    if not isinstance(token, dict) or not token.get("AccessKeyId"):
        raise UploadFailed("115 上传凭证获取失败")
    return token


def _oss_url(bucket, key):
    host = OSS_ENDPOINT.replace("https://", "").rstrip("/")
    return f"https://{bucket}.{host}/{key}"


def _oss_sign(token, method, url, extra=None):
    parsed = urlsplit(url)
    bucket = (parsed.hostname or "").partition(".")[0]
    headers = {str(key).lower(): str(value) for key, value in (extra or {}).items()}
    headers["x-oss-security-token"] = str(token["SecurityToken"])
    date = headers["date"] = formatdate(usegmt=True)
    sub_keys = ("uploads", "sequential", "partNumber", "uploadId")
    query_items = [(key, value) for key, value in parse_qsl(parsed.query or "") if key in sub_keys]
    query = urlencode(sorted(query_items))
    if query:
        query = "?" + query
    canonical = (
        f"{method.upper()}\n"
        f"{headers.get('content-md5', '')}\n"
        f"{headers.get('content-type', '')}\n"
        f"{date}\n"
        + "\n".join(f"{key}:{value}" for key, value in sorted(headers.items()) if key.startswith("x-oss-"))
        + f"\n/{bucket}{parsed.path or '/'}{query}"
    )
    signature = base64.b64encode(
        hmac.new(str(token["AccessKeySecret"]).encode("utf-8"), canonical.encode("utf-8"), hashlib.sha1).digest()
    ).decode("ascii")
    headers["authorization"] = f"OSS {token['AccessKeyId']}:{signature}"
    return headers


def _oss_request(token, method, url, data=None, headers=None, timeout=120, http=None):
    signed = _oss_sign(token, method, url, headers or {})
    sender = http or _session()
    response = sender.request(method, url, data=data, headers=signed, timeout=timeout)
    if response.status_code in (405, 429):
        raise UploadRateLimited(f"115 上传限流（OSS HTTP {response.status_code}）")
    return response


def _callback_headers(callback):
    callback = callback if isinstance(callback, dict) else {}
    return {
        "x-oss-callback": base64.b64encode(str(callback.get("callback") or "").encode("utf-8")).decode("ascii"),
        "x-oss-callback-var": base64.b64encode(str(callback.get("callback_var") or "").encode("utf-8")).decode("ascii"),
    }


def _file_sha1(path, known):
    file_sha1 = str(known or "").strip().upper()
    if file_sha1:
        return file_sha1
    hasher = hashlib.sha1()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().upper()


def upload_file(cookie, path, filename, target_dir_id, sha1="", size=-1, progress_cb=None, cancel_check=None, http=None):
    """上传一个本地文件。秒传命中时不再把内容传到 115。"""
    cookie = str(cookie or "").strip()
    filename = str(filename or "").strip()
    if not cookie:
        raise UploadFailed("115 Cookie 未配置")
    if not filename:
        raise UploadFailed("上传文件名为空")
    total = int(size if size is not None and int(size) >= 0 else -1)
    if total < 0:
        import os
        total = os.path.getsize(path)
    file_sha1 = _file_sha1(path, sha1)
    userid, userkey = get_upload_info(cookie, http)
    base_payload = {
        "fileid": file_sha1,
        "filename": filename,
        "filesize": total,
        "target": f"U_1_{str(target_dir_id or '0')}",
        "path": "",
    }
    resp = _init_upload(cookie, userid, userkey, base_payload, http)
    if not resp.get("state", True) and "status" not in resp and "status" not in (resp.get("data") or {}):
        raise UploadFailed(_error_text(resp))
    fields = _fields(resp)
    status = int(fields.get("status") or 0)
    if status == 7:
        sign_check = str(fields.get("sign_check") or "")
        if not sign_check:
            raise UploadFailed("115 账号开启了二次验证，无法自动完成上传")
        payload = dict(base_payload)
        payload["sign_key"] = str(fields.get("sign_key") or "")
        payload["sign_val"] = _sign_range(path, sign_check)
        resp = _init_upload(cookie, userid, userkey, payload, http)
        fields = _fields(resp)
        status = int(fields.get("status") or 0)
        if status == 7:
            raise UploadFailed("115 账号开启了二次验证，无法自动完成上传")
    if status == 2:
        if progress_cb:
            progress_cb(total, total)
        return {"status": "rapid", "message": "秒传命中", "sha1": file_sha1, "size": total}
    if status != 1:
        raise UploadFailed(_error_text(resp))

    bucket = str(fields.get("bucket") or OSS_BUCKET)
    key = str(fields.get("object") or "")
    callback = fields.get("callback") or {}
    if not key:
        raise UploadFailed("115 上传配置缺失")
    token = _get_token(cookie, http)
    part_size = max(PART_SIZE, OSS_MIN_PART)

    def cancelled():
        return bool(cancel_check and cancel_check())

    if cancelled():
        raise UploadFailed("上传已取消")
    with open(path, "rb") as handle:
        if total <= part_size:
            payload = handle.read(total)
            if len(payload) != total:
                raise UploadFailed("读取上传数据不完整")
            if progress_cb:
                progress_cb(0, total)
            response = _oss_request(
                token, "PUT", _oss_url(bucket, key), data=payload,
                headers=_callback_headers(callback), http=http,
            )
            if response.status_code >= 300:
                raise UploadFailed(f"115 上传失败（OSS HTTP {response.status_code}）")
            if progress_cb:
                progress_cb(total, total)
        else:
            init_url = _oss_url(bucket, key) + "?sequential=1&uploads=1"
            response = _oss_request(token, "POST", init_url, http=http)
            if response.status_code >= 300:
                raise UploadFailed(f"115 分片上传初始化失败（OSS HTTP {response.status_code}）")
            try:
                root = ET.fromstring(response.content)
            except ET.ParseError as exc:
                raise UploadFailed("115 分片上传初始化响应解析失败") from exc
            upload_id = _xml_text(root, "UploadId").strip()
            if not upload_id:
                raise UploadFailed("115 分片上传初始化未返回 UploadId")
            parts = []
            number = 1
            sent = 0
            if progress_cb:
                progress_cb(0, total)
            while True:
                if cancelled():
                    raise UploadFailed("上传已取消")
                chunk = handle.read(part_size)
                if not chunk:
                    break
                part_url = f"{_oss_url(bucket, key)}?partNumber={number}&uploadId={upload_id}"
                part_resp = _oss_request(token, "PUT", part_url, data=chunk, http=http)
                if part_resp.status_code >= 300:
                    raise UploadFailed(f"115 分片 {number} 上传失败（OSS HTTP {part_resp.status_code}）")
                etag = (part_resp.headers.get("ETag") or "").strip().strip('"')
                if not etag:
                    raise UploadFailed(f"115 分片 {number} 上传未返回 ETag")
                parts.append({"PartNumber": number, "ETag": etag})
                sent += len(chunk)
                number += 1
                if progress_cb:
                    progress_cb(sent, total)
            body = b"<CompleteMultipartUpload>" + b"".join(
                f"<Part><PartNumber>{item['PartNumber']}</PartNumber><ETag>{item['ETag']}</ETag></Part>".encode("ascii")
                for item in parts
            ) + b"</CompleteMultipartUpload>"
            done_headers = _callback_headers(callback)
            done_headers["content-type"] = "text/xml"
            done = _oss_request(
                token, "POST", f"{_oss_url(bucket, key)}?uploadId={upload_id}",
                data=body, headers=done_headers, http=http,
            )
            if done.status_code >= 300:
                raise UploadFailed(f"115 分片上传合并失败（OSS HTTP {done.status_code}）")
    return {"status": "uploaded", "message": "上传完成", "sha1": file_sha1, "size": total}
