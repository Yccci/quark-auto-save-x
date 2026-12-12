"""115 任务的跨盘补源：从夸克下载缺集，再上传到 115。同一时间只处理一个文件。"""

import copy
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime

import requests

from .pan115_upload import UploadFailed, UploadRateLimited, upload_file

DEFAULT_TMP_PATH = "/app/Tmp"
DEFAULT_INTERVAL_SECONDS = 15
DEFAULT_MAX_FILES = 0
DEFAULT_DOWNLOAD_PARALLEL = 8
DEFAULT_DOWNLOAD_FILES = 1
DEFAULT_BACKOFF_SECONDS = 300
SEGMENT_BYTES = 32 * 1024 * 1024
PART_RETRIES = 3
READ_BUFFER = 64 * 1024
QUARK_CLIENT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 "
    "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
)
STATUS_TEXT = {
    "queued": "排队中",
    "downloading": "下载中",
    "uploading": "上传中",
    "done": "已完成",
    "failed": "失败",
    "cancelled": "已停止",
}

_store = None
_store_guard = threading.Lock()
_upload_lock = threading.Lock()
_upload_done_at = 0.0


def _download_parallel(value):
    """旧默认 4 提升到 8。其余仍限制在 1 到 8。"""
    if value in (None, "", 4, "4"):
        return DEFAULT_DOWNLOAD_PARALLEL
    return _clamp_int(value, DEFAULT_DOWNLOAD_PARALLEL, 1, 8)


def _clamp_int(value, fallback, low, high):
    try:
        number = int(float(fallback if value in (None, "") else value))
    except (TypeError, ValueError):
        number = int(fallback)
    return max(low, min(high, number))


def cross_fill_settings(config):
    data = config if isinstance(config, dict) else {}
    path = str(data.get("cross_fill_tmp_path") or DEFAULT_TMP_PATH).strip() or DEFAULT_TMP_PATH
    return {
        "tmp_path": path,
        "file_interval_seconds": _clamp_int(data.get("cross_fill_file_interval_seconds"), DEFAULT_INTERVAL_SECONDS, 5, 600),
        "max_files": _cross_fill_max_files(data.get("cross_fill_max_files")),
        "download_parallel": _download_parallel(data.get("cross_fill_download_parallel")),
        "download_files": _clamp_int(data.get("cross_fill_download_files"), DEFAULT_DOWNLOAD_FILES, 1, 5),
        "backoff_seconds": _clamp_int(data.get("cross_fill_backoff_seconds"), DEFAULT_BACKOFF_SECONDS, 30, 3600),
    }


def ensure_cross_fill_settings(data):
    if not isinstance(data, dict):
        return data
    settings = cross_fill_settings(data)
    data["cross_fill_tmp_path"] = settings["tmp_path"]
    data["cross_fill_file_interval_seconds"] = settings["file_interval_seconds"]
    data["cross_fill_max_files"] = settings["max_files"]
    data["cross_fill_download_parallel"] = settings["download_parallel"]
    data["cross_fill_download_files"] = settings["download_files"]
    data["cross_fill_backoff_seconds"] = settings["backoff_seconds"]
    return data


def task_wants_cross_fill(task):
    if not isinstance(task, dict):
        return False
    if str(task.get("provider") or "") != "115":
        return False
    return bool(task.get("cross_fill"))


def _cross_fill_max_files(value):
    """0 表示不限制。旧默认 1 会让一整季每轮只补一集，这里也当成不限制。"""
    if value in (None, "", 0, "0", 1, "1"):
        return 0
    return _clamp_int(value, 0, 0, 100)


def limit_cross_fill_files(chosen, max_files):
    count = _cross_fill_max_files(max_files)
    if count <= 0:
        return list(chosen or [])
    return list(chosen or [])[:count]


def format_bytes(size):
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        value = 0
    units = ("B", "KB", "MB", "GB", "TB")
    index = 0
    while value >= 1024 and index < len(units) - 1:
        value /= 1024
        index += 1
    if index == 0:
        return f"{int(value)} B"
    return f"{value:.1f} {units[index]}"


