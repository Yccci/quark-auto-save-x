#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 TMDB 元数据生成标准文件名：电影「片名 (年份)」，剧集「片名 (年份) - S01E02」。"""

import os
import re
from typing import Dict, Optional, Tuple

from app.sdk.tmdb_service import TMDBService


def metadata_settings(config: Optional[dict]) -> Dict:
    raw = (config or {}).get("tmdb_metadata")
    raw = raw if isinstance(raw, dict) else {}
    enabled_raw = raw.get("enabled", "enabled")
    enabled = enabled_raw not in (False, "disabled", "false", "0", 0)
    try:
        hours = int(raw.get("cache_ttl_hours") or 24)
    except (TypeError, ValueError):
        hours = 24
    hours = min(720, max(1, hours))
    return {
        "enabled": enabled,
        "language": str(raw.get("language") or "zh-CN").strip() or "zh-CN",
        "region": str(raw.get("region") or "CN").strip() or "CN",
        "cache_ttl_hours": hours,
    }


def build_tmdb_service(config: Optional[dict]) -> Optional[TMDBService]:
    config = config or {}
    api_key = str(config.get("tmdb_api_key") or "").strip()
    if not api_key:
        return None
    settings = metadata_settings(config)
    return TMDBService(
        api_key,
        poster_language=config.get("poster_language") or "zh-CN",
        language=settings["language"],
        region=settings["region"],
        cache_ttl_seconds=settings["cache_ttl_hours"] * 3600,
    )


def unavailable_reason(config: Optional[dict]) -> str:
    if not str((config or {}).get("tmdb_api_key") or "").strip():
        return "未配置 TMDB API 密钥"
    if not metadata_settings(config)["enabled"]:
        return "未启用 TMDB 元数据增强"
    return ""


def clean_title_query(name: str) -> Tuple[str, str]:
    text = str(name or "").strip()
    year_match = re.search(r"(19|20)\d{2}", text)
    year = year_match.group(0) if year_match else ""
    text = re.sub(r"[\(（\[]\s*(?:19|20)\d{2}\s*[\)）\]]", " ", text)
    text = re.sub(
        r"(?i)\b(?:s\d{1,2}(?:e\d{1,4})?|2160p|1080p|720p|4k|web-?dl|bluray|hdtv)\b",
        " ",
        text,
    )
    text = re.sub(r"\s+", " ", text).strip(" .-_")
    return text or str(name or "").strip(), year


def preferred_media_type(task: Optional[dict]) -> str:
    if not isinstance(task, dict):
        return ""
    extracted = ((task.get("calendar_info") or {}).get("extracted") or {})
    content_type = extracted.get("content_type") or task.get("content_type") or ""
    if content_type == "movie":
        return "movie"
    if content_type in ("tv", "anime", "variety", "documentary"):
        return "tv"
    return ""


