"""读取 115 分享目录，供命名预览、转存和跨集补全使用。"""

import copy
import re
import threading
import time
import urllib.parse
from typing import Callable, Dict, List, Optional

_SHARE_HOSTS = ("115.com", "115cdn.com", "anxia.com")
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/107.0.0.0 Safari/537.36 "
    "MicroMessenger/6.8.0(0x16080000) NetType/WIFI MiniProgramEnv/Mac "
    "MacWechat/WMPF MacWechat/3.8.9(0x13080910) XWEB/1227"
)
_REFERER = "https://115.com/"
_PAGE_LIMIT = 200
_MAX_PAGES = 40

_lock = threading.Lock()
_last_request_at = 0.0
_cache: Dict[str, tuple] = {}


def is_115_share_url(url: str) -> bool:
    text = str(url or "").lower()
    return any(host in text for host in _SHARE_HOSTS)


def parse_115_share_url(url: str) -> Dict[str, object]:
    raw = str(url or "").strip()
    if raw and not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    parsed = urllib.parse.urlsplit(raw)
    match = None
    import re
    match = re.search(r"/s/([A-Za-z0-9]+)", parsed.path or "", flags=re.IGNORECASE)
    share_code = match.group(1) if match else ""
    query = {
        str(key or "").lower(): values
        for key, values in urllib.parse.parse_qs(parsed.query, keep_blank_values=False).items()
    }
    receive_code = ""
    for key in ("password", "pwd", "receive_code", "access_code", "passcode", "code"):
        values = query.get(key) or []
        if values and str(values[0]).strip():
            receive_code = str(values[0]).strip()
            break
    if not receive_code:
        receive_code = urllib.parse.unquote(parsed.fragment or "").strip()
        if receive_code.startswith("list/share"):
            receive_code = ""
    paths = _parse_folder_paths(parsed.fragment or "")
    cid = paths[-1]["fid"] if paths else "0"
    return {
        "share_code": share_code,
        "receive_code": receive_code,
        "cid": cid,
        "paths": paths,
    }


def _parse_folder_paths(fragment: str) -> List[Dict[str, str]]:
    text = str(fragment or "")
    marker = "list/share/"
    if marker not in text:
        return []
    rest = text.split(marker, 1)[1]
    paths = []
    for part in rest.split("/"):
        if not part or "-" not in part:
            continue
        cid, name = part.split("-", 1)
        cid = urllib.parse.unquote(cid).strip()
        if not cid:
            continue
        paths.append({"fid": cid, "name": urllib.parse.unquote(name)})
    return paths


def _to_updated_at_ms(value) -> int:
    text = str(value or "").strip()
    if not text:
        return 0
    if text.isdigit():
        number = int(text)
        return number if number > 10_000_000_000 else number * 1000
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            from datetime import datetime
            return int(datetime.strptime(text, fmt).timestamp() * 1000)
        except ValueError:
            continue
    return 0


def _throttle(rate_limit_seconds: float) -> None:
    global _last_request_at
    interval = max(0.0, float(rate_limit_seconds or 0))
    if interval <= 0:
        return
    with _lock:
        wait = interval - (time.monotonic() - _last_request_at)
        if wait > 0:
            time.sleep(wait)
        _last_request_at = time.monotonic()


def _cache_get(key: str):
    with _lock:
        item = _cache.get(key)
        if not item:
            return None
        expires_at, payload = item
        if expires_at < time.monotonic():
            _cache.pop(key, None)
            return None
        return payload


def _cache_put(key: str, payload: dict, ttl_seconds: int) -> None:
    ttl = int(ttl_seconds or 0)
    if ttl <= 0:
        return
    with _lock:
        _cache[key] = (time.monotonic() + ttl, payload)