def space_report(path):
    target = str(path or "").strip() or DEFAULT_TMP_PATH
    if not os.path.isabs(target):
        return {
            "path": target,
            "available": None,
            "used": None,
            "available_text": "—",
            "used_text": "—",
            "message": "请填写绝对路径",
        }
    probe = target if os.path.isdir(target) else os.path.dirname(target)
    try:
        free = shutil.disk_usage(probe).free if probe and os.path.isdir(probe) else None
    except OSError as exc:
        return {
            "path": target,
            "available": None,
            "used": None,
            "available_text": "—",
            "used_text": "—",
            "message": str(exc),
        }
    used = 0
    message = ""
    if os.path.isdir(target):
        try:
            for name in os.listdir(target):
                full = os.path.join(target, name)
                if os.path.isfile(full):
                    used += os.path.getsize(full)
        except OSError as exc:
            message = str(exc)
    elif free is None:
        message = "目录不存在"
    return {
        "path": target,
        "available": free,
        "used": used,
        "available_text": format_bytes(free) if free is not None else "—",
        "used_text": format_bytes(used),
        "message": message,
    }


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class JobStore:
    def __init__(self, path):
        self.path = path

    def _load(self):
        if not os.path.exists(self.path):
            return {"pause_until": 0, "jobs": []}
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return {"pause_until": 0, "jobs": []}
        if not isinstance(data, dict):
            return {"pause_until": 0, "jobs": []}
        data["pause_until"] = float(data.get("pause_until") or 0)
        if not isinstance(data.get("jobs"), list):
            data["jobs"] = []
        return data

    def _save(self, data):
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        temporary = self.path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, self.path)

    def _mutate(self, editor):
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        with open(self.path + ".lock", "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            data = self._load()
            result = editor(data)
            self._save(data)
            return result

    def _read(self):
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, exist_ok=True)
        with open(self.path + ".lock", "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            return self._load()

    def paused(self):
        return time.time() < float(self._read().get("pause_until") or 0)

    def pause_until(self):
        return float(self._read().get("pause_until") or 0)

    def set_pause(self, until_ts):
        def editor(data):
            data["pause_until"] = float(until_ts or 0)
        self._mutate(editor)

    def list_jobs(self):
        jobs = list(self._read().get("jobs") or [])
        jobs.reverse()
        for job in jobs:
            job["status_text"] = STATUS_TEXT.get(job.get("status"), job.get("status") or "")
        return jobs

    def get(self, job_id):
        for job in self._read().get("jobs") or []:
            if job.get("id") == job_id:
                copied = dict(job)
                copied["status_text"] = STATUS_TEXT.get(copied.get("status"), copied.get("status") or "")
                return copied
        return None

    def upsert(self, job):
        def editor(data):
            jobs = data["jobs"]
            for index, item in enumerate(jobs):
                if item.get("id") == job.get("id"):
                    jobs[index] = job
                    return dict(job)
            jobs.append(job)
            _trim_jobs(data)
            return dict(job)
        return self._mutate(editor)

    def update(self, job_id, **fields):
        changes = dict(fields)

        def editor(data):
            for item in data["jobs"]:
                if item.get("id") != job_id:
                    continue
                incoming = dict(changes)
                if "cancel" in incoming:
                    item["cancel"] = bool(incoming.pop("cancel"))
                if item.get("cancel") and incoming.get("status") not in ("cancelled", "done", "failed"):
                    incoming["status"] = "cancelled"
                    incoming["message"] = "已停止"
                item.update(incoming)
                item["updated_at"] = _now()
                item["status_text"] = STATUS_TEXT.get(item.get("status"), item.get("status") or "")
                return dict(item)
            return None
        return self._mutate(editor)

    def claim_next_queued(self, max_downloading=1):
        """取最早一个排队任务并标成下载中。正在下载的文件数达到上限时返回空。"""
        limit = max(1, int(max_downloading or 1))

        def editor(data):
            if time.time() < float(data.get("pause_until") or 0):
                return None
            downloading = sum(1 for item in data["jobs"] if item.get("status") == "downloading")
            if downloading >= limit:
                return None
            for item in data["jobs"]:
                if item.get("status") != "queued" or item.get("cancel"):
                    continue
                item["status"] = "downloading"
                item["message"] = "准备传输"
                item["updated_at"] = _now()
                item["status_text"] = STATUS_TEXT["downloading"]
                data["active_id"] = item.get("id")
                return dict(item)
            return None
        return self._mutate(editor)

    def release_active(self, job_id):
        def editor(data):
            if str(data.get("active_id") or "") == str(job_id or ""):
                data["active_id"] = ""
            return None
        return self._mutate(editor)

    def requeue_interrupted(self):
        """进程中断后，把停在下载或上传中的任务放回队列。"""
        def editor(data):
            data["active_id"] = ""
            count = 0
            for item in data["jobs"]:
                if item.get("status") not in ("downloading", "uploading"):
                    continue
                item["status"] = "queued"
                item["message"] = "中断后重新排队"
                item["progress"] = 0
                item["updated_at"] = _now()
                item["status_text"] = STATUS_TEXT["queued"]
                count += 1
            return count
        return self._mutate(editor)

    def request_cancel(self, job_id):
        def editor(data):
            for item in data["jobs"]:
                if item.get("id") != job_id:
                    continue
                item["cancel"] = True
                if item.get("status") in ("queued", "failed", "done"):
                    item["status"] = "cancelled"
                    item["message"] = "已停止"
                    item["progress"] = 0
                elif item.get("status") in ("downloading", "uploading"):
                    item["message"] = "正在停止"
                item["updated_at"] = _now()
                item["status_text"] = STATUS_TEXT.get(item.get("status"), "")
                return dict(item)
            return None
        return self._mutate(editor)

    def delete_job(self, job_id):
        def editor(data):
            removed = None
            kept = []
            for item in data["jobs"]:
                if item.get("id") == job_id:
                    removed = dict(item)
                    continue
                kept.append(item)
            data["jobs"] = kept
            if str(data.get("active_id") or "") == str(job_id or ""):
                data["active_id"] = ""
            return removed
        return self._mutate(editor)

    def clear_finished(self):
        """清掉已经结束的任务。排队、下载中、上传中的留下。"""
        active = {"queued", "downloading", "uploading"}

        def editor(data):
            before = len(data["jobs"])
            data["jobs"] = [item for item in data["jobs"] if item.get("status") in active]
            if data.get("active_id") and not any(item.get("id") == data.get("active_id") for item in data["jobs"]):
                data["active_id"] = ""
            return before - len(data["jobs"])
        return self._mutate(editor)

    def clear_all(self):
        def editor(data):
            removed = len(data["jobs"])
            data["jobs"] = []
            data["active_id"] = ""
            return removed
        return self._mutate(editor)

    def stop_all(self):
        def editor(data):
            count = 0
            for item in data["jobs"]:
                if item.get("status") not in ("queued", "downloading", "uploading"):
                    continue
                item["cancel"] = True
                if item.get("status") == "queued":
                    item["status"] = "cancelled"
                    item["message"] = "已停止"
                    item["progress"] = 0
                    item["status_text"] = STATUS_TEXT["cancelled"]
                else:
                    item["message"] = "正在停止"
                item["updated_at"] = _now()
                count += 1
            return count
        return self._mutate(editor)

    def start_all(self):
        def editor(data):
            count = 0
            for item in data["jobs"]:
                if item.get("status") not in ("cancelled", "failed"):
                    continue
                if not item.get("quark_fid") and not item.get("share_fid"):
                    continue
                item["status"] = "queued"
                item["cancel"] = False
                item["message"] = "已加入传输队列"
                item["progress"] = 0
                item["updated_at"] = _now()
                item["status_text"] = STATUS_TEXT["queued"]
                count += 1
            return count
        return self._mutate(editor)


def _trim_jobs(data):
    jobs = data.get("jobs") or []
    if len(jobs) <= 200:
        return
    terminal = {"done", "failed", "cancelled"}
    kept = []
    overflow = len(jobs) - 200
    for job in jobs:
        if overflow and job.get("status") in terminal:
            overflow -= 1
            continue
        kept.append(job)
    data["jobs"] = kept[-200:]


def configure_store(path):
    global _store
    with _store_guard:
        _store = JobStore(path)
    return _store


def get_store():
    global _store
    with _store_guard:
        if _store is None:
            _store = JobStore(os.path.join("config", "cross_fill_jobs.json"))
        return _store


def new_job(taskname, file_name, size, quark_fid, target_cid, savepath, **extra):
    now = _now()
    job = {
        "id": uuid.uuid4().hex[:12],
        "taskname": str(taskname or ""),
        "file_name": str(file_name or ""),
        "size": int(size or 0),
        "quark_fid": str(quark_fid or ""),
        "target_cid": str(target_cid or "0"),
        "savepath": str(savepath or ""),
        "status": "queued",
        "status_text": STATUS_TEXT["queued"],
        "progress": 0,
        "message": "排队中",
        "cancel": False,
        "created_at": now,
        "updated_at": now,
    }
    for key in ("source_name", "pwd_id", "stoken", "share_fid", "share_fid_token", "context_name"):
        value = str((extra or {}).get(key) or "").strip()
        if value:
            job[key] = value
    return job


def _task_provider(item):
    return "115" if str((item or {}).get("provider") or "") == "115" else "quark"


def find_named_task(taskname, tasks, provider=""):
    """按任务名找到订阅任务。指定网盘时优先用那个网盘的任务。"""
    name = str(taskname or "").strip()
    if not name or not isinstance(tasks, list):
        return None
    named = [
        item for item in tasks
        if isinstance(item, dict) and str(item.get("taskname") or "").strip() == name
    ]
    if provider:
        wanted = "115" if provider == "115" else "quark"
        for item in named:
            if _task_provider(item) == wanted:
                return item
    return named[0] if named else None


def task_for_share_receive(taskname, target_path, tasks, provider="115"):
    """预览转存给插件用的任务。保存路径用刚选的目录，插件配置仍用原任务的。"""
    disk = "115" if provider == "115" else "quark"
    found = find_named_task(taskname, tasks, disk)
    task = copy.deepcopy(found) if found else {
        "taskname": str(taskname or "").strip(),
        "provider": disk,
        "addition": {},
    }
    path = str(target_path or "").strip().strip("/")
    if path:
        task["savepath"] = path
    return task


def match_transfer_task(job, tasks):
    """用任务名和保存路径找到这条传输对应的订阅任务。"""
    taskname = str((job or {}).get("taskname") or "").strip()
    if not taskname or not isinstance(tasks, list):
        return None
    named = [
        item for item in tasks
        if isinstance(item, dict) and str(item.get("taskname") or "").strip() == taskname
    ]
    savepath = str((job or {}).get("savepath") or "").strip()
    if savepath:
        for item in named:
            if str(item.get("savepath") or "").strip() == savepath:
                return item
    return named[0] if named else None


def _merge_plugin_defaults(task, defaults):
    addition = dict(task.get("addition") or {})
    for name, default in (defaults or {}).items():
        if not isinstance(default, dict):
            continue
        current = addition.get(name)
        if not isinstance(current, dict):
            addition[name] = dict(default)
            continue
        merged = dict(default)
        merged.update(current)
        addition[name] = merged
    task["addition"] = addition
    return task


def run_plugins_on_task(task, plugins, account=None, defaults=None, tree=None, rename_logs=None):
    """调用已启用的插件。某个插件失败不影响后面的，并就地更新这个任务。"""
    if not isinstance(task, dict):
        return task
    task = _merge_plugin_defaults(task, defaults)
    logs = [] if rename_logs is None else rename_logs
    for name, plugin in (plugins or {}).items():
        if not getattr(plugin, "is_active", False):
            continue
        try:
            updated = plugin.run(task, account=account, tree=tree, rename_logs=logs)
        except Exception as exc:
            logging.warning("触发插件 %s 失败: %s", name, exc)
            continue
        if isinstance(updated, dict) and updated is not task:
            task["addition"] = updated.get("addition", task.get("addition"))
    return task


def run_transfer_plugins(job, tasks, plugins, account=None, defaults=None):
    """传输完成后调用该任务已启用的插件。某个插件失败不影响后面的。"""
    found = match_transfer_task(job, tasks)
    if not found:
        return None
    return run_plugins_on_task(copy.deepcopy(found), plugins, account, defaults)


def _merge_cookie(base, extra):
    jar = {}
    for part in str(base or "").split(";"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        jar[key.strip()] = value.strip()
    for part in str(extra or "").split(";"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        jar[key.strip()] = value.strip()
    return "; ".join(f"{key}={value}" for key, value in jar.items())


def quark_download_target(account, fid):
    payload, set_cookie = account.download([fid])
    payload = payload if isinstance(payload, dict) else {}
    code = payload.get("code")
    message = str(payload.get("message") or "")
    if code == 23018 or "download file size limit" in message.lower():
        raise RuntimeError("夸克拒绝下载该大文件，请开通会员或换来源")
    data = payload.get("data") if isinstance(payload.get("data"), list) else []
    first = data[0] if data and isinstance(data[0], dict) else {}
    url = str(first.get("download_url") or "").strip()
    if code not in (0, None) or not url:
        raise RuntimeError(message or "获取夸克下载地址失败")
    size = int(first.get("size") or 0)
    cookie = _merge_cookie(getattr(account, "cookie", ""), set_cookie)
    return {"url": url, "cookie": cookie, "size": size, "file_name": str(first.get("file_name") or "")}


def _download_headers(cookie):
    return {
        "Cookie": cookie,
        "User-Agent": QUARK_CLIENT_UA,
        "Referer": "https://pan.quark.cn/",
        "Accept-Encoding": "identity",
    }


def _discover_size(url, headers, http):
    response = http.get(url, headers={**headers, "Range": "bytes=0-0"}, timeout=30, stream=True)
    try:
        if response.status_code == 206:
            span = str(response.headers.get("Content-Range") or "")
            total = span.rsplit("/", 1)[-1]
            if total.isdigit():
                return int(total)
        length = response.headers.get("Content-Length")
        if response.status_code == 200 and str(length or "").isdigit():
            return int(length)
    finally:
        response.close()
    return 0


def _download_session(parallel):
    """复用连接。以前每下一段都重新握手，单文件会被拖慢。"""
    session = requests.Session()
    pool = max(4, int(parallel or 1))
    adapter = requests.adapters.HTTPAdapter(pool_connections=pool, pool_maxsize=pool)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def _body_chunks(response):
    """按 OpenList CopyWithBuffer 的 64KB 从连接里读。整段收齐再写盘。"""
    raw = getattr(response, "raw", None)
    if raw is not None and hasattr(raw, "read"):
        try:
            raw.decode_content = False
        except Exception:
            pass
        while True:
            chunk = raw.read(READ_BUFFER)
            if not chunk:
                break
            yield chunk
        return
    for chunk in response.iter_content(READ_BUFFER):
        if chunk:
            yield chunk


def _read_exact(response, expected, cancel_check):
    buf = bytearray()
    for chunk in _body_chunks(response):
        if cancel_check and cancel_check():
            raise RuntimeError("已取消")
        need = expected - len(buf)
        if len(chunk) > need:
            chunk = chunk[:need]
        buf.extend(chunk)
        if len(buf) >= expected:
            break
    return buf


def _pwrite_all(fd, payload, offset):
    view = memoryview(payload)
    while view:
        wrote = os.pwrite(fd, view, offset)
        if wrote <= 0:
            raise RuntimeError("夸克下载写入失败")
        view = view[wrote:]
        offset += wrote


def _write_range_once(url, headers, start, end, fd, http, cancel_check):
    request_headers = dict(headers)
    request_headers["Range"] = f"bytes={start}-{end}"
    expected = end - start + 1
    with http.get(url, headers=request_headers, timeout=(20, 120), stream=True) as response:
        if response.status_code not in (200, 206):
            raise RuntimeError(f"夸克下载失败（HTTP {response.status_code}）")
        if response.status_code == 200 and start != 0:
            raise RuntimeError("夸克下载没有按分段返回")
        body = _read_exact(response, expected, cancel_check)
        if len(body) != expected:
            raise RuntimeError("夸克下载分段不完整")
        _pwrite_all(fd, body, start)


def _write_range(url, headers, start, end, fd, http, cancel_check=None, on_bytes=None):
    """一段失败最多再试 3 次，和 OpenList 的分片重试次数一样。进度只在这段写完后计一次。"""
    error = None
    for attempt in range(PART_RETRIES + 1):
        try:
            _write_range_once(url, headers, start, end, fd, http, cancel_check)
            if on_bytes:
                on_bytes(end - start + 1)
            return
        except RuntimeError as exc:
            if "已取消" in str(exc):
                raise
            error = exc
            if attempt >= PART_RETRIES:
                raise
            time.sleep(0.2 * (attempt + 1))
    if error:
        raise error


def format_speed(bytes_per_second):
    """把每秒字节数写成网速，例如 1.2 MB/s。"""
    rate = float(bytes_per_second or 0)
    if rate <= 0:
        return ""
    units = ("B/s", "KB/s", "MB/s", "GB/s")
    index = 0
    while index < len(units) - 1 and rate >= 1024:
        rate /= 1024
        index += 1
    if index == 0:
        return f"{int(rate)} {units[index]}"
    while index < len(units) - 1 and rate >= 999.95:
        rate /= 1024
        index += 1
    return f"{rate:.1f} {units[index]}"


class _SpeedMeter:
    """按相邻两次进度的字节差计算当前网速。"""

    def __init__(self):
        self.reset()

    def reset(self):
        self.at = time.monotonic()
        self.done = 0
        self.text = ""

    def note(self, done):
        now = time.monotonic()
        current = max(0, int(done or 0))
        elapsed = now - self.at
        delta = current - self.done
        if elapsed < 0.2 and delta < 256 * 1024:
            return self.text
        if elapsed <= 0 or delta < 0:
            self.at = now
            self.done = current
            return self.text
        self.text = format_speed(delta / elapsed)
        self.at = now
        self.done = current
        return self.text


def download_to_file(url, cookie, dest, size=0, parallel=1, progress=None, cancel_check=None, http=None):
    workers = max(1, min(int(parallel or 1), 8))
    own_session = http is None
    sender = http or _download_session(workers)
    headers = _download_headers(cookie)
    try:
        return _download_with_sender(url, sender, headers, dest, size, workers, progress, cancel_check)
    finally:
        if own_session:
            sender.close()


def _download_with_sender(url, sender, headers, dest, size, workers, progress, cancel_check):
    total = int(size or 0)
    if total <= 0:
        total = _discover_size(url, headers, sender)
    if cancel_check and cancel_check():
        raise RuntimeError("已取消")
    if total <= 0:
        hasher = hashlib.sha1()
        written = 0
        with sender.get(url, headers=headers, timeout=300, stream=True) as response:
            if response.status_code >= 400:
                raise RuntimeError(f"夸克下载失败（HTTP {response.status_code}）")
            with open(dest, "wb") as handle:
                for chunk in response.iter_content(1024 * 1024):
                    if cancel_check and cancel_check():
                        raise RuntimeError("已取消")
                    if not chunk:
                        continue
                    handle.write(chunk)
                    hasher.update(chunk)
                    written += len(chunk)
                    if progress:
                        progress(written, written)
        return {"sha1": hasher.hexdigest().upper(), "size": written}

    with open(dest, "wb") as handle:
        handle.truncate(total)
    fd = os.open(dest, os.O_RDWR)
    ranges = []
    start = 0
    while start < total:
        end = min(start + SEGMENT_BYTES, total) - 1
        ranges.append((start, end))
        start = end + 1
    done = {"bytes": 0}
    lock = threading.Lock()
    last_emit = {"at": 0.0}

    def add_bytes(count):
        emit = None
        with lock:
            done["bytes"] += int(count or 0)
            current = done["bytes"]
            now = time.monotonic()
            if progress and (current >= total or now - last_emit["at"] >= 0.4):
                last_emit["at"] = now
                emit = current
        if emit is not None:
            progress(emit, total)

    def one(pair):
        if cancel_check and cancel_check():
            raise RuntimeError("已取消")
        begin, end = pair
        _write_range(url, headers, begin, end, fd, sender, cancel_check, add_bytes)

    try:
        if workers == 1:
            for pair in ranges:
                one(pair)
        else:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(one, pair) for pair in ranges]
                for future in as_completed(futures):
                    future.result()
    finally:
        os.close(fd)
    return {"sha1": _hash_file(dest), "size": total}


def _hash_file(path):
    hasher = hashlib.sha1()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().upper()


def _remove_file(path):
    if path and os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _delete_quark_source(account, fid):
    if account is None or not fid or not hasattr(account, "delete"):
        return
    try:
        account.delete([fid])
    except Exception:
        return


TRANSIT_ROOT = "/云下载/跨盘中转"


def transit_folder_path(taskname):
    cleaned = re.sub(r'[\\/:*?"<>|]+', " ", str(taskname or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)[:80].strip() or "未命名"
    return f"{TRANSIT_ROOT}/{cleaned}"


def _remove_empty_transit_children(account, folder_fid, depth=0):
    """删掉空的子目录，方便任务目录在文件传完后被清掉。"""
    if depth >= 8 or not folder_fid:
        return
    try:
        listing = account.ls_dir(folder_fid)
    except Exception:
        return
    if not isinstance(listing, list):
        return
    for item in listing:
        if isinstance(item, dict) and item.get("dir") and item.get("fid"):
            _remove_empty_transit_children(account, item.get("fid"), depth + 1)
    try:
        listing = account.ls_dir(folder_fid)
    except Exception:
        return
    if not isinstance(listing, list):
        return
    for item in listing:
        if not isinstance(item, dict) or not item.get("dir") or not item.get("fid"):
            continue
        try:
            children = account.ls_dir(item.get("fid"))
        except Exception:
            continue
        if isinstance(children, list) and not children:
            try:
                account.delete([item.get("fid")])
            except Exception:
                continue


def _item_file_size(item):
    try:
        return max(0, int((item or {}).get("size") or (item or {}).get("file_size") or 0))
    except (TypeError, ValueError):
        return 0


def expand_quark_move_selection(account, items, depth=0):
    """把选中的夸克文件和文件夹展开成待传输文件。空文件夹单独返回，方便在 115 建出同样的目录。"""
    files = []
    empty_dirs = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        found, empty = _expand_quark_move_item(account, item, [], [], depth)
        files.extend(found)
        empty_dirs.extend(empty)
    return files, empty_dirs


def _expand_quark_move_item(account, item, rel_dirs, parent_fids, depth):
    fid = str((item or {}).get("fid") or "").strip()
    name = str((item or {}).get("file_name") or "").strip() or "未命名"
    if not fid:
        return [], []
    if not item.get("dir"):
        return [{
            "quark_fid": fid,
            "file_name": name,
            "size": _item_file_size(item),
            "rel_dirs": list(rel_dirs),
            "cleanup_dir_fids": list(reversed(parent_fids)),
        }], []
    if depth >= 8:
        raise RuntimeError(f"文件夹层级过深: {name}")
    if account is None or not hasattr(account, "ls_dir"):
        raise RuntimeError(f"无法读取文件夹: {name}")
    listing = account.ls_dir(fid)
    if isinstance(listing, dict):
        raise RuntimeError(str(listing.get("error") or f"无法读取文件夹: {name}"))
    if not isinstance(listing, list):
        raise RuntimeError(f"无法读取文件夹: {name}")
    files = []
    empty_dirs = []
    for child in listing:
        if not isinstance(child, dict):
            continue
        found, empty = _expand_quark_move_item(
            account,
            child,
            rel_dirs + [name],
            parent_fids + [fid],
            depth + 1,
        )
        files.extend(found)
        empty_dirs.extend(empty)
    if not files:
        empty_dirs.append({"fid": fid, "rel_dirs": rel_dirs + [name]})
    return files, empty_dirs


def delete_empty_transit_folder(account, taskname):
    """任务目录里已经没有文件时，删掉任务名这一层。上层「跨盘中转」保留。"""
    if account is None or not hasattr(account, "get_fids") or not hasattr(account, "delete"):
        return False
    path = transit_folder_path(taskname)
    try:
        found = account.get_fids([path]) or []
    except Exception:
        return False
    folder_fid = str((found[0] or {}).get("fid") or "") if found else ""
    if not folder_fid or not hasattr(account, "ls_dir"):
        return False
    for _ in range(3):
        _remove_empty_transit_children(account, folder_fid)
        try:
            listing = account.ls_dir(folder_fid)
        except Exception:
            return False
        if not isinstance(listing, list):
            return False
        if not listing:
            try:
                account.delete([folder_fid])
            except Exception:
                return False
            return True
        time.sleep(1)
    return False


def _list_children(account, folder_fid):
    if not folder_fid or not hasattr(account, "ls_dir"):
        return []
    try:
        listing = account.ls_dir(folder_fid)
    except Exception:
        return []
    return listing if isinstance(listing, list) else []


def _item_size(item):
    try:
        return max(0, int((item or {}).get("size") or (item or {}).get("file_size") or 0))
    except (TypeError, ValueError):
        return 0


def _sum_transit_tree(account, folder_fid, depth=0):
    total = 0
    count = 0
    if depth >= 8:
        return total, count
    for item in _list_children(account, folder_fid):
        if not isinstance(item, dict):
            continue
        if item.get("dir"):
            child = str(item.get("fid") or "")
            if not child:
                continue
            sub_size, sub_count = _sum_transit_tree(account, child, depth + 1)
            total += sub_size
            count += sub_count
            continue
        total += _item_size(item)
        count += 1
    return total, count


def _transit_folder_fid(account):
    found = account.get_fids([TRANSIT_ROOT]) or []
    if not found or not isinstance(found[0], dict):
        return ""
    return str(found[0].get("fid") or "")


def transit_usage(account):
    """统计夸克「跨盘中转」目录里全部文件的大小。目录不存在时记为 0。"""
    report = {
        "path": TRANSIT_ROOT,
        "size": 0,
        "file_count": 0,
        "size_text": format_bytes(0),
        "message": "",
    }
    if account is None or not hasattr(account, "get_fids"):
        report["size_text"] = "—"
        report["message"] = "未配置夸克 Cookie"
        return report
    try:
        folder_fid = _transit_folder_fid(account)
    except Exception as exc:
        report["size_text"] = "—"
        report["message"] = str(exc) or "读取跨盘中转失败"
        return report
    if not folder_fid:
        return report
    size, count = _sum_transit_tree(account, folder_fid)
    report["size"] = size
    report["file_count"] = count
    report["size_text"] = format_bytes(size)
    return report


def clear_transit_folder(account):
    """删除跨盘中转目录下的全部内容，保留「跨盘中转」这一层。"""
    if account is None or not hasattr(account, "get_fids") or not hasattr(account, "delete"):
        report = transit_usage(None)
        return report
    try:
        folder_fid = _transit_folder_fid(account)
    except Exception as exc:
        report = transit_usage(None)
        report["message"] = str(exc) or "读取跨盘中转失败"
        report["removed"] = 0
        return report
    removed = 0
    if folder_fid:
        fids = []
        for item in _list_children(account, folder_fid):
            fid = str((item or {}).get("fid") or "") if isinstance(item, dict) else ""
            if fid:
                fids.append(fid)
        try:
            for start in range(0, len(fids), 50):
                batch = fids[start:start + 50]
                result = account.delete(batch)
                if isinstance(result, dict) and result.get("code") not in (0, None):
                    raise RuntimeError(result.get("message") or "清空跨盘中转失败")
                data = result.get("data") if isinstance(result, dict) else None
                task_id = data.get("task_id") if isinstance(data, dict) else None
                if task_id and hasattr(account, "query_task"):
                    account.query_task(task_id, quiet=True)
                removed += len(batch)
        except Exception as exc:
            report = transit_usage(account)
            report["removed"] = removed
            report["message"] = str(exc) or "清空跨盘中转失败"
            return report
    report = transit_usage(account)
    report["removed"] = removed
    return report


def _begin_upload(interval_seconds):
    """同一时间只上传一个文件到 115，并守住文件间隔。"""
    global _upload_done_at
    _upload_lock.acquire()
    gap = float(interval_seconds or 0)
    if _upload_done_at and gap > 0:
        wait = gap - (time.time() - _upload_done_at)
        if wait > 0:
            time.sleep(wait)


def _end_upload():
    global _upload_done_at
    _upload_done_at = time.time()
    _upload_lock.release()


def execute_job(job, account, cookie_115, settings, store, download=None, upload=None, remove_source=None):
    """下载到临时目录并上传到 115。无论成功、失败还是取消，结束时都删除临时文件。"""
    settings = settings or cross_fill_settings({})
    local_path = os.path.join(settings["tmp_path"], f"{job.get('id')}.part")
    job_id = job.get("id")

    def cancelled():
        current = store.get(job_id)
        if not current:
            return True
        return bool(current.get("cancel"))

    def report(status, message, progress, speed_text=""):
        return store.update(
            job_id,
            status=status,
            message=message,
            progress=int(progress or 0),
            speed_text=speed_text or "",
            local_path="",
        )

    try:
        os.makedirs(settings["tmp_path"], exist_ok=True)
    except OSError as exc:
        report("failed", f"临时目录不可用: {exc}", 0)
        return store.get(job_id)

    if cancelled() or store.paused():
        message = "已停止" if cancelled() else "115 上传限流，本轮已暂停"
        report("cancelled" if cancelled() else "failed", message, 0)
        return store.get(job_id)

    size = int(job.get("size") or 0)
    try:
        free = shutil.disk_usage(settings["tmp_path"]).free
    except OSError:
        free = None
    needed = 0
    for item in store.list_jobs():
        if item.get("status") == "downloading":
            needed += int(item.get("size") or 0)
    if needed and free is not None and free < needed + 64 * 1024 * 1024:
        report("failed", "临时目录空间不足", 0)
        return store.get(job_id)

    try:
        report("downloading", "正在从夸克下载", 0)
        speed = _SpeedMeter()

        def on_download(done, total):
            if total:
                report("downloading", "正在从夸克下载", min(99, int(done * 100 / total)), speed.note(done))

        if download is None:
            target = quark_download_target(account, job.get("quark_fid"))
            info = download_to_file(
                target["url"],
                target["cookie"],
                local_path,
                target.get("size") or size,
                settings["download_parallel"],
                on_download,
                cancelled,
            )
        else:
            info = download(account, job, local_path, settings, on_download, cancelled)
        if cancelled():
            report("cancelled", "已停止", 0)
            return store.get(job_id)
        info = info if isinstance(info, dict) else {}
        report("uploading", "等待上传到 115", 0)
        _begin_upload(settings.get("file_interval_seconds"))
        try:
            if cancelled() or store.paused():
                message = "已停止" if cancelled() else "115 上传限流，本轮已暂停"
                report("cancelled" if cancelled() else "failed", message, 0)
                return store.get(job_id)
            report("uploading", "正在上传到 115", 0)
            speed.reset()

            def on_upload(done, total):
                if total:
                    report("uploading", "正在上传到 115", min(99, int(done * 100 / total)), speed.note(done))

            if upload is None:
                result = upload_file(
                    cookie_115,
                    local_path,
                    job.get("file_name"),
                    job.get("target_cid") or "0",
                    info.get("sha1") or "",
                    int(info.get("size") or size or 0),
                    on_upload,
                    cancelled,
                )
            else:
                result = upload(cookie_115, local_path, job, info, settings, on_upload, cancelled)
            result = result if isinstance(result, dict) else {}
            report("done", result.get("message") or "完成", 100)
        finally:
            _end_upload()
        if not job.get("keep_source"):
            remover = remove_source or (lambda acc, item: _delete_quark_source(acc, item.get("quark_fid")))
            remover(account, job)
        return store.get(job_id)
    except UploadRateLimited as exc:
        store.set_pause(time.time() + int(settings["backoff_seconds"]))
        report("failed", str(exc) or "115 上传限流，已暂停后续补源", 0)
        raise
    except Exception as exc:
        if cancelled() or str(exc) == "已取消":
            report("cancelled", "已停止", 0)
        else:
            report("failed", str(exc) or "跨盘补源失败", 0)
        return store.get(job_id)
    finally:
        _remove_file(local_path)


def _match_saved_file(listing, name, size):
    matches = [
        item for item in listing or []
        if isinstance(item, dict) and not item.get("dir") and item.get("file_name") == name
    ]
    if not matches:
        return None
    if size:
        sized = [item for item in matches if int(item.get("size") or 0) == int(size)]
        if sized:
            return sized[-1]
    return matches[-1]


def _ensure_quark_folder(account, path):
    found = account.get_fids([path]) or []
    if found and found[0].get("fid"):
        return found[0]["fid"]
    created = account.mkdir(path)
    data = created.get("data") if isinstance(created, dict) else {}
    fid = str((data or {}).get("fid") or "")
    if fid:
        return fid
    found = account.get_fids([path]) or []
    if found and found[0].get("fid"):
        return found[0]["fid"]
    message = created.get("message") if isinstance(created, dict) else ""
    raise RuntimeError(message or "创建夸克中转目录失败")


def _listing_of(account, folder_fid):
    listing = account.ls_dir(folder_fid) if hasattr(account, "ls_dir") else []
    return listing if isinstance(listing, list) else []


def _bind_transit_file(store, current, matched, size):
    store.update(
        current.get("id"),
        quark_fid=str(matched.get("fid")),
        size=int(matched.get("size") or size),
    )
    refreshed = store.get(current.get("id")) or dict(current)
    refreshed["quark_fid"] = str(matched.get("fid"))
    return refreshed


def materialize_share_file(account, job, store):
    """把分享文件转存进夸克中转目录，并记下网盘文件编号。已经有编号或同名文件时直接用现成的。"""
    current = dict(job or {})
    if current.get("quark_fid"):
        return current
    share_fid = str(current.get("share_fid") or "")
    pwd_id = str(current.get("pwd_id") or "")
    if not share_fid or not pwd_id:
        raise RuntimeError("缺少夸克分享文件，无法转入中转目录")
    folder_fid = _ensure_quark_folder(account, transit_folder_path(current.get("taskname")))
    source_name = current.get("source_name") or current.get("file_name")
    size = int(current.get("size") or 0)
    existing = _match_saved_file(_listing_of(account, folder_fid), source_name, size)
    if existing and existing.get("fid"):
        return _bind_transit_file(store, current, existing, size)
    store.update(current.get("id"), status="downloading", message="正在转存到夸克中转目录", progress=0)
    result = account.save_file(
        [share_fid],
        [str(current.get("share_fid_token") or "")],
        folder_fid,
        pwd_id,
        str(current.get("stoken") or ""),
    )
    code = result.get("code") if isinstance(result, dict) else -1
    if code == 0:
        task_id = ((result.get("data") or {}).get("task_id"))
        if task_id and hasattr(account, "query_task"):
            account.query_task(task_id, quiet=True)
    elif code not in (41017,):
        message = result.get("message") if isinstance(result, dict) else ""
        raise RuntimeError(message or "夸克转存到中转目录失败")
    for _ in range(3):
        time.sleep(1)
        matched = _match_saved_file(_listing_of(account, folder_fid), source_name, size)
        if matched and matched.get("fid"):
            return _bind_transit_file(store, current, matched, size)
    raise RuntimeError("夸克中转目录里没有找到这个文件")


def finish_claimed_job(store, job, run_one):
    """执行一个已经从队列取出的任务。"""
    try:
        run_one(job)
    except Exception as exc:
        current = store.get(job.get("id")) or {}
        if current.get("status") in ("queued", "downloading", "uploading"):
            store.update(job.get("id"), status="failed", message=str(exc) or "跨盘补源失败", progress=0)
    finally:
        current = store.get(job.get("id")) or {}
        if current.get("status") in ("queued", "downloading", "uploading"):
            store.update(job.get("id"), status="failed", message=current.get("message") or "跨盘补源中断", progress=0)
        store.release_active(job.get("id"))
    return store.get(job.get("id"))


def run_queued_job(store, run_one, max_downloading=1):
    """执行一个排队任务。没有空闲下载名额时返回空。"""
    job = store.claim_next_queued(max_downloading)
    if not job:
        return None
    return finish_claimed_job(store, job, run_one)


_worker_started = False


def start_background_worker(run_one, interval_seconds, poll_seconds=2, file_parallel=None):
    """在常驻进程里处理传输队列。下载可以并行，上传到 115 仍然一个一个来。"""
    global _worker_started
    with _store_guard:
        if _worker_started:
            return False
        _worker_started = True

    def loop():
        lock_path = get_store().path + ".worker"
        while True:
            handle = None
            try:
                directory = os.path.dirname(lock_path)
                if directory:
                    os.makedirs(directory, exist_ok=True)
                handle = open(lock_path, "a+")
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(max(1, float(poll_seconds or 2)))
                    continue
                get_store().requeue_interrupted()
                while True:
                    try:
                        limit = file_parallel() if callable(file_parallel) else file_parallel
                        limit = max(1, min(5, int(limit or 1)))
                    except (TypeError, ValueError):
                        limit = 1
                    job = get_store().claim_next_queued(limit)
                    if job:
                        threading.Thread(
                            target=finish_claimed_job,
                            args=(get_store(), job, run_one),
                            name="cross-fill-file",
                            daemon=True,
                        ).start()
                        continue
                    time.sleep(max(1, float(poll_seconds or 2)))
            except Exception:
                time.sleep(max(1, float(poll_seconds or 2)))
            finally:
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass

    threading.Thread(target=loop, name="cross-fill-worker", daemon=True).start()
    return True


def run_batch(jobs, runner, store, interval_seconds):
    """串行执行。遇到 115 限流后，本轮剩下的文件不再上传。"""
    for index, job in enumerate(jobs or []):
        if store.paused():
            store.update(job.get("id"), status="failed", message="115 上传限流，本轮已暂停", progress=0)
            continue
        if index > 0 and interval_seconds:
            time.sleep(float(interval_seconds))
            if store.paused():
                store.update(job.get("id"), status="failed", message="115 上传限流，本轮已暂停", progress=0)
                continue
        try:
            runner(job)
        except UploadRateLimited:
            for rest in (jobs or [])[index + 1:]:
                store.update(rest.get("id"), status="failed", message="115 上传限流，本轮已暂停", progress=0)
            return
        except UploadFailed as exc:
            store.update(job.get("id"), status="failed", message=str(exc) or "上传失败", progress=0)
        except Exception as exc:
            current = store.get(job.get("id")) or {}
            if current.get("status") == "queued":
                store.update(job.get("id"), status="failed", message=str(exc) or "跨盘补源失败", progress=0)
