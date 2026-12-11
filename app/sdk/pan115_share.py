"""读取 115 分享目录，供命名预览和转存预览使用。"""

import copy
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
    total_size = sum(int(item.get("size") or 0) for item in entries if not item.get("dir"))
    detail = {
        "list": entries,
        "paths": parsed.get("paths") or [],
        "stoken": "115",
        "author_name": author_name,
        "share_title": share_title,
        "share_file_only_num": file_count,
        "share_has_files": file_count > 0,
        "share_total_size": total_size,
    }
    _cache_put(cache_key, copy.deepcopy(detail), cache_ttl_seconds)
    return detail
