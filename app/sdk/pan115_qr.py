#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""115 扫码登录。流程与 115-media-hub 一致：取 token、轮询状态、换 Cookie。"""

from typing import Any, Dict, List
from urllib.parse import quote, urlencode

import requests

_115_QR_APPS: List[Dict[str, Any]] = [
    {"value": "wechatmini", "label": "微信小程序", "default": True, "rec": True},
    {"value": "alipaymini", "label": "支付宝小程序", "default": False, "rec": True},
    {"value": "tv", "label": "电视端 TV", "default": False, "rec": True},
    {"value": "qandroid", "label": "安卓 Q 版", "default": False, "rec": False},
    {"value": "android", "label": "安卓 App", "default": False, "rec": False},
    {"value": "ios", "label": "iOS App", "default": False, "rec": False},
    {"value": "web", "label": "网页端 Web", "default": False, "rec": False},
]
_115_QR_APP_VALUES = {item["value"] for item in _115_QR_APPS}
_115_QR_DEFAULT_APP = "wechatmini"
_115_QR_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_QR_TOKEN_URL = "https://qrcodeapi.115.com/api/1.0/web/1.0/token/"
_QR_STATUS_URL = "https://qrcodeapi.115.com/get/status/"
_QR_RESULT_URL_TMPL = "https://passportapi.115.com/app/1.0/{app}/1.0/login/qrcode/"
_QR_IMAGE_URL_TMPL = "https://qrcodeapi.115.com/api/1.0/mac/1.0/qrcode?uid={uid}"


def get_115_qr_apps() -> List[Dict[str, Any]]:
    return [dict(item) for item in _115_QR_APPS]


def get_115_qr_default_app() -> str:
    return _115_QR_DEFAULT_APP


def normalize_115_qr_app(value: Any) -> str:
    token = str(value or "").strip().lower()
    if token in _115_QR_APP_VALUES:
        return token
    return _115_QR_DEFAULT_APP


def _get_json(url: str) -> Dict[str, Any]:
    response = requests.get(url, headers={"User-Agent": _115_QR_UA, "Accept": "application/json"}, timeout=20)
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else {}


def get_115_qrcode_token() -> Dict[str, Any]:
    payload = _get_json(_QR_TOKEN_URL)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else None
    if not data or not str(data.get("uid") or "").strip():
        raise RuntimeError("获取 115 二维码失败，接口可能被调整或被风控拦截")
    return data


def get_115_qrcode_status(uid: str, time_value: Any, sign: str) -> int:
    params = urlencode({
        "uid": str(uid or "").strip(),
        "time": str(time_value or "").strip(),
        "sign": str(sign or "").strip(),
    })
    payload = _get_json(_QR_STATUS_URL + "?" + params)
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    try:
        return int(data.get("status"))
    except (TypeError, ValueError):
        raise RuntimeError("115 扫码状态接口返回异常")


def build_115_qrcode_image_url(uid: str) -> str:
    return _QR_IMAGE_URL_TMPL.format(uid=quote(str(uid or "").strip(), safe=""))


def fetch_115_qrcode_image(uid: str) -> bytes:
    response = requests.get(
        build_115_qrcode_image_url(uid),
        headers={"User-Agent": _115_QR_UA},
        timeout=20,
    )
    response.raise_for_status()
    return response.content


def _build_cookie_header(cookie_payload: Any) -> str:
    items = cookie_payload if isinstance(cookie_payload, dict) else {}
    pairs = []
    for key, value in items.items():
        name = str(key or "").strip()
        text = str(value or "").strip()
        if name and text:
            pairs.append(f"{name}={text}")
    return "; ".join(pairs)


def post_115_qrcode_result(uid: str, app: Any) -> str:
    device = normalize_115_qr_app(app)
    response = requests.post(
        _QR_RESULT_URL_TMPL.format(app=device),
        data={"app": device, "account": str(uid or "").strip()},
        headers={"User-Agent": _115_QR_UA, "Accept": "application/json"},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json() if response.content else {}
    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else {}
    cookie = _build_cookie_header(data.get("cookie"))
    if not cookie:
        raise RuntimeError("115 扫码成功但未返回 Cookie，请重试或改用手动粘贴")
    return cookie