def _compact(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


def _score_result(item: dict, query: str, year: str) -> int:
    names = [
        item.get("name") or item.get("title") or "",
        item.get("original_name") or item.get("original_title") or "",
    ]
    query_key = _compact(query)
    score = 0
    for name in names:
        name_key = _compact(name)
        if not name_key or not query_key:
            continue
        if name_key == query_key:
            score = max(score, 100)
        elif query_key in name_key or name_key in query_key:
            score = max(score, 70)
    date = str(item.get("first_air_date") or item.get("release_date") or "")
    if year and date.startswith(year):
        score += 20
    return score


def _pick_best(results, query: str, year: str, media_type: str):
    best = None
    best_score = -1
    for item in results or []:
        if not isinstance(item, dict):
            continue
        score = _score_result(item, query, year)
        if score > best_score:
            best = item
            best_score = score
            best["_media_type"] = media_type
    return best, best_score


def _year_from_item(item: dict) -> str:
    date = str(item.get("first_air_date") or item.get("release_date") or "")
    match = re.match(r"((?:19|20)\d{2})", date)
    return match.group(1) if match else ""


def _chinese_movie_title(service: TMDBService, movie_id: int, fallback: str) -> str:
    if service._is_chinese_text(fallback):
        return fallback
    payload = service.get_movie_alternative_titles(movie_id) or {}
    titles = payload.get("titles") if isinstance(payload, dict) else []
    for item in titles or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        region = str(item.get("iso_3166_1") or "")
        if title and service._is_chinese_text(title) and region in ("CN", "TW", "HK", ""):
            return title
    for item in titles or []:
        title = str((item or {}).get("title") or "").strip()
        if title and service._is_chinese_text(title):
            return title
    return fallback


def meta_from_task_binding(task: Optional[dict]) -> Optional[dict]:
    if not isinstance(task, dict):
        return None
    try:
        tmdb_id = int(task.get("tmdb_id") or 0)
    except (TypeError, ValueError):
        tmdb_id = 0
    title = sanitize_media_name(task.get("tmdb_title") or "")
    if tmdb_id <= 0 or not title:
        return None
    media_type = "movie" if str(task.get("tmdb_media_type") or "") == "movie" else "tv"
    counts = task.get("tmdb_episode_counts") if isinstance(task.get("tmdb_episode_counts"), dict) else {}
    return {
        "title": title,
        "year": str(task.get("tmdb_year") or "").strip(),
        "media_type": media_type,
        "tmdb_id": tmdb_id,
        "episode_counts": counts,
    }


def _poster_url(path: str) -> str:
    text = str(path or "").strip()
    if not text:
        return ""
    if text.startswith("http"):
        return text
    return "https://image.tmdb.org/t/p/w185" + text


def _result_item(item: dict, media_type: str) -> dict:
    date = str(item.get("first_air_date") or item.get("release_date") or "")
    year = date[:4] if len(date) >= 4 else ""
    return {
        "id": item.get("id"),
        "media_type": media_type,
        "title": item.get("name") or item.get("title") or "",
        "original_title": item.get("original_name") or item.get("original_title") or "",
        "year": year,
        "overview": item.get("overview") or "",
        "poster_url": _poster_url(item.get("poster_path") or ""),
        "vote_average": item.get("vote_average") or 0,
    }


def search_tmdb_candidates(config: Optional[dict], query: str, media_type: str = "", year: str = "") -> Tuple[list, str]:
    reason = unavailable_reason(config)
    if reason:
        return [], reason
    service = build_tmdb_service(config)
    if not service:
        return [], "未配置 TMDB API 密钥"
    text = str(query or "").strip()
    if not text:
        return [], "请输入片名"
    kinds = ["movie", "tv"] if media_type not in ("movie", "tv") else [media_type]
    items = []
    for kind in kinds:
        results = service.search_movie_all(text, year or None) if kind == "movie" else service.search_tv_show_all(text, year or None)
        for result in (results or [])[:8]:
            if isinstance(result, dict):
                items.append(_result_item(result, kind))
    return items, ""


def _recent_season_air_dates(service, tmdb_id, details):
    numbers = []
    for season in (details or {}).get("seasons") or []:
        if not isinstance(season, dict):
            continue
        try:
            number = int(season.get("season_number") or 0)
        except (TypeError, ValueError):
            continue
        if number > 0:
            numbers.append(number)
    numbers.sort(reverse=True)
    for number in numbers[:3]:
        try:
            episodes = service.get_tv_show_episode_air_dates(tmdb_id, number) or []
        except Exception:
            episodes = []
        dated = [ep for ep in episodes if isinstance(ep, dict) and ep.get("air_date")]
        if not dated:
            continue
        dated.sort(key=lambda ep: int(ep.get("episode_number") or 0))
        return [ep.get("air_date") for ep in dated[-8:]]
    return []


def _binding_schedule(service, tmdb_id, kind, details, fetch_dates=True):
    from app.sdk.air_schedule import air_weekdays_for_binding, is_show_ended

    raw = str((details or {}).get("status") or "")
    mapped = raw
    try:
        mapped = service.map_show_status_cn(raw) or raw
    except Exception:
        mapped = raw
    ended = is_show_ended(raw) or is_show_ended(mapped)
    if kind != "tv" or ended or not fetch_dates:
        return {"show_status": mapped or raw, "show_ended": ended, "air_weekdays": [] if ended else None}
    dates = _recent_season_air_dates(service, tmdb_id, details)
    return {
        "show_status": mapped or raw,
        "show_ended": ended,
        "air_weekdays": air_weekdays_for_binding(mapped or raw, dates),
    }


def get_tmdb_air_schedule(config: Optional[dict], tmdb_id: int, media_type: str) -> Tuple[Optional[dict], str]:
    reason = unavailable_reason(config)
    if reason:
        return None, reason
    service = build_tmdb_service(config)
    if not service or tmdb_id <= 0:
        return None, "未配置 TMDB API 密钥"
    kind = "movie" if media_type == "movie" else "tv"
    if kind == "tv":
        details = service.get_tv_show_details(tmdb_id) or {}
    else:
        details = service.get_movie_details(tmdb_id) or {}
    return _binding_schedule(service, tmdb_id, kind, details, fetch_dates=True), ""


def get_tmdb_binding(config: Optional[dict], tmdb_id: int, media_type: str, include_schedule: bool = True) -> Tuple[Optional[dict], str]:
    reason = unavailable_reason(config)
    if reason:
        return None, reason
    service = build_tmdb_service(config)
    if not service or tmdb_id <= 0:
        return None, "未配置 TMDB API 密钥"
    kind = "movie" if media_type == "movie" else "tv"
    if kind == "tv":
        details = service.get_tv_show_details(tmdb_id) or {}
        title = service.get_chinese_title_with_fallback(tmdb_id, details.get("name") or "")
        original = details.get("original_name") or ""
        year = _year_from_item(details)
        counts = {}
        for season in details.get("seasons") or []:
            if isinstance(season, dict) and season.get("season_number") is not None:
                counts[str(int(season.get("season_number")))] = int(season.get("episode_count") or 0)
        alias_payload = service.get_tv_show_alternative_titles(tmdb_id) or {}
        alias_items = alias_payload.get("results") if isinstance(alias_payload, dict) else []
    else:
        details = service.get_movie_details(tmdb_id) or {}
        title = _chinese_movie_title(service, tmdb_id, details.get("title") or "")
        original = details.get("original_title") or ""
        year = _year_from_item(details)
        counts = {}
        alias_payload = service.get_movie_alternative_titles(tmdb_id) or {}
        alias_items = alias_payload.get("titles") if isinstance(alias_payload, dict) else []
    aliases = []
    for item in alias_items or []:
        alias = str((item or {}).get("title") or "").strip()
        if alias and alias not in aliases and alias != title:
            aliases.append(alias)
        if len(aliases) >= 8:
            break
    title = sanitize_media_name(title)
    if not title:
        return None, "未读取到 TMDB 标题"
    schedule = _binding_schedule(service, tmdb_id, kind, details, fetch_dates=include_schedule)
    return {
        "tmdb_id": tmdb_id,
        "tmdb_media_type": kind,
        "tmdb_title": title,
        "tmdb_original_title": original,
        "tmdb_year": year,
        "tmdb_aliases": aliases,
        "tmdb_episode_counts": counts,
        "poster_url": _poster_url(details.get("poster_path") or ""),
        "overview": details.get("overview") or "",
        "show_status": schedule.get("show_status") or "",
        "show_ended": bool(schedule.get("show_ended")),
        "air_weekdays": schedule.get("air_weekdays"),
    }, ""


def resolve_tmdb_naming_meta(task: Optional[dict], config: Optional[dict]) -> Tuple[Optional[dict], str]:
    bound = meta_from_task_binding(task)
    if bound:
        return bound, ""
    if isinstance(task, dict) and "tmdb_id" in task:
        try:
            stored_id = int(task.get("tmdb_id") or 0)
        except (TypeError, ValueError):
            stored_id = 0
        if stored_id <= 0:
            return None, "已解除 TMDB 绑定"
    reason = unavailable_reason(config)
    if reason:
        return None, reason
    query_source = ""
    if isinstance(task, dict):
        query_source = str(task.get("tmdb_query") or task.get("taskname") or "").strip()
    query, year = clean_title_query(query_source)
    if not query:
        return None, "缺少用于匹配的片名"
    service = build_tmdb_service(config)
    if not service:
        return None, "未配置 TMDB API 密钥"
    preferred = preferred_media_type(task)
    search_order = [preferred] if preferred else ["tv", "movie"]
    if not preferred:
        search_order = ["tv", "movie"]
    elif preferred == "tv":
        search_order = ["tv", "movie"]
    else:
        search_order = ["movie", "tv"]

    chosen = None
    chosen_score = -1
    for media_type in search_order:
        results = service.search_tv_show_all(query, year or None) if media_type == "tv" else service.search_movie_all(query, year or None)
        candidate, score = _pick_best(results, query, year, media_type)
        if candidate and score > chosen_score:
            chosen = candidate
            chosen_score = score
        if preferred and score >= 80:
            break
    if not chosen or chosen_score < 70:
        return None, "未匹配到 TMDB 元数据"

    media_type = chosen.get("_media_type") or "tv"
    tmdb_id = int(chosen.get("id") or 0)
    if media_type == "tv":
        details = service.get_tv_show_details(tmdb_id) or chosen
        title = service.get_chinese_title_with_fallback(tmdb_id, details.get("name") or chosen.get("name") or query)
        year_value = _year_from_item(details) or _year_from_item(chosen) or year
        episode_counts = {}
        for season in details.get("seasons") or []:
            if not isinstance(season, dict):
                continue
            number = season.get("season_number")
            count = season.get("episode_count") or 0
            if number is None:
                continue
            episode_counts[str(int(number))] = int(count or 0)
    else:
        details = service.get_movie_details(tmdb_id) or chosen
        fallback = details.get("title") or chosen.get("title") or query
        title = _chinese_movie_title(service, tmdb_id, fallback)
        year_value = _year_from_item(details) or _year_from_item(chosen) or year
        episode_counts = {}
    title = sanitize_media_name(title or query)
    if not title:
        return None, "未匹配到 TMDB 元数据"
    return {
        "title": title,
        "year": year_value,
        "media_type": media_type,
        "tmdb_id": tmdb_id,
        "episode_counts": episode_counts,
    }, ""


def sanitize_media_name(value: str) -> str:
    text = re.sub(r'[\\/:*?"<>|]+', " ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:180]


def extract_season_episode(filename: str) -> Tuple[Optional[int], Optional[int]]:
    stem = os.path.splitext(str(filename or ""))[0]
    matched = re.search(r"[Ss](\d{1,2})[Ee](\d{1,4})", stem)
    if matched:
        return int(matched.group(1)), int(matched.group(2))
    season = None
    season_match = re.search(r"第\s*(\d{1,2})\s*季", stem)
    if season_match:
        season = int(season_match.group(1))
    from quark_auto_save import extract_episode_number
    episode = extract_episode_number(filename)
    if episode is None:
        return season, None
    return season or 1, int(episode)


_CN_SEASON_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _chinese_season_number(raw: str) -> Optional[int]:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if text == "十":
        return 10
    if "十" in text:
        left, right = text.split("十", 1)
        tens = _CN_SEASON_DIGITS.get(left, 1) if left else 1
        ones = _CN_SEASON_DIGITS.get(right, 0) if right else 0
        if left and left not in _CN_SEASON_DIGITS:
            return None
        if right and right not in _CN_SEASON_DIGITS:
            return None
        return tens * 10 + ones
    if len(text) == 1:
        return _CN_SEASON_DIGITS.get(text)
    return None


def extract_folder_season(filename: str) -> Optional[int]:
    text = str(filename or "")
    if re.search(r"[Ss]\d{1,2}[Ee]\d{1,4}", text):
        return None
    matched = re.search(r"第\s*([0-9]{1,2}|[零一二三四五六七八九十两]{1,3})\s*季", text)
    if matched:
        return _chinese_season_number(matched.group(1))
    matched = re.search(r"(?i)\bseason\s*0*(\d{1,2})\b", text)
    if matched:
        return int(matched.group(1))
    matched = re.search(r"(?i)(?:^|[^A-Za-z0-9])s0*(\d{1,2})(?:[^A-Za-z0-9]|$)", text)
    if matched:
        return int(matched.group(1))
    return None


def regular_season_numbers(meta: Optional[dict]):
    """TMDB 里有集数的正季。第 0 季是特别篇，不拿来判断是不是多季。"""
    seasons = set()
    counts = (meta or {}).get("episode_counts") or {}
    if not isinstance(counts, dict):
        return seasons
    for key, count in counts.items():
        try:
            number = int(key)
            total = int(count or 0)
        except (TypeError, ValueError):
            continue
        if number >= 1 and total > 0:
            seasons.add(number)
    return seasons


def show_uses_season_folders(meta: Optional[dict], extra_seasons=None) -> bool:
    """多季剧集按季分文件夹。电影和只有一季的剧仍然直接放在保存目录。"""
    if isinstance(meta, dict) and meta.get("media_type") == "movie":
        return False
    seasons = set(regular_season_numbers(meta))
    for number in extra_seasons or []:
        try:
            number = int(number)
        except (TypeError, ValueError):
            continue
        if number >= 1:
            seasons.add(number)
    return len(seasons) >= 2


def season_folder_name(season: int) -> str:
    return f"Season {int(season):02d}"


def season_of_file(filename: str, context: str = "") -> Optional[int]:
    """从文件名或所在目录认出季号。没有集号时返回 None。"""
    from app.sdk.pan115_share import parse_season_episode

    season, episode = parse_season_episode(filename, context)
    if episode <= 0:
        return None
    if season is None:
        return 1
    return int(season)


def tmdb_name_season_folder(filename: str, use_folders: bool) -> str:
    """从已经生成的 SxxExx 文件名得到季目录。单季或不启用时返回空。"""
    if not use_folders:
        return ""
    matched = re.search(r"[Ss](\d{1,2})[Ee]\d{1,4}", str(filename or ""))
    if not matched:
        return ""
    return season_folder_name(int(matched.group(1)))


def build_tmdb_filename(filename: str, meta: Optional[dict], is_dir: bool = False, include_folders: bool = False) -> Tuple[str, str]:
    if not meta:
        return "", "未匹配到 TMDB 元数据"
    title = sanitize_media_name(meta.get("title") or "")
    if not title:
        return "", "未匹配到 TMDB 元数据"
    year = str(meta.get("year") or "").strip()
    base = f"{title} ({year})" if year else title
    if is_dir:
        if not include_folders:
            return "", ""
        season = extract_folder_season(filename)
        if season is not None:
            return f"Season {season:02d}", ""
        return sanitize_media_name(base), ""
    ext = os.path.splitext(str(filename or ""))[1]
    if meta.get("media_type") == "movie":
        return sanitize_media_name(base) + ext, ""
    season, episode = extract_season_episode(filename)
    if not episode:
        return "", "无法识别剧集编号"
    season = season or 1
    counts = meta.get("episode_counts") or {}
    total = int(counts.get(str(season)) or 0)
    width = max(2, len(str(total))) if total else 2
    code = f"S{season:02d}E{episode:0{width}d}"
    return sanitize_media_name(f"{base} - {code}") + ext, ""