def _default_http_get(url: str, headers: dict, timeout: int) -> dict:
    import requests
    response = requests.get(url, headers=headers, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("115 返回内容不是有效 JSON")
    return payload


def _snap_error(result: dict) -> str:
    detail = (
        str(result.get("error") or "").strip()
        or str(result.get("msg") or "").strip()
        or str(result.get("message") or "").strip()
        or "读取 115 分享内容失败"
    )
    if any(word in detail for word in ("登录", "失效", "未登录", "cookie")):
        return "115 Cookie 已失效，请重新扫码登录"
    if any(word in detail for word in ("频繁", "风控", "稍后", "太快")):
        return "115 请求过于频繁，请稍后再试或把 API 最小间隔调大"
    return detail


def fetch_115_share_detail(
    share_url: str,
    cookie: str,
    rate_limit_seconds: float = 0.35,
    cache_ttl_seconds: int = 60,
    http_get: Optional[Callable] = None,
) -> dict:
    parsed = parse_115_share_url(share_url)
    share_code = str(parsed.get("share_code") or "")
    if not share_code:
        raise RuntimeError("未能识别 115 分享链接")
    cookie = str(cookie or "").strip()
    if not cookie:
        raise RuntimeError("请先在系统配置里扫码登录 115")

    receive_code = str(parsed.get("receive_code") or "")
    cid = str(parsed.get("cid") or "0")
    cache_key = f"{share_code}|{receive_code}|{cid}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return copy.deepcopy(cached)

    getter = http_get or _default_http_get
    headers = {
        "Cookie": cookie,
        "Accept": "application/json, text/plain, */*",
        "Referer": _REFERER,
        "User-Agent": _UA,
    }
    entries: List[dict] = []
    offset = 0
    total = 0
    author_name = ""
    share_title = ""
    shareinfo_size = 0
    for _page in range(_MAX_PAGES):
        query = urllib.parse.urlencode({
            "share_code": share_code,
            "receive_code": receive_code,
            "cid": cid,
            "offset": offset,
            "limit": _PAGE_LIMIT,
            "asc": 1,
            "o": "file_name",
            "format": "json",
        })
        _throttle(rate_limit_seconds)
        result = getter(
            f"https://webapi.115.com/share/snap?{query}",
            headers,
            45,
        )
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        batch = data.get("list") or []
        if not batch and not data.get("shareinfo") and not result.get("state"):
            raise RuntimeError(_snap_error(result))
        shareinfo = data.get("shareinfo") if isinstance(data.get("shareinfo"), dict) else {}
        if not author_name:
            author_name = str(
                shareinfo.get("user_name")
                or shareinfo.get("nick_name")
                or ""
            ).strip()
        if not share_title:
            share_title = str(shareinfo.get("share_title") or "").strip()
        if not shareinfo_size:
            shareinfo_size = _shareinfo_size(shareinfo)
        try:
            total = int(data.get("count") or total or 0)
        except (TypeError, ValueError):
            total = total or 0
        for item in batch:
            if not isinstance(item, dict):
                continue
            fid = str(item.get("fid") or "").strip()
            dir_cid = str(item.get("cid") or "").strip()
            is_dir = not fid
            entry_id = dir_cid if is_dir else fid
            name = str(item.get("n") or item.get("name") or "").strip()
            if not entry_id or not name:
                continue
            try:
                size = int(item.get("s") or item.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            try:
                include_items = int(item.get("fc") or item.get("count") or 0)
            except (TypeError, ValueError):
                include_items = 0
            updated = item.get("te") or item.get("t") or item.get("tp") or ""
            entries.append({
                "fid": entry_id,
                "file_name": name,
                "dir": is_dir,
                "size": size,
                "updated_at": _to_updated_at_ms(updated),
                "include_items": include_items if is_dir else 0,
            })
        if not batch or len(batch) < _PAGE_LIMIT or (total and offset + len(batch) >= total):
            break
        offset += len(batch)

    file_count = sum(1 for item in entries if not item.get("dir"))
    listed_size = sum(int(item.get("size") or 0) for item in entries)
    total_size = shareinfo_size or listed_size
    detail = {
        "list": entries,
        "paths": parsed.get("paths") or [],
        "stoken": "115",
        "author_name": author_name,
        "share_title": share_title,
        "share_file_only_num": file_count,
        "share_has_files": bool(entries),
        "share_total_size": total_size,
    }
    _cache_put(cache_key, copy.deepcopy(detail), cache_ttl_seconds)
    return detail


def _shareinfo_size(shareinfo: dict) -> int:
    if not isinstance(shareinfo, dict):
        return 0
    for key in ("file_size", "share_size", "total_size", "size"):
        try:
            number = int(shareinfo.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return 0


def _headers(cookie: str) -> dict:
    return {
        "Cookie": cookie,
        "Accept": "application/json, text/plain, */*",
        "Referer": _REFERER,
        "Origin": "https://115.com",
        "User-Agent": _UA,
    }


def _default_http_post(url: str, data: dict, headers: dict, timeout: int) -> dict:
    import requests
    response = requests.post(url, data=data, headers=headers, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("115 返回内容不是有效 JSON")
    return payload


def _result_message(result: dict, fallback: str) -> str:
    detail = (
        str(result.get("error") or "").strip()
        or str(result.get("msg") or "").strip()
        or str(result.get("message") or "").strip()
        or fallback
    )
    if any(word in detail for word in ("登录", "失效", "未登录")):
        return "115 Cookie 已失效，请重新扫码登录"
    if any(word in detail for word in ("频繁", "风控", "稍后", "太快")):
        return "115 请求过于频繁，请稍后再试或把 API 最小间隔调大"
    return detail


def _is_duplicate_receive(result: dict) -> bool:
    try:
        errno = int(result.get("errno") or result.get("errNo") or result.get("err_no") or 0)
    except (TypeError, ValueError):
        errno = 0
    if errno == 4100024:
        return True
    text = " ".join(
        str(result.get(key) or "")
        for key in ("error", "msg", "message", "error_msg")
    )
    return any(hint in text for hint in ("文件已接收", "无需重复接收", "已接收"))


def _own_entry_id(value) -> str:
    return str(value or "").strip()


def _own_file_item(item: dict) -> Optional[dict]:
    if not isinstance(item, dict):
        return None
    name = str(item.get("n") or item.get("name") or item.get("file_name") or "").strip()
    if not name:
        return None
    folder_id = _folder_id_of(item)
    updated_at = _to_updated_at_ms(item.get("te") or item.get("t") or item.get("tu") or item.get("tp") or item.get("updated_at"))
    if folder_id:
        try:
            include_items = int(item.get("fc") or item.get("count") or item.get("include_items") or 0)
        except (TypeError, ValueError):
            include_items = 0
        return {
            "fid": folder_id,
            "file_name": name,
            "dir": True,
            "size": 0,
            "include_items": include_items,
            "updated_at": updated_at,
        }
    file_id = _own_entry_id(item.get("fid") or item.get("file_id"))
    if not file_id:
        return None
    try:
        size = int(item.get("s") or item.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return {
        "fid": file_id,
        "file_name": name,
        "dir": False,
        "size": size,
        "updated_at": updated_at,
    }


def _own_paths(raw) -> List[dict]:
    if not isinstance(raw, list):
        return []
    paths = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        fid = _own_entry_id(item.get("cid") or item.get("fid") or item.get("file_id"))
        name = str(item.get("name") or item.get("n") or item.get("file_name") or "").strip()
        if not fid or fid == "0" or name in ("", "根目录", "全部文件"):
            continue
        paths.append({"fid": fid, "name": name})
    return paths


def list_115_own_folder(
    cookie: str,
    cid: str = "0",
    rate_limit_seconds: float = 0.35,
    http_get: Optional[Callable] = None,
) -> dict:
    """读取 115 自己的目录，返回和夸克文件列表相近的文件与面包屑。"""
    cookie = str(cookie or "").strip()
    if not cookie:
        raise RuntimeError("请先在系统配置里扫码登录 115")
    parent = _own_entry_id(cid) or "0"
    if parent == "root":
        parent = "0"
    getter = http_get or _default_http_get
    files = []
    paths = []
    offset = 0
    for _page in range(_MAX_PAGES):
        query = urllib.parse.urlencode({
            "aid": 1,
            "cid": parent,
            "o": "file_name",
            "asc": 1,
            "offset": offset,
            "show_dir": 1,
            "limit": _PAGE_LIMIT,
            "format": "json",
        })
        _throttle(rate_limit_seconds)
        result = getter(f"https://webapi.115.com/files?{query}", _headers(cookie), 45)
        if not isinstance(result, dict) or not result.get("state"):
            detail = _result_message(result if isinstance(result, dict) else {}, "读取 115 目录失败")
            raise RuntimeError(detail)
        if not paths:
            paths = _own_paths(result.get("path"))
        batch = result.get("data") or []
        if not isinstance(batch, list):
            batch = []
        for item in batch:
            mapped = _own_file_item(item)
            if mapped:
                files.append(mapped)
        if len(batch) < _PAGE_LIMIT:
            break
        offset += len(batch)
    return {"files": files, "paths": paths}


_BUSY_HINTS = ("尚未执行完成", "类似任务正在处理", "操作太频繁", "请稍后再试", "稍候再试")
_BUSY_ERRNOS = {990005, 990009, 990019, 590075, 51012}


def _validate_entry_name(value: str, label: str = "名称") -> str:
    name = str(value or "").strip()
    if not name:
        raise RuntimeError(f"{label}不能为空")
    if any(char in name for char in "/\\"):
        raise RuntimeError(f"{label}不能包含 / 或 \\")
    if name in (".", ".."):
        raise RuntimeError(f"{label}不合法")
    if len(name) > 240:
        raise RuntimeError(f"{label}过长")
    return name


def _own_parent_id(value: str) -> str:
    parent = _own_entry_id(value)
    return "0" if parent in ("", "root") else parent


def _mutation_errno(result: dict):
    if not isinstance(result, dict):
        return None
    for key in ("errno", "errNo", "err_no", "errcode"):
        raw = result.get(key)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            return int(float(str(raw)))
        except (TypeError, ValueError):
            continue
    return None


def _is_mutation_success(result: dict) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("state") or result.get("success"):
        return True
    return _mutation_errno(result) == 0


def _is_busy_result(result: dict) -> bool:
    if not isinstance(result, dict):
        return False
    text = " ".join(str(result.get(key) or "") for key in ("error", "msg", "message", "error_msg"))
    if any(hint in text for hint in _BUSY_HINTS):
        return True
    return _mutation_errno(result) in _BUSY_ERRNOS


def _post_with_busy_retry(poster: Callable, url: str, data: dict, headers: dict, timeout: int, rate_limit_seconds: float, retry_delays=None) -> dict:
    delays = (0, 1, 2, 4) if retry_delays is None else tuple(retry_delays)
    last = {}
    for delay in delays:
        if delay:
            time.sleep(delay)
        _throttle(rate_limit_seconds)
        last = poster(url, data, headers, timeout)
        if not isinstance(last, dict):
            raise RuntimeError("115 返回内容不是有效 JSON")
        if _is_mutation_success(last) or not _is_busy_result(last):
            return last
    return last


def _created_folder_id(result: dict) -> str:
    sources = [result]
    data = result.get("data") if isinstance(result, dict) else None
    if isinstance(data, dict):
        sources.append(data)
    for source in sources:
        for key in ("cid", "id", "folder_id", "file_id", "fid"):
            value = _own_entry_id((source or {}).get(key))
            if value and value != "0":
                return value
    return ""


def create_115_folder(
    cookie: str,
    parent_cid: str,
    folder_name: str,
    rate_limit_seconds: float = 0.35,
    http_post: Optional[Callable] = None,
    http_get: Optional[Callable] = None,
    retry_delays=None,
) -> dict:
    cookie = str(cookie or "").strip()
    if not cookie:
        raise RuntimeError("请先在系统配置里扫码登录 115")
    name = _validate_entry_name(folder_name, "文件夹名称")
    parent = _own_parent_id(parent_cid)
    poster = http_post or _default_http_post
    result = _post_with_busy_retry(
        poster,
        "https://webapi.115.com/files/add",
        {"pid": parent, "cname": name},
        _headers(cookie),
        45,
        rate_limit_seconds,
        retry_delays,
    )
    folder_id = _created_folder_id(result)
    if not folder_id:
        listed = list_115_own_folder(cookie, parent, rate_limit_seconds, http_get)
        for item in listed.get("files") or []:
            if item.get("dir") and item.get("file_name") == name:
                folder_id = item.get("fid") or ""
                break
    if not folder_id:
        raise RuntimeError(_result_message(result, "新建文件夹失败"))
    return {
        "fid": folder_id,
        "file_name": name,
        "dir": True,
        "size": 0,
        "include_items": 0,
        "updated_at": int(time.time() * 1000),
    }


def rename_115_entries(
    cookie: str,
    renames: Dict[str, str],
    rate_limit_seconds: float = 0.35,
    http_post: Optional[Callable] = None,
    retry_delays=None,
) -> dict:
    cookie = str(cookie or "").strip()
    if not cookie:
        raise RuntimeError("请先在系统配置里扫码登录 115")
    payload = {}
    for raw_id, raw_name in (renames or {}).items():
        file_id = _own_entry_id(raw_id)
        if not file_id:
            continue
        payload[f"files_new_name[{file_id}]"] = _validate_entry_name(raw_name, "文件名称")
    if not payload:
        raise RuntimeError("没有可重命名的项目")
    poster = http_post or _default_http_post
    result = _post_with_busy_retry(
        poster,
        "https://webapi.115.com/files/batch_rename",
        payload,
        _headers(cookie),
        60,
        rate_limit_seconds,
        retry_delays,
    )
    if not _is_mutation_success(result):
        raise RuntimeError(_result_message(result, "重命名失败"))
    return result


def move_115_entries(
    cookie: str,
    file_ids: List[str],
    target_cid: str,
    rate_limit_seconds: float = 0.35,
    http_post: Optional[Callable] = None,
    retry_delays=None,
) -> dict:
    cookie = str(cookie or "").strip()
    if not cookie:
        raise RuntimeError("请先在系统配置里扫码登录 115")
    ids = []
    seen = set()
    for raw_id in file_ids or []:
        file_id = _own_entry_id(raw_id)
        if not file_id or file_id in seen:
            continue
        seen.add(file_id)
        ids.append(file_id)
    if not ids:
        raise RuntimeError("请选择要移动的项目")
    target = _own_parent_id(target_cid)
    if target in ids:
        raise RuntimeError("不能将文件夹移动到自身")
    payload = {"pid": target, "move_proid": str(int(time.time() * 1000))}
    for index, file_id in enumerate(ids):
        payload[f"fid[{index}]"] = file_id
    poster = http_post or _default_http_post
    result = _post_with_busy_retry(
        poster,
        "https://webapi.115.com/files/move",
        payload,
        _headers(cookie),
        60,
        rate_limit_seconds,
        retry_delays,
    )
    if not _is_mutation_success(result):
        raise RuntimeError(_result_message(result, "移动失败"))
    return {"moved": len(ids), "target_cid": target}


def delete_115_entries(
    cookie: str,
    file_ids: List[str],
    parent_cid: str = "",
    rate_limit_seconds: float = 0.35,
    http_post: Optional[Callable] = None,
    http_get: Optional[Callable] = None,
    retry_delays=None,
) -> dict:
    cookie = str(cookie or "").strip()
    if not cookie:
        raise RuntimeError("请先在系统配置里扫码登录 115")
    ids = []
    seen = set()
    for raw_id in file_ids or []:
        file_id = _own_entry_id(raw_id)
        if not file_id or file_id in seen:
            continue
        seen.add(file_id)
        ids.append(file_id)
    if not ids:
        raise RuntimeError("请选择要删除的项目")
    payload = {"ignore_warn": "1"}
    parent = _own_entry_id(parent_cid)
    if parent and parent not in ("0", "root"):
        payload["pid"] = parent
    for index, file_id in enumerate(ids):
        payload[f"fid[{index}]"] = file_id
    poster = http_post or _default_http_post
    result = _post_with_busy_retry(
        poster,
        "https://webapi.115.com/rb/delete",
        payload,
        _headers(cookie),
        60,
        rate_limit_seconds,
        retry_delays,
    )
    if _is_mutation_success(result):
        return {"deleted": len(ids)}
    if parent and parent not in ("0", "root"):
        listed = list_115_own_folder(cookie, parent, rate_limit_seconds, http_get)
        remaining = {str(item.get("fid") or "") for item in listed.get("files") or []}
        if not (set(ids) & remaining):
            return {"deleted": len(ids)}
    raise RuntimeError(_result_message(result, "删除失败"))


def _list_own_children(cookie: str, parent_cid: str, rate_limit_seconds: float, http_get: Callable) -> List[dict]:
    children = []
    offset = 0
    for _page in range(_MAX_PAGES):
        query = urllib.parse.urlencode({
            "aid": 1,
            "cid": parent_cid,
            "o": "file_name",
            "asc": 1,
            "offset": offset,
            "show_dir": 1,
            "limit": _PAGE_LIMIT,
            "format": "json",
        })
        _throttle(rate_limit_seconds)
        result = http_get(f"https://webapi.115.com/files?{query}", _headers(cookie), 45)
        if not result.get("state"):
            raise RuntimeError(_result_message(result, "读取 115 目录失败"))
        batch = result.get("data") or []
        if not isinstance(batch, list):
            batch = []
        children.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < _PAGE_LIMIT:
            break
        offset += len(batch)
    return children


def _folder_id_of(item: dict) -> str:
    folder_id = str(item.get("cid") or "").strip()
    file_id = str(item.get("fid") or item.get("file_id") or "").strip()
    if file_id == "0":
        file_id = ""
    sha1 = str(item.get("sha1") or item.get("sha") or "").strip()
    if folder_id and not file_id and not sha1:
        return folder_id
    return ""


def ensure_115_save_dir(
    cookie: str,
    savepath: str,
    rate_limit_seconds: float = 0.35,
    http_get: Optional[Callable] = None,
    http_post: Optional[Callable] = None,
) -> str:
    cookie = str(cookie or "").strip()
    if not cookie:
        raise RuntimeError("请先在系统配置里扫码登录 115")
    getter = http_get or _default_http_get
    poster = http_post or _default_http_post
    parent = "0"
    parts = [part.strip() for part in str(savepath or "").replace("\\", "/").split("/") if part.strip()]
    for name in parts:
        if name in (".", "..") or "/" in name or "\\" in name:
            raise RuntimeError(f"保存路径不合法: {name}")
        children = _list_own_children(cookie, parent, rate_limit_seconds, getter)
        existing = ""
        for item in children:
            if _folder_id_of(item) and str(item.get("n") or item.get("name") or "").strip() == name:
                existing = _folder_id_of(item)
                break
        if existing:
            parent = existing
            continue
        _throttle(rate_limit_seconds)
        created = poster(
            "https://webapi.115.com/files/add",
            {"pid": parent, "cname": name},
            _headers(cookie),
            45,
        )
        folder_id = ""
        for source in (created, created.get("data") if isinstance(created.get("data"), dict) else {}):
            for key in ("cid", "id", "folder_id", "file_id"):
                value = str((source or {}).get(key) or "").strip()
                if value and value != "0":
                    folder_id = value
                    break
            if folder_id:
                break
        if not folder_id:
            children = _list_own_children(cookie, parent, rate_limit_seconds, getter)
            for item in children:
                if _folder_id_of(item) and str(item.get("n") or item.get("name") or "").strip() == name:
                    folder_id = _folder_id_of(item)
                    break
        if not folder_id:
            raise RuntimeError(_result_message(created, f"创建目录失败: {name}"))
        parent = folder_id
    return parent


def share_listed_ids(detail: dict) -> List[str]:
    """当前这一层列出的文件夹和文件编号。"""
    ids = []
    seen = set()
    for item in (detail or {}).get("list") or []:
        if not isinstance(item, dict):
            continue
        entry_id = str(item.get("fid") or "").strip()
        if not entry_id or entry_id in seen:
            continue
        seen.add(entry_id)
        ids.append(entry_id)
    return ids


def share_root_folder_ids(detail: dict) -> List[str]:
    """分享根目录里的文件夹编号。转存时用这些编号，文件留在各自文件夹里。"""
    ids = []
    seen = set()
    for item in (detail or {}).get("list") or []:
        if not isinstance(item, dict) or not item.get("dir"):
            continue
        folder_id = str(item.get("fid") or "").strip()
        if not folder_id or folder_id in seen:
            continue
        seen.add(folder_id)
        ids.append(folder_id)
    return ids


def receive_115_share(
    cookie: str,
    share_url: str,
    dest_cid: str,
    file_ids: List[str],
    rate_limit_seconds: float = 0.35,
    http_post: Optional[Callable] = None,
) -> dict:
    cookie = str(cookie or "").strip()
    if not cookie:
        raise RuntimeError("请先在系统配置里扫码登录 115")
    parsed = parse_115_share_url(share_url)
    share_code = str(parsed.get("share_code") or "")
    if not share_code:
        raise RuntimeError("未能识别 115 分享链接")
    ids = []
    seen = set()
    for raw_id in file_ids or []:
        file_id = str(raw_id or "").strip()
        if not file_id or file_id in seen:
            continue
        seen.add(file_id)
        ids.append(file_id)
    if not ids:
        raise RuntimeError("分享内容为空，无法转存")
    poster = http_post or _default_http_post
    received = 0
    duplicated = 0
    for start in range(0, len(ids), 50):
        chunk = ids[start:start + 50]
        _throttle(rate_limit_seconds)
        result = poster(
            "https://115cdn.com/webapi/share/receive",
            {
                "share_code": share_code,
                "receive_code": str(parsed.get("receive_code") or ""),
                "file_id": ",".join(chunk),
                "cid": str(dest_cid or "0"),
                "is_check": 0,
            },
            _headers(cookie),
            45,
        )
        if _is_duplicate_receive(result):
            duplicated += len(chunk)
            continue
        if not result.get("state"):
            raise RuntimeError(_result_message(result, "115 转存失败"))
        received += len(chunk)
    return {"received": received, "duplicated": duplicated, "total": len(ids)}


def _name_for_identity(name: str, context: str = "") -> str:
    """季目录里的 01.mkv 补上季号，后面才能和 S01E01 看成同一集。"""
    season, episode = parse_season_episode(name, context)
    if episode <= 0 or season is None:
        return name
    if re.search(r"[Ss]\d{1,2}[ ._-]*[Ee]\d", str(name or "")):
        return name
    ext = ""
    text = str(name or "")
    dot = text.rfind(".")
    if dot > 0:
        ext = text[dot:]
    return f"S{int(season):02d}E{int(episode):02d}{ext}"


def list_115_own_filenames(
    cookie: str,
    cid: str,
    rate_limit_seconds: float = 0.35,
    http_get: Optional[Callable] = None,
    depth: int = 1,
    context: str = "",
) -> List[str]:
    """列出保存目录里的文件名。默认再看一层子目录，用来识别已经转存的季文件夹。"""
    getter = http_get or _default_http_get
    names = []
    folders = []
    for item in _list_own_children(cookie, str(cid or "0"), rate_limit_seconds, getter):
        folder_id = _folder_id_of(item)
        if folder_id:
            if depth > 0:
                folders.append((folder_id, str(item.get("n") or item.get("name") or "").strip()))
            continue
        name = str(item.get("n") or item.get("name") or "").strip()
        if name:
            names.append(_name_for_identity(name, context))
    for folder_id, folder_name in folders[:8]:
        names.extend(
            list_115_own_filenames(
                cookie, folder_id, rate_limit_seconds, getter, depth - 1, folder_name
            )
        )
    return names


_QUALITY_PATTERNS = (
    ("8k", re.compile(r"(?i)(?:\b8k\b|4320p)")),
    ("4k", re.compile(r"(?i)(?:\b4k\b|2160p|\buhd\b)")),
    ("1080p", re.compile(r"(?i)1080[pi]|\bfhd\b")),
    ("720p", re.compile(r"(?i)\b720p\b")),
    ("480p", re.compile(r"(?i)\b480p\b")),
    ("360p", re.compile(r"(?i)\b360p\b")),
    ("hdr", re.compile(r"(?i)\bhdr(?:10)?\+?\b")),
    ("dv", re.compile(r"(?i)(?:\bdv\b|dovi|dolby\s*vision|杜比视界)")),
)
_QUALITY_PRIORITY_ORDERS = {
    "ultra": [2160, 1080, 720, 480, 360],
    "balanced": [1080, 720, 2160, 480, 360],
    "fhd": [1080, 2160, 720, 480, 360],
    "hd": [720, 1080, 2160, 480, 360],
    "sd": [480, 720, 1080, 2160, 360],
}
_QUALITY_PRIORITY_ALIASES = {
    "auto": "balanced",
    "4k": "ultra",
    "1080p": "fhd",
    "720p": "hd",
    "480p": "sd",
}
_SUBTITLE_EXTS = (".srt", ".ass", ".ssa", ".sub", ".idx", ".sup")
_VIDEO_EXTS = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".m4v", ".webm", ".ts", ".rmvb", ".mpg", ".mpeg", ".3gp", ".f4v")
_SIDECAR_EXTS = _SUBTITLE_EXTS + (".nfo", ".jpg", ".jpeg", ".png", ".webp", ".txt")
_SUBTITLE_LANGS = (
    ("zh-hans", "chs"),
    ("zh-hant", "cht"),
    ("简体", "chs"),
    ("繁体", "cht"),
    ("简中", "chs"),
    ("繁中", "cht"),
    ("chs", "chs"),
    ("cht", "cht"),
    ("sc", "chs"),
    ("tc", "cht"),
)
_EXTRA_MEDIA_RE = re.compile(r"(?i)(?:\[(?:nced|ncop)\d*\]|\b(?:nced|ncop|menu|sample|trailer)\d*\b)")
_HDR_RE = re.compile(
    r"(?i)(?:\bhdr(?:10(?:\+|plus)?)?\b|\bhlg\b|\bdovi\b|\bdolby[\s._-]*vision\b|\bdv\b|杜比视界)"
)


def quality_tags(name: str) -> set:
    text = str(name or "")
    return {key for key, pattern in _QUALITY_PATTERNS if pattern.search(text)}


def is_hdr_name(*parts) -> bool:
    """分享文件名或所在目录名里有 HDR / 杜比视界。"""
    text = " ".join(str(part or "") for part in parts)
    return bool(text and _HDR_RE.search(text))


def normalize_quality_priority(value, legacy=None) -> str:
    text = str(value or "").strip().lower()
    if text in _QUALITY_PRIORITY_ORDERS:
        return text
    if text in _QUALITY_PRIORITY_ALIASES:
        return _QUALITY_PRIORITY_ALIASES[text]
    selected = []
    if isinstance(legacy, (list, tuple, set)):
        selected = [str(item or "").strip().lower() for item in legacy if str(item or "").strip()]
    has = set(selected)
    if has <= {"720p"} and has:
        return "hd"
    if has and has <= {"480p", "360p"}:
        return "sd"
    if "1080p" in has and "720p" in has and not (has & {"4k", "8k"}):
        return "balanced"
    if "1080p" in has and not (has & {"4k", "8k"}):
        return "fhd"
    return "ultra"


def detect_resolution(name: str) -> int:
    text = str(name or "")
    if re.search(r"(?i)(?:\b8k\b|4320p)", text):
        return 4320
    if re.search(r"(?i)(?:\b4k\b|2160p|\buhd\b)", text):
        return 2160
    if re.search(r"(?i)1080[pi]|\bfhd\b", text):
        return 1080
    if re.search(r"(?i)\b720p\b", text):
        return 720
    if re.search(r"(?i)\b480p\b", text):
        return 480
    if re.search(r"(?i)\b360p\b", text):
        return 360
    return 0


def resolution_preference(name: str, priority: str) -> int:
    """数值越大越优先。8K 在超清优先里高于 4K，其他档位和 4K 放在同一档。"""
    order = _QUALITY_PRIORITY_ORDERS.get(normalize_quality_priority(priority), _QUALITY_PRIORITY_ORDERS["ultra"])
    resolution = detect_resolution(name)
    if resolution >= 4320:
        if order and order[0] == 2160:
            return 13
        resolution = 2160
    if resolution <= 0 or resolution not in order:
        return 0
    return {0: 12, 1: 9, 2: 6, 3: 3, 4: 1}.get(order.index(resolution), 0)


def episode_key(name: str, context: str = "") -> str:
    season, episode = parse_season_episode(name, context)
    if episode <= 0:
        return ""
    if season is None:
        season = 1
    return f"S{season:02d}E{episode:02d}"


_CN_SEASON_NUM = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _season_from_text(text: str):
    matched = re.search(r"(?i)(?:\bS(\d{1,2})\b(?![ ._-]*E\d)|Season[ ._-]*(\d{1,2})|第\s*(\d{1,2})\s*季)", str(text or ""))
    if matched:
        return int(next(group for group in matched.groups() if group))
    matched = re.search(r"第\s*([一二三四五六七八九十]{1,3})\s*季", str(text or ""))
    if not matched:
        return None
    token = matched.group(1)
    if token == "十":
        return 10
    if token.startswith("十") and len(token) == 2:
        return 10 + _CN_SEASON_NUM.get(token[1], 0)
    if token.endswith("十") and len(token) == 2:
        return _CN_SEASON_NUM.get(token[0], 0) * 10
    return _CN_SEASON_NUM.get(token)


def progress_record_name(filename: str, context: str = "") -> str:
    """转存记录用来统计已转存集数的名字。已有 SxxExx 时保留原名，否则按季目录补上。"""
    text = str(filename or "")
    if re.search(r"[Ss]\d{1,2}[ ._-]*[Ee]\d", text):
        return text
    season, episode = parse_season_episode(text, context)
    if episode <= 0:
        return text
    ext = ""
    dot = text.rfind(".")
    if dot > 0:
        ext = text[dot:]
    return f"S{int(season or 1):02d}E{int(episode):02d}{ext}"


def parse_season_episode(name: str, context: str = ""):
    """从文件名识别季和集。识别不到季时再看所在目录名。返回 (season|None, episode)。"""
    text = str(name or "")
    matched = re.search(r"[Ss](\d{1,2})[ ._-]*[Ee](\d{1,4})", text)
    if matched:
        return int(matched.group(1)), int(matched.group(2))
    episode = 0
    matched = re.search(r"第\s*(\d{1,4})\s*[集话期]", text)
    if matched:
        episode = int(matched.group(1))
    else:
        matched = re.search(r"(?<!\d)[Ee][Pp]?(\d{1,4})(?!\d)", text)
        if matched:
            episode = int(matched.group(1))
    if episode <= 0:
        episode = _bare_episode_number(text)
    if episode <= 0:
        return None, 0
    for source in (text, str(context or "")):
        season = _season_from_text(source)
        if season is not None:
            return season, episode
    return None, episode


_NON_EPISODE_NUMBERS = {360, 480, 540, 576, 720, 1080, 1440, 2160, 4320}


def _bare_episode_number(text: str) -> int:
    """季目录里的 03.mkv、[05] 这类没有 SxxExx 的集号。年份和分辨率不当成集数。"""
    stem = re.sub(r"\.[^.]+$", "", str(text or ""))
    bracket_values = []
    for raw in re.findall(r"[\[【]\s*0*(\d{1,4})\s*[\]】]", stem):
        value = int(raw)
        if 0 < value <= 5000 and not (1900 <= value <= 2099) and value not in _NON_EPISODE_NUMBERS:
            bracket_values.append(value)
    unique = set(bracket_values)
    if len(unique) == 1:
        return next(iter(unique))
    stripped = re.sub(
        r"(?i)\b(?:8k|4k|2160p|1080p|720p|480p|360p|hdr(?:10)?\+?|dovi|dolby\s*vision|uhd|fhd|web-?dl|bluray|x264|x265|hevc|10bit)\b",
        " ",
        stem,
    )
    compact = re.sub(r"[\s._\-\[\]()（）【】]+", "", stripped)
    matched = re.fullmatch(r"0*(\d{1,4})", compact)
    if matched:
        value = int(matched.group(1))
        if value <= 0 or value > 5000 or 1900 <= value <= 2099 or value in _NON_EPISODE_NUMBERS:
            return 0
        return value
    value = _trailing_episode_number(stripped)
    if value:
        return value
    return _trailing_episode_number(_strip_subtitle_language(stripped))


def _trailing_episode_number(text: str) -> int:
    """GOSICK 03.mp4 这类片尾集号。年份和分辨率应该已经去掉。"""
    trailing = re.search(r"(?:^|[\s._\-\[\]【】()（）])(\d{1,3})\s*$", str(text or "").strip())
    if not trailing:
        return 0
    value = int(trailing.group(1))
    if value <= 0 or value in _NON_EPISODE_NUMBERS:
        return 0
    return value


def _strip_subtitle_language(text: str) -> str:
    current = str(text or "").strip()
    pattern = r"(?i)[._\-\s\[]+(?:zh-hans|zh-hant|chs|cht|sc|tc|zh|chi|eng|jpn|简体|繁体|简中|繁中|中字)\]?$"
    while True:
        updated = re.sub(pattern, "", current).strip()
        if updated == current:
            return current
        current = updated


def normalize_episode_counts(counts) -> Dict[int, int]:
    normalized = {}
    if not isinstance(counts, dict):
        return normalized
    for key, value in counts.items():
        try:
            season = int(key)
            total = int(value or 0)
        except (TypeError, ValueError):
            continue
        if total > 0:
            normalized[season] = total
    return normalized


def tmdb_reject_reason(name: str, counts, media_type: str = "", context: str = "") -> str:
    """不能留的原因。空字符串表示可以留下。"""
    season, episode = parse_season_episode(name, context)
    if episode <= 0:
        return ""
    shown = f"S{int(season or 1):02d}E{int(episode):02d}"
    if str(media_type or "") == "movie":
        if episode <= 1:
            return ""
        return f"识别成 {shown}，电影只保留第 1 集"
    limits = normalize_episode_counts(counts)
    if not limits:
        return ""
    if season is None:
        regular = {key: value for key, value in limits.items() if key > 0}
        if len(regular) == 1:
            season = next(iter(regular))
        else:
            cap = max(regular.values() or [0])
            if episode <= cap:
                return ""
            return f"识别成第 {episode} 集，超出 TMDB 最大集数 {cap}"
    limit = limits.get(int(season), 0)
    if limit <= 0:
        return f"识别成 {shown}，TMDB 没有第 {int(season)} 季"
    if episode > limit:
        return f"识别成 {shown}，第 {int(season)} 季只有 {limit} 集"
    return ""


def file_allowed_by_tmdb(name: str, counts, media_type: str = "", context: str = "") -> bool:
    """按 TMDB 每季集数丢掉超出的集。没有绑定集数时不限制。"""
    return tmdb_reject_reason(name, counts, media_type, context) == ""


def is_video_file(name: str) -> bool:
    return str(name or "").lower().endswith(_VIDEO_EXTS)


def file_identity(name: str, context: str = "", media_type: str = "") -> str:
    lower = str(name or "").lower()
    if lower.endswith(_SIDECAR_EXTS):
        return "file:" + lower
    if str(media_type or "") == "movie" and is_video_file(name):
        return "movie"
    key = episode_key(name, context)
    if key:
        return "ep:" + key
    stem = re.sub(r"\.[^.]+$", "", str(name or ""))
    stem = re.sub(
        r"(?i)\b(?:8k|4k|2160p|1080p|720p|480p|360p|hdr(?:10)?\+?|dovi|dolby\s*vision|uhd|fhd|dv)\b",
        " ",
        stem,
    )
    stem = re.sub(r"[\s._\-\[\]()（）]+", "", stem).lower()
    return "name:" + stem if stem else ""


def is_subtitle_file(name: str) -> bool:
    return str(name or "").lower().endswith(_SUBTITLE_EXTS)


def subtitle_language_tag(name: str) -> str:
    """从字幕文件名里取出简繁标记。没有就返回空字符串。"""
    stem = re.sub(r"\.[^.]+$", "", str(name or ""))
    for raw, tag in _SUBTITLE_LANGS:
        if re.search(rf"(?i)(?:^|[\s._\-\[\]【】]){re.escape(raw)}(?:$|[\s._\-\[\]【】])", stem):
            return tag
    return ""


def subtitle_match_key(name: str, context: str = "") -> str:
    if not is_subtitle_file(name):
        return ""
    key = episode_key(name, context)
    if not key:
        return ""
    ext = ""
    text = str(name or "")
    dot = text.rfind(".")
    if dot > 0:
        ext = text[dot:].lower()
    return f"{key}:{ext}:{subtitle_language_tag(name)}"


def is_cross_fill_media(name: str) -> bool:
    """跨盘补源的正片。只收视频，字幕单独处理，文档、图片和 NCED 不下载。"""
    text = str(name or "").strip()
    if not is_video_file(text):
        return False
    if _EXTRA_MEDIA_RE.search(text):
        return False
    return True


def choose_subtitles_to_receive(subtitles, videos, existing_names) -> List[dict]:
    """给选中的正片配字幕。同一集、同一扩展名、同一语言只留一份，优先和正片同一个分享。"""
    video_share = {}
    for item in videos or []:
        if not isinstance(item, dict):
            continue
        key = episode_key(str(item.get("file_name") or ""), str(item.get("context_name") or ""))
        if key and key not in video_share:
            video_share[key] = str(item.get("pwd_id") or item.get("share_url") or "")
    for name in existing_names or []:
        if is_subtitle_file(name):
            continue
        key = episode_key(str(name or ""))
        if key and key not in video_share:
            video_share[key] = ""
    existing = {subtitle_match_key(name) for name in (existing_names or []) if subtitle_match_key(name)}
    best = {}
    for item in subtitles or []:
        if not isinstance(item, dict) or item.get("dir"):
            continue
        name = str(item.get("file_name") or "")
        context = str(item.get("context_name") or "")
        if not is_subtitle_file(name) or _EXTRA_MEDIA_RE.search(name):
            continue
        key = episode_key(name, context)
        match = subtitle_match_key(name, context)
        if not key or key not in video_share or not match or match in existing:
            continue
        share = str(item.get("pwd_id") or item.get("share_url") or "")
        same_share = 1 if video_share.get(key) and share == video_share.get(key) else 0
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        current = best.get(match)
        if current is None or (same_share, size) > current[0]:
            best[match] = ((same_share, size), item)
    picked = [pair[1] for pair in best.values()]
    picked.sort(key=lambda item: (
        episode_key(str(item.get("file_name") or ""), str(item.get("context_name") or "")) or "zzz",
        subtitle_language_tag(str(item.get("file_name") or "")),
        str(item.get("file_name") or ""),
    ))
    return picked


def describe_cross_fill_choice(candidates, existing_names, missing_count=0, max_files=1, media_type: str = "") -> List[str]:
    """说明候选文件为什么被留下或跳过，只用于日志，不改变筛选结果。"""
    existing = {file_identity(name, "", media_type) for name in (existing_names or []) if file_identity(name, "", media_type)}
    video_exts = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".m4v", ".webm", ".ts", ".rmvb")
    videos = []
    unrecognized = []
    already = []
    missing = []
    by_name = []
    grouped = {}
    for item in candidates or []:
        if not isinstance(item, dict) or item.get("dir"):
            continue
        name = str(item.get("file_name") or "")
        context = str(item.get("context_name") or "")
        label = f"{context}/{name}" if context else name
        if name.lower().endswith(video_exts):
            videos.append(label)
        identity = file_identity(name, context, media_type)
        grouped.setdefault(identity or "(空)", []).append(label)
        key = episode_key(name, context)
        if not key:
            unrecognized.append(label)
            if identity and identity not in existing:
                by_name.append(label)
            continue
        if identity in existing:
            already.append(f"{label} → {key}")
        else:
            missing.append(f"{label} → {key}")
    lines = [
        f"跨盘补源筛选：候选 {len(candidates or [])} 个，视频 {len(videos)} 个，115 已有文件名 {len(existing_names or [])} 个",
    ]
    if videos:
        lines.append("视频示例：" + _join_debug_names(videos))
    if existing_names:
        lines.append("115 文件名示例：" + _join_debug_names(existing_names))
    if unrecognized:
        lines.append(f"认不出集数 {len(unrecognized)} 个：{_join_debug_names(unrecognized)}")
    if already:
        lines.append(f"115 已有同集，跳过 {len(already)} 个：{_join_debug_names(already)}")
    if missing:
        lines.append(f"识别为缺集 {len(missing)} 个：{_join_debug_names(missing)}")
    if by_name:
        lines.append(f"按文件名比对后仍缺 {len(by_name)} 个：{_join_debug_names(by_name)}")
    collapsed = []
    for identity, labels in grouped.items():
        if len(labels) > 1:
            collapsed.append(f"{identity} ×{len(labels)}（{_join_debug_names(labels, 3)}）")
    if collapsed:
        lines.append("多个文件被看成同一个：" + "；".join(collapsed[:6]))
    try:
        missing_total = int(missing_count or 0)
        cap = int(max_files or 0)
    except (TypeError, ValueError):
        missing_total = 0
        cap = 0
    if cap > 0 and missing_total > cap:
        lines.append(f"单次最多 {cap} 个，缺 {missing_total} 个，本轮只补 {cap} 个，其余下次运行再补")
    elif missing_total:
        if cap > 0:
            lines.append(f"本轮准备补 {missing_total} 个，单次最多 {cap} 个")
        else:
            lines.append(f"本轮把 {missing_total} 个缺集全部加入传输队列")
    return lines


def _join_debug_names(names, limit=8) -> str:
    shown = []
    for name in names or []:
        text = str(name or "").strip()
        if not text or text in shown:
            continue
        shown.append(text)
        if len(shown) >= limit:
            break
    if not shown:
        return ""
    text = "、".join(shown)
    if len(list(names or [])) > len(shown):
        text += f" 等 {len(list(names or []))} 个"
    return text


def choose_files_to_receive(
    candidates: List[dict],
    existing_names: List[str],
    qualities=None,
    episode_counts=None,
    media_type: str = "",
    quality_priority: str = "",
    prefer_quality: bool = True,
    include_hdr: bool = False,
) -> List[dict]:
    """同一集只留一份。按清晰度优先级排序，相同分辨率留更大的文件。未勾选 HDR 时丢掉 HDR 视频。"""
    priority = normalize_quality_priority(quality_priority, qualities) if prefer_quality else ""
    existing = {file_identity(name, "", media_type) for name in (existing_names or []) if file_identity(name, "", media_type)}
    best = {}
    for item in candidates or []:
        if not isinstance(item, dict) or item.get("dir"):
            continue
        name = str(item.get("file_name") or "")
        context = str(item.get("context_name") or "")
        if str(media_type or "") == "movie" and (not is_video_file(name) or _EXTRA_MEDIA_RE.search(name)):
            continue
        if not include_hdr and is_video_file(name) and is_hdr_name(name, context):
            continue
        if not name or not file_allowed_by_tmdb(name, episode_counts, media_type, context):
            continue
        identity = file_identity(name, context, media_type)
        if not identity or identity in existing:
            continue
        rank = resolution_preference(name, priority) if prefer_quality else 0
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        current = best.get(identity)
        if current is None or (rank, size) > current[0]:
            best[identity] = ((rank, size), item)
    picked = [pair[1] for pair in best.values()]
    picked.sort(key=lambda item: (
        episode_key(str(item.get("file_name") or ""), str(item.get("context_name") or "")) or "zzz",
        str(item.get("file_name") or ""),
    ))
    return picked
