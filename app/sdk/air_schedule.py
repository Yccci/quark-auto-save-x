"""按 TMDB 播出日推算任务该在星期几运行。"""

from datetime import datetime


def is_show_ended(status):
    text = str(status or "").strip()
    if text == "已完结":
        return True
    key = text.lower().replace(" ", "_")
    return key == "ended"


def weekday_number(value):
    """星期一为 1，星期日为 7。无法识别时返回 None。"""
    if value is None:
        return None
    if hasattr(value, "weekday"):
        try:
            return int(value.weekday()) + 1
        except Exception:
            return None
    text = str(value).strip()
    if len(text) >= 10:
        text = text[:10]
    try:
        return datetime.strptime(text, "%Y-%m-%d").weekday() + 1
    except Exception:
        return None


def air_weekdays_for_binding(status, air_dates):
    """绑定 TMDB 后要勾选的星期。已完结返回空列表，推算不出时返回 None。"""
    if is_show_ended(status):
        return []
    return infer_weekdays_from_dates(air_dates)


def infer_weekdays_from_dates(dates):
    """根据播出日期推算要勾选的星期。

    没有可用日期时返回 None。
    只出现一个星期几时，只返回这一天。
    出现 5 个及以上不同星期几时，视为每天更新，返回周一到周日。
    其余情况返回实际出现过的星期。
    """
    days = []
    for value in dates or []:
        day = weekday_number(value)
        if day:
            days.append(day)
    if not days:
        return None
    unique = sorted(set(days))
    if len(unique) >= 5:
        return [1, 2, 3, 4, 5, 6, 7]
    return unique


def _past_enddate(task, today):
    enddate = task.get("enddate") if isinstance(task, dict) else None
    if not enddate:
        return False
    try:
        return today > datetime.strptime(str(enddate), "%Y-%m-%d").date()
    except Exception:
        return False


def _manual_weekdays_allow(task, today):
    if _past_enddate(task, today):
        return False
    if not isinstance(task, dict) or "runweek" not in task or task.get("runweek") is None:
        return True
    runweek = task.get("runweek")
    if isinstance(runweek, (list, tuple)) and len(runweek) == 0:
        return False
    try:
        days = [int(day) for day in runweek]
    except (TypeError, ValueError):
        return True
    return (today.weekday() + 1) in days


def decide_auto_schedule(task, today, status, air_dates):
    """自动模式是否执行。

    status 为节目状态，air_dates 为用于推算的播出日期。
    推算不出星期时，沿用任务上已经勾选的星期。
    """
    today = today or datetime.now().date()
    weekdays = infer_weekdays_from_dates(air_dates)
    if is_show_ended(status):
        return {
            "run": False,
            "reason": "节目已完结，跳过",
            "weekdays": weekdays,
            "ended": True,
        }
    if weekdays:
        allowed = (today.weekday() + 1) in weekdays and not _past_enddate(task or {}, today)
        return {
            "run": allowed,
            "reason": "" if allowed else "任务不在执行周期内，跳过",
            "weekdays": weekdays,
            "ended": False,
        }
    allowed = _manual_weekdays_allow(task or {}, today)
    return {
        "run": allowed,
        "reason": "" if allowed else "任务不在执行周期内，跳过",
        "weekdays": None,
        "ended": False,
    }


def _task_tmdb_id(task):
    raw = task.get("tmdb_id") if isinstance(task, dict) else None
    if raw:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    calendar = task.get("calendar_info") if isinstance(task, dict) else None
    if not isinstance(calendar, dict):
        calendar = {}
    match = calendar.get("match") if isinstance(calendar.get("match"), dict) else {}
    for value in (match.get("tmdb_id"), calendar.get("tmdb_id")):
        if not value:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _task_season(task, show):
    calendar = task.get("calendar_info") if isinstance(task, dict) else None
    if not isinstance(calendar, dict):
        calendar = {}
    match = calendar.get("match") if isinstance(calendar.get("match"), dict) else {}
    for value in (
        match.get("latest_season_number"),
        calendar.get("latest_season_number"),
        task.get("matched_latest_season_number") if isinstance(task, dict) else None,
        (show or {}).get("latest_season_number"),
    ):
        if value in (None, ""):
            continue
        try:
            season = int(value)
        except (TypeError, ValueError):
            continue
        if season > 0:
            return season
    return None


def _show_for_task(task, db):
    tmdb_id = _task_tmdb_id(task)
    show = None
    if tmdb_id:
        try:
            show = db.get_show(int(tmdb_id))
        except Exception:
            show = None
    if show:
        return show
    name = ""
    if isinstance(task, dict):
        name = str(task.get("taskname") or task.get("task_name") or "").strip()
    if not name:
        return None
    try:
        cursor = db.conn.cursor()
        cursor.execute("SELECT tmdb_id, bound_task_names FROM shows")
        for row in cursor.fetchall() or []:
            bound = [part.strip() for part in str(row[1] or "").split(",") if part.strip()]
            if name in bound:
                return db.get_show(int(row[0]))
    except Exception:
        return None
    return None


def recent_air_dates(db, tmdb_id, season, limit=8):
    cursor = db.conn.cursor()
    cursor.execute(
        """
        SELECT air_date_local, air_date
        FROM episodes
        WHERE tmdb_id=? AND season_number=?
        ORDER BY CAST(episode_number AS INTEGER) DESC
        LIMIT ?
        """,
        (int(tmdb_id), int(season), int(limit)),
    )
    dates = []
    for local_date, air_date in cursor.fetchall() or []:
        value = (local_date or air_date or "").strip()
        if value:
            dates.append(value)
    return dates


def auto_schedule_allows(task, today=None, db=None):
    today = today or datetime.now().date()
    show = None
    dates = None
    try:
        if db is None:
            from app.sdk.db import CalendarDB
            db = CalendarDB()
        show = _show_for_task(task, db)
        season = _task_season(task, show)
        if show and season and show.get("tmdb_id"):
            dates = recent_air_dates(db, show.get("tmdb_id"), season)
    except Exception:
        show = show or None
        dates = None
    status = (show or {}).get("status") if isinstance(show, dict) else ""
    return decide_auto_schedule(task, today, status, dates)
