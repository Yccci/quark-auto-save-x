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


def resolve_tmdb_naming_meta(task: Optional[dict], config: Optional[dict]) -> Tuple[Optional[dict], str]:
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
