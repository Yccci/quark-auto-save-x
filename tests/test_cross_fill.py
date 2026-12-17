import os
import tempfile
import time
import unittest
from unittest.mock import patch

from app.sdk.cross_fill import (
    JobStore,
    cross_fill_settings,
    clear_transit_folder,
    delete_empty_transit_folder,
    expand_quark_move_selection,
    _SpeedMeter,
    download_to_file,
    execute_job,
    format_speed,
    limit_cross_fill_files,
    materialize_share_file,
    match_transfer_task,
    new_job,
    run_batch,
    run_plugins_on_task,
    run_transfer_plugins,
    run_queued_job,
    space_report,
    task_wants_cross_fill,
    transit_folder_path,
    transit_usage,
)
from app.sdk.pan115_cipher import make_upload_payload
from app.sdk.pan115_upload import UploadRateLimited


class CrossFillTests(unittest.TestCase):
    def setUp(self):
        from app.sdk import cross_fill
        cross_fill._upload_done_at = 0.0

    def test_task_switch_defaults_off(self):
        self.assertFalse(task_wants_cross_fill({"provider": "115"}))
        self.assertFalse(task_wants_cross_fill({"provider": "115", "cross_fill": False}))
        self.assertFalse(task_wants_cross_fill({"provider": "quark", "cross_fill": True}))
        self.assertTrue(task_wants_cross_fill({"provider": "115", "cross_fill": True}))

    def test_settings_are_clamped(self):
        settings = cross_fill_settings({})
        self.assertEqual(settings["tmp_path"], "/app/Tmp")
        self.assertEqual(settings["max_files"], 0)
        self.assertEqual(cross_fill_settings({"cross_fill_max_files": 1})["max_files"], 0)
        self.assertEqual(settings["download_parallel"], 8)
        self.assertEqual(cross_fill_settings({"cross_fill_download_parallel": 4})["download_parallel"], 8)
        self.assertEqual(cross_fill_settings({"cross_fill_download_parallel": 2})["download_parallel"], 2)
        self.assertEqual(settings["download_files"], 1)
        self.assertEqual(settings["file_interval_seconds"], 15)
        tight = cross_fill_settings({
            "cross_fill_max_files": 99,
            "cross_fill_file_interval_seconds": 1,
            "cross_fill_download_parallel": 0,
            "cross_fill_backoff_seconds": 1,
        })
        self.assertEqual(tight["max_files"], 99)
        self.assertEqual(tight["file_interval_seconds"], 5)
        self.assertEqual(tight["download_parallel"], 1)
        self.assertEqual(cross_fill_settings({"cross_fill_download_parallel": 99})["download_parallel"], 8)
        self.assertEqual(cross_fill_settings({"cross_fill_download_files": 0})["download_files"], 1)
        self.assertEqual(cross_fill_settings({"cross_fill_download_files": 9})["download_files"], 5)
        self.assertEqual(tight["backoff_seconds"], 30)

    def test_finished_transfer_runs_active_plugins(self):
        class Plugin:
            def __init__(self, active=True, fail=False):
                self.is_active = active
                self.fail = fail
                self.calls = []

            def run(self, task, **kwargs):
                self.calls.append((task.get("taskname"), kwargs.get("account"), kwargs.get("rename_logs")))
                if self.fail:
                    raise RuntimeError("插件失败")
                task.setdefault("addition", {}).setdefault("emby", {})["media_id"] = "42"
                return task

        tasks = [
            {"taskname": "别的", "savepath": "/别的", "addition": {}},
            {"taskname": "剧", "savepath": "/剧", "addition": {"emby": {"try_match": False}}},
        ]
        job = new_job("剧", "a.mkv", 5, "fid", "cid", "/剧")
        active = Plugin()
        quiet = Plugin(active=False)
        broken = Plugin(fail=True)
        updated = run_transfer_plugins(
            job,
            tasks,
            {"emby": active, "quiet": quiet, "broken": broken},
            account="quark",
            defaults={"emby": {"try_match": True, "media_id": ""}},
        )
        self.assertEqual(active.calls, [("剧", "quark", [])])
        self.assertEqual(quiet.calls, [])
        self.assertEqual(broken.calls, [("剧", "quark", [])])
        self.assertEqual(updated["addition"]["emby"]["media_id"], "42")
        self.assertFalse(updated["addition"]["emby"]["try_match"])
        self.assertIsNone(run_transfer_plugins(new_job("没有", "a.mkv", 1, "fid", "cid", "/x"), tasks, {"emby": active}))
        self.assertEqual(match_transfer_task(job, tasks)["savepath"], "/剧")

    def test_share_receive_task_uses_chosen_path_and_task_plugins(self):
        from app.sdk.cross_fill import find_named_task, task_for_share_receive

        tasks = [
            {"taskname": "剧", "provider": "quark", "savepath": "/夸克", "addition": {"emby": {"media_id": "1"}}},
            {"taskname": "剧", "provider": "115", "savepath": "/订阅", "addition": {"emby": {"media_id": "9"}}},
        ]
        task = task_for_share_receive("剧", "手动/目录", tasks)
        self.assertEqual(task["savepath"], "手动/目录")
        self.assertEqual(task["addition"]["emby"]["media_id"], "9")
        quark = task_for_share_receive("剧", "夸克目录", tasks, "quark")
        self.assertEqual(quark["savepath"], "夸克目录")
        self.assertEqual(quark["addition"]["emby"]["media_id"], "1")
        self.assertEqual(tasks[1]["savepath"], "/订阅")
        self.assertIs(find_named_task("剧", tasks, "115"), tasks[1])
        missing = task_for_share_receive("", "根下", [])
        self.assertEqual(missing["savepath"], "根下")
        self.assertEqual(missing["addition"], {})

    def test_plugins_update_the_same_task(self):
        class Plugin:
            is_active = True

            def run(self, task, **kwargs):
                task["addition"]["emby"]["media_id"] = "7"
                return {"addition": task["addition"], "taskname": task["taskname"]}

        task = {"taskname": "剧", "addition": {"emby": {"try_match": False}}}
        updated = run_plugins_on_task(task, {"emby": Plugin()}, defaults={"emby": {"try_match": True, "media_id": ""}})
        self.assertIs(updated, task)
        self.assertEqual(task["addition"]["emby"]["media_id"], "7")
        self.assertFalse(task["addition"]["emby"]["try_match"])

    def test_transfer_controls_clear_stop_start_and_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            store = JobStore(os.path.join(directory, "jobs.json"))
            done = new_job("剧", "done.mkv", 1, "fid", "cid", "/剧")
            queued = new_job("剧", "wait.mkv", 1, "fid", "cid", "/剧", share_fid="share")
            failed = new_job("剧", "bad.mkv", 1, "", "cid", "/剧", share_fid="share-2")
            store.upsert(done)
            store.upsert(queued)
            store.upsert(failed)
            store.update(done["id"], status="done", message="完成", progress=100)
            store.update(failed["id"], status="failed", message="失败", progress=0)
            self.assertEqual(store.clear_finished(), 2)
            self.assertIsNone(store.get(done["id"]))
            self.assertIsNone(store.get(failed["id"]))
            self.assertEqual(store.stop_all(), 1)
            self.assertEqual(store.get(queued["id"])["status"], "cancelled")
            self.assertEqual(store.start_all(), 1)
            self.assertEqual(store.get(queued["id"])["status"], "queued")
            self.assertIsNotNone(store.delete_job(queued["id"]))
            self.assertIsNone(store.get(queued["id"]))
            self.assertEqual(store.clear_all(), 0)
            self.assertEqual(store.list_jobs(), [])

    def test_download_sends_the_real_url(self):
        class Response:
            status_code = 206

            def iter_content(self, _size):
                yield b"abcd"

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        class Http:
            def __init__(self):
                self.urls = []

            def get(self, url, headers=None, timeout=None, stream=None):
                self.urls.append(url)
                return Response()

        http = Http()
        with tempfile.TemporaryDirectory() as directory:
            dest = os.path.join(directory, "a.part")
            download_to_file("https://cdn.example/video", "cookie", dest, size=4, parallel=1, http=http)
            self.assertEqual(http.urls, ["https://cdn.example/video"])
            with open(dest, "rb") as handle:
                self.assertEqual(handle.read(), b"abcd")

    def test_download_assembles_ten_megabyte_style_parts(self):
        class Response:
            def __init__(self, start):
                self.status_code = 206
                self._body = bytes(range(start, start + 4))

            def iter_content(self, _size):
                yield self._body

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        class Http:
            def __init__(self):
                self.ranges = []

            def get(self, url, headers=None, timeout=None, stream=None):
                spec = headers["Range"]
                start = int(spec.split("=", 1)[1].split("-", 1)[0])
                self.ranges.append(spec)
                return Response(start)

        http = Http()
        with patch("app.sdk.cross_fill.SEGMENT_BYTES", 4):
            with tempfile.TemporaryDirectory() as directory:
                dest = os.path.join(directory, "a.part")
                download_to_file("https://cdn.example/video", "cookie", dest, size=8, parallel=2, http=http)
                with open(dest, "rb") as handle:
                    self.assertEqual(handle.read(), bytes(range(8)))
        self.assertCountEqual(http.ranges, ["bytes=0-3", "bytes=4-7"])

    def test_speed_text_uses_recent_bytes(self):
        self.assertEqual(format_speed(0), "")
        self.assertEqual(format_speed(512), "512 B/s")
        self.assertEqual(format_speed(1536), "1.5 KB/s")
        self.assertEqual(format_speed(1.5 * 1024 * 1024), "1.5 MB/s")
        clock = iter((100.0, 102.0))
        with patch("app.sdk.cross_fill.time.monotonic", side_effect=lambda: next(clock)):
            meter = _SpeedMeter()
            self.assertEqual(meter.note(2 * 1024 * 1024), "1.0 MB/s")

    def test_only_limited_files_are_kept(self):
        chosen = [{"file_name": str(index)} for index in range(4)]
        self.assertEqual(len(limit_cross_fill_files(chosen, 0)), 4)
        self.assertEqual(len(limit_cross_fill_files(chosen, 1)), 4)
        self.assertEqual(len(limit_cross_fill_files(chosen, 2)), 2)

    def test_space_report_counts_files_in_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            with open(os.path.join(directory, "cf-1.part"), "wb") as handle:
                handle.write(b"12345")
            report = space_report(directory)
            self.assertEqual(report["used"], 5)
            self.assertIsNotNone(report["available"])
            self.assertFalse(report["message"])

    def test_temp_file_removed_after_success_and_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            store = JobStore(os.path.join(directory, "jobs.json"))
            settings = cross_fill_settings({
                "cross_fill_tmp_path": directory,
                "cross_fill_file_interval_seconds": 5,
            })
            settings["file_interval_seconds"] = 0

            def download(_account, _job, dest, _settings, progress, _cancel):
                with open(dest, "wb") as handle:
                    handle.write(b"video")
                progress(5, 5)
                return {"sha1": "A" * 40, "size": 5}

            def upload(*_args, **_kwargs):
                return {"message": "秒传命中"}

            job = new_job("剧集", "a.mkv", 5, "fid", "cid", "/剧集")
            store.upsert(job)
            execute_job(job, None, "cookie", settings, store, download=download, upload=upload, remove_source=lambda *_args: None)
            self.assertFalse(os.path.exists(os.path.join(directory, job["id"] + ".part")))
            self.assertEqual(store.get(job["id"])["status"], "done")

            def fail_upload(*_args, **_kwargs):
                raise RuntimeError("上传失败")

            failed = new_job("剧集", "b.mkv", 5, "fid", "cid", "/剧集")
            store.upsert(failed)
            execute_job(failed, None, "cookie", settings, store, download=download, upload=fail_upload, remove_source=lambda *_args: None)
            self.assertFalse(os.path.exists(os.path.join(directory, failed["id"] + ".part")))
            self.assertEqual(store.get(failed["id"])["status"], "failed")

            removed = []
            kept = new_job("剧集", "c.mkv", 5, "fid-keep", "cid", "/剧集")
            kept["keep_source"] = True
            store.upsert(kept)
            execute_job(
                kept,
                None,
                "cookie",
                settings,
                store,
                download=download,
                upload=upload,
                remove_source=lambda *_args: removed.append("deleted"),
            )
            self.assertEqual(removed, [])
            self.assertEqual(store.get(kept["id"])["status"], "done")

    def test_rate_limit_stops_the_rest(self):
        with tempfile.TemporaryDirectory() as directory:
            store = JobStore(os.path.join(directory, "jobs.json"))
            settings = cross_fill_settings({
                "cross_fill_tmp_path": directory,
                "cross_fill_backoff_seconds": 30,
                "cross_fill_file_interval_seconds": 5,
            })
            jobs = []
            for name in ("a.mkv", "b.mkv"):
                job = new_job("剧集", name, 5, "fid", "cid", "/剧集")
                store.upsert(job)
                jobs.append(job)

            def download(_account, _job, dest, _settings, _progress, _cancel):
                with open(dest, "wb") as handle:
                    handle.write(b"video")
                return {"sha1": "B" * 40, "size": 5}

            def upload(*_args, **_kwargs):
                raise UploadRateLimited("115 上传接口限流")

            def runner(job):
                execute_job(job, None, "cookie", settings, store, download=download, upload=upload, remove_source=lambda *_args: None)

            run_batch(jobs, runner, store, 0)
            self.assertTrue(store.paused())
            self.assertEqual(store.get(jobs[0]["id"])["status"], "failed")
            self.assertEqual(store.get(jobs[1]["id"])["status"], "failed")
            self.assertIn("暂停", store.get(jobs[1]["id"])["message"])
            self.assertFalse(os.path.exists(os.path.join(directory, jobs[0]["id"] + ".part")))

    def test_empty_task_folder_is_deleted(self):
        class Account:
            def __init__(self, listing):
                self.listing = listing
                self.deleted = []

            def get_fids(self, _paths):
                return [{"fid": "task-folder"}]

            def ls_dir(self, _fid):
                return list(self.listing)

            def delete(self, ids):
                self.deleted.extend(ids)

        empty = Account([])
        self.assertTrue(delete_empty_transit_folder(empty, "剧名/第一季"))
        self.assertEqual(empty.deleted, ["task-folder"])
        self.assertEqual(transit_folder_path("剧名/第一季"), "/云下载/跨盘中转/剧名 第一季")

        kept = Account([{"fid": "file-1", "file_name": "a.mkv"}])
        with patch("app.sdk.cross_fill.time.sleep"):
            self.assertFalse(delete_empty_transit_folder(kept, "剧名"))
        self.assertEqual(kept.deleted, [])

    def test_empty_nested_transit_folder_is_removed(self):
        class Account:
            def __init__(self):
                self.dirs = {
                    "task": [{"fid": "sub", "dir": True, "file_name": "字幕"}],
                    "sub": [],
                }
                self.deleted = []

            def get_fids(self, _paths):
                return [{"fid": "task"}]

            def ls_dir(self, fid):
                return list(self.dirs.get(fid) or [])

            def delete(self, ids):
                self.deleted.extend(ids)
                for fid in ids:
                    self.dirs.pop(fid, None)
                for fid, children in list(self.dirs.items()):
                    self.dirs[fid] = [item for item in children if item.get("fid") not in ids]

        account = Account()
        self.assertTrue(delete_empty_transit_folder(account, "剧名"))
        self.assertEqual(account.deleted, ["sub", "task"])

    def test_expand_quark_move_keeps_folder_names(self):
        class Account:
            def ls_dir(self, fid):
                if fid == "show":
                    return [
                        {"fid": "ep", "file_name": "01.mkv", "dir": False, "size": 10},
                        {"fid": "sub", "file_name": "字幕", "dir": True},
                    ]
                if fid == "sub":
                    return [{"fid": "ass", "file_name": "01.ass", "dir": False, "size": 2}]
                return []

        files, empty = expand_quark_move_selection(Account(), [
            {"fid": "show", "file_name": "剧名", "dir": True},
            {"fid": "loose", "file_name": "海报.jpg", "dir": False, "size": 4},
        ])
        self.assertEqual(empty, [])
        self.assertEqual(
            [(item["file_name"], item["rel_dirs"]) for item in files],
            [("01.mkv", ["剧名"]), ("01.ass", ["剧名", "字幕"]), ("海报.jpg", [])],
        )

    def test_transit_usage_sums_nested_files_and_clear_keeps_root(self):
        class Account:
            def __init__(self):
                self.deleted = []
                self.dirs = {
                    "root": [
                        {"fid": "show", "dir": True, "file_name": "剧名"},
                        {"fid": "loose", "dir": False, "file_name": "a.mkv", "size": 100},
                    ],
                    "show": [
                        {"fid": "ep", "dir": False, "file_name": "01.mkv", "size": 250},
                        {"fid": "sub", "dir": True, "file_name": "字幕"},
                    ],
                    "sub": [{"fid": "ass", "dir": False, "file_name": "01.ass", "size": 3}],
                }

            def get_fids(self, paths):
                return [{"fid": "root"}] if paths == ["/云下载/跨盘中转"] else []

            def ls_dir(self, fid):
                return list(self.dirs.get(fid) or [])

            def delete(self, ids):
                self.deleted.extend(ids)
                self.dirs["root"] = []
                return {"code": 0}

        account = Account()
        usage = transit_usage(account)
        self.assertEqual(usage["size"], 353)
        self.assertEqual(usage["file_count"], 3)
        self.assertEqual(usage["size_text"], "353 B")
        self.assertEqual(usage["path"], "/云下载/跨盘中转")

        cleared = clear_transit_folder(account)
        self.assertEqual(account.deleted, ["show", "loose"])
        self.assertEqual(cleared["removed"], 2)
        self.assertEqual(cleared["size"], 0)
        self.assertEqual(cleared["file_count"], 0)

        class Missing:
            def get_fids(self, _paths):
                return []

        self.assertEqual(transit_usage(Missing())["size"], 0)
        self.assertEqual(transit_usage(None)["message"], "未配置夸克 Cookie")

    def test_background_queue_runs_one_job_and_leaves_the_next(self):
        with tempfile.TemporaryDirectory() as directory:
            store = JobStore(os.path.join(directory, "jobs.json"))
            first = new_job("剧", "a.mkv", 5, "fid-a", "cid", "/剧", share_fid="share-a", pwd_id="pwd")
            second = new_job("剧", "b.mkv", 5, "fid-b", "cid", "/剧")
            store.upsert(first)
            store.upsert(second)
            seen = []

            def run_one(job):
                seen.append(job["file_name"])
                store.update(job["id"], status="done", message="完成", progress=100)

            self.assertIsNotNone(store.claim_next_queued(2))
            second_claim = store.claim_next_queued(2)
            self.assertIsNotNone(second_claim)
            self.assertIsNone(store.claim_next_queued(2))
            store.update(second_claim["id"], status="queued", message="放回队列", progress=0)
            store.release_active(first["id"])
            store.update(first["id"], status="queued", message="放回队列", progress=0)

            done = run_queued_job(store, run_one)
            self.assertEqual(done["status"], "done")
            self.assertEqual(seen, ["a.mkv"])
            self.assertEqual(store.get(second["id"])["status"], "queued")
            store.set_pause(time.time() + 60)
            self.assertIsNone(store.claim_next_queued())
            store.set_pause(0)
            nxt = run_queued_job(store, run_one)
            self.assertEqual(nxt["file_name"], "b.mkv")

            store.update(first["id"], status="uploading", message="上传中")
            self.assertEqual(store.requeue_interrupted(), 1)
            self.assertEqual(store.get(first["id"])["status"], "queued")

    def test_materialize_records_quark_fid(self):
        class Account:
            def __init__(self):
                self.saved = None
                self.listing = []

            def get_fids(self, _paths):
                return []

            def mkdir(self, _path):
                return {"data": {"fid": "folder"}}

            def save_file(self, fids, tokens, folder, pwd, stoken):
                self.saved = (fids, tokens, folder, pwd, stoken)
                self.listing = [{"fid": "own-1", "file_name": "GOSICK 09.mp4", "size": 5, "dir": False}]
                return {"code": 0, "data": {}}

            def ls_dir(self, _fid):
                return list(self.listing)

        with tempfile.TemporaryDirectory() as directory:
            store = JobStore(os.path.join(directory, "jobs.json"))
            job = new_job(
                "gosick",
                "哥特萝莉侦探事件簿 (2011) - S01E09.mp4",
                5,
                "",
                "cid",
                "/tv",
                source_name="GOSICK 09.mp4",
                pwd_id="pwd",
                stoken="stoken",
                share_fid="share-file",
                share_fid_token="token",
            )
            store.upsert(job)
            account = Account()
            with patch("app.sdk.cross_fill.time.sleep"):
                refreshed = materialize_share_file(account, job, store)
            self.assertEqual(refreshed["quark_fid"], "own-1")
            self.assertEqual(account.saved[0], ["share-file"])
            self.assertEqual(account.saved[3], "pwd")

    def test_materialize_reuses_same_name_in_transit_folder(self):
        class Account:
            def __init__(self):
                self.saved = False

            def get_fids(self, _paths):
                return [{"fid": "folder"}]

            def save_file(self, *_args):
                self.saved = True
                return {"code": 0, "data": {}}

            def ls_dir(self, _fid):
                return [
                    {"fid": "old", "file_name": "GOSICK 09.mp4", "size": 5, "dir": False},
                    {"fid": "other", "file_name": "GOSICK 10.mp4", "size": 5, "dir": False},
                ]

        with tempfile.TemporaryDirectory() as directory:
            store = JobStore(os.path.join(directory, "jobs.json"))
            job = new_job(
                "gosick",
                "哥特萝莉侦探事件簿 (2011) - S01E09.mp4",
                5,
                "",
                "cid",
                "/tv",
                source_name="GOSICK 09.mp4",
                pwd_id="pwd",
                stoken="stoken",
                share_fid="share-file",
                share_fid_token="token",
            )
            store.upsert(job)
            account = Account()
            refreshed = materialize_share_file(account, job, store)
            self.assertEqual(refreshed["quark_fid"], "old")
            self.assertFalse(account.saved)
            self.assertNotEqual(store.get(job["id"])["message"], "正在转存到夸克中转目录")

    def test_cross_fill_choice_log_explains_unrecognized_episode_and_cap(self):
        from app.sdk.pan115_share import describe_cross_fill_choice

        lines = describe_cross_fill_choice(
            [
                {"file_name": "GOSICK 01.mp4"},
                {"file_name": "GOSICK 09.mp4"},
                {"file_name": "Show.S01E02.mkv"},
            ],
            ["哥特萝莉侦探事件簿 (2011) - S01E01.mp4"],
            missing_count=2,
            max_files=1,
        )
        text = "\n".join(lines)
        self.assertIn("115 已有同集，跳过 1 个", text)
        self.assertIn("GOSICK 01.mp4", text)
        self.assertIn("S01E01", text)
        self.assertIn("识别为缺集 2 个", text)
        self.assertIn("GOSICK 09.mp4", text)
        self.assertIn("S01E09", text)
        self.assertIn("S01E02", text)
        self.assertNotIn("认不出集数", text)
        self.assertIn("单次最多 1 个，缺 2 个，本轮只补 1 个", text)
        self.assertIn("115 文件名示例", text)

    def test_gosick_style_names_collapse_to_one_episode_and_prefer_4k(self):
        from app.sdk.pan115_share import choose_files_to_receive, episode_key, is_cross_fill_media

        self.assertEqual(episode_key("GOSICK 03.mp4"), "S01E03")
        self.assertEqual(episode_key("[Ygm] GOSICK [03][Ma10p_2160p][x265_flac_ass].mkv"), "S01E03")
        self.assertFalse(is_cross_fill_media("[Ygm] GOSICK [NCED02][Ma10p_2160p][x265_flac].mkv"))
        self.assertFalse(is_cross_fill_media("GOSICK 03.ass"))
        self.assertFalse(is_cross_fill_media("夸克网盘免费扩容获得SIVP.docx"))
        self.assertFalse(is_cross_fill_media("🔥直接点我：获取资源文档，加V群，每天更新.md"))
        self.assertEqual(episode_key("GOSICK 03.chs.ass"), "S01E03")
        media = [
            item for item in [
                {"file_name": "GOSICK 03.mp4", "size": 800},
                {"file_name": "[Ygm] GOSICK [03][Ma10p_2160p][x265_flac_ass].mkv", "size": 2000},
                {"file_name": "[Ygm] GOSICK [NCED02][Ma10p_2160p][x265_flac].mkv", "size": 100},
                {"file_name": "GOSICK 03.ass", "size": 1},
                {"file_name": "GOSICK 10.mp4", "size": 800},
            ] if is_cross_fill_media(item["file_name"])
        ]
        chosen = choose_files_to_receive(media, [], quality_priority="ultra")
        self.assertEqual(
            [item["file_name"] for item in chosen],
            [
                "[Ygm] GOSICK [03][Ma10p_2160p][x265_flac_ass].mkv",
                "GOSICK 10.mp4",
            ],
        )

    def test_subtitles_follow_the_selected_episode_and_keep_language(self):
        from app.sdk.pan115_share import choose_subtitles_to_receive, subtitle_language_tag

        videos = [{"file_name": "[Ygm] GOSICK [03][Ma10p_2160p].mkv", "size": 2000, "pwd_id": "4k"}]
        subs = [
            {"file_name": "GOSICK 03.ass", "size": 10, "pwd_id": "1080"},
            {"file_name": "GOSICK 03.chs.ass", "size": 12, "pwd_id": "1080"},
            {"file_name": "[Ygm] GOSICK [03].cht.ass", "size": 8, "pwd_id": "4k"},
            {"file_name": "GOSICK 10.ass", "size": 9, "pwd_id": "1080"},
        ]
        chosen = choose_subtitles_to_receive(subs, videos, ["哥特萝莉侦探事件簿 (2011) - S01E03.ass"])
        names = [item["file_name"] for item in chosen]
        self.assertEqual(names, ["GOSICK 03.chs.ass", "[Ygm] GOSICK [03].cht.ass"])
        self.assertEqual(subtitle_language_tag("GOSICK 03.chs.ass"), "chs")
        self.assertEqual(subtitle_language_tag("[Ygm] GOSICK [03].cht.ass"), "cht")

    def test_season_folder_episode_matches_existing_tmdb_name(self):
        from app.sdk.pan115_share import _name_for_identity, choose_files_to_receive
        from app.sdk.tmdb_naming import build_tmdb_filename

        existing = [_name_for_identity("01.mkv", "第一季")]
        self.assertEqual(existing, ["S01E01.mkv"])
        skipped = choose_files_to_receive(
            [{"file_name": "Show.S01E01.2160p.mkv", "size": 20, "context_name": ""}],
            ["庆余年 (2019) - S01E01.mp4"],
            quality_priority="ultra",
        )
        self.assertEqual(skipped, [])
        missing = choose_files_to_receive(
            [{"file_name": "02.mkv", "size": 20, "context_name": "第一季"}],
            existing,
            episode_counts={"1": 46},
            media_type="tv",
            quality_priority="ultra",
        )
        self.assertEqual([item["file_name"] for item in missing], ["02.mkv"])
        beyond = choose_files_to_receive(
            [{"file_name": "S01E99.mkv", "size": 20}],
            [],
            episode_counts={"1": 46},
            media_type="tv",
        )
        self.assertEqual(beyond, [])
        renamed, issue = build_tmdb_filename(
            "S01E02.mkv",
            {"title": "庆余年", "year": "2019", "media_type": "tv", "episode_counts": {"1": 46}},
        )
        self.assertEqual(issue, "")
        self.assertEqual(renamed, "庆余年 (2019) - S01E02.mkv")

    def test_tmdb_reject_reason_names_the_episode(self):
        from app.sdk.pan115_share import file_allowed_by_tmdb, tmdb_reject_reason

        movie = "超级倒霉日.2026.2160p.TrueHD.7.1.4.mkv"
        self.assertFalse(file_allowed_by_tmdb(movie, {}, "movie"))
        self.assertIn("S01E04", tmdb_reject_reason(movie, {}, "movie"))
        self.assertIn("电影只保留第 1 集", tmdb_reject_reason(movie, {}, "movie"))
        self.assertEqual(tmdb_reject_reason("超级倒霉日 (2026) 4K.mkv", {}, "movie"), "")
        self.assertIn("只有 10 集", tmdb_reject_reason("Show.S01E99.mkv", {"1": 10}, "tv"))

    def test_movie_keeps_one_video_and_drops_documents(self):
        from app.sdk.pan115_share import choose_files_to_receive, is_cross_fill_media

        files = [
            {"file_name": "超级倒霉日.2026.1080p.mp4", "size": 800},
            {"file_name": "Bad.Day.2026.2160p.mkv", "size": 4000},
            {"file_name": "夸克网盘免费扩容获得SIVP.docx", "size": 20},
            {"file_name": "🔥直接点我：获取资源文档，加V群，每天更新.md", "size": 5},
            {"file_name": "sample.trailer.mkv", "size": 30},
        ]
        media = [item for item in files if is_cross_fill_media(item["file_name"])]
        self.assertEqual(
            [item["file_name"] for item in media],
            ["超级倒霉日.2026.1080p.mp4", "Bad.Day.2026.2160p.mkv"],
        )
        chosen = choose_files_to_receive(files, [], media_type="movie", quality_priority="ultra")
        self.assertEqual([item["file_name"] for item in chosen], ["Bad.Day.2026.2160p.mkv"])
        again = choose_files_to_receive(
            files,
            ["超级倒霉日 (2026).mkv"],
            media_type="movie",
            quality_priority="ultra",
        )
        self.assertEqual(again, [])

    def test_unbound_tmdb_id_skips_auto_match(self):
        from app.sdk.tmdb_naming import resolve_tmdb_naming_meta

        meta, issue = resolve_tmdb_naming_meta(
            {"taskname": "超级倒霉日", "tmdb_id": 0, "use_tmdb_naming": True},
            {"tmdb": {"api_key": "x"}},
        )
        self.assertIsNone(meta)
        self.assertEqual(issue, "已解除 TMDB 绑定")

    def test_save_mode_defaults_by_provider(self):
        from quark_auto_save import task_save_mode

        self.assertEqual(task_save_mode({"provider": "115"}), "auto")
        self.assertEqual(task_save_mode({"provider": "quark"}), "manual")
        self.assertEqual(task_save_mode({"provider": "115", "save_mode": "manual"}), "manual")
        self.assertEqual(task_save_mode({"provider": "quark", "save_mode": "auto"}), "auto")

    def test_hdr_opt_in_skips_hdr_filenames_until_checked(self):
        from app.sdk.pan115_share import choose_files_to_receive, is_hdr_name

        self.assertTrue(is_hdr_name("Show.S01E01.2160p.HDR10.mkv"))
        self.assertTrue(is_hdr_name("Movie.2026.DoVi.mkv"))
        self.assertTrue(is_hdr_name("Movie.Dolby.Vision.mkv"))
        self.assertTrue(is_hdr_name("01.mkv", "杜比视界"))
        self.assertFalse(is_hdr_name("Show.S01E01.2160p.mkv"))
        self.assertFalse(is_hdr_name("Movie.2026.Atmos.mkv"))
        files = [
            {"file_name": "Show.S01E01.1080p.mkv", "size": 100},
            {"file_name": "Show.S01E01.2160p.HDR10.mkv", "size": 400},
            {"file_name": "Show.S01E02.2160p.DoVi.mkv", "size": 400},
            {"file_name": "Show.S01E02.1080p.mkv", "size": 80},
            {"file_name": "03.mkv", "size": 50, "context_name": "HDR 4K"},
        ]
        skipped = choose_files_to_receive(files, [], quality_priority="ultra", include_hdr=False)
        self.assertEqual(
            [item["file_name"] for item in skipped],
            ["Show.S01E01.1080p.mkv", "Show.S01E02.1080p.mkv"],
        )
        kept = choose_files_to_receive(files, [], quality_priority="ultra", include_hdr=True)
        self.assertEqual(
            [item["file_name"] for item in kept],
            ["Show.S01E01.2160p.HDR10.mkv", "Show.S01E02.2160p.DoVi.mkv", "03.mkv"],
        )

    def test_multi_season_show_gets_a_season_folder(self):
        from app.sdk.tmdb_naming import (
            season_folder_name,
            season_of_file,
            show_uses_season_folders,
            tmdb_name_season_folder,
        )

        multi = {"media_type": "tv", "episode_counts": {"1": 10, "2": 8}}
        single = {"media_type": "tv", "episode_counts": {"1": 10}}
        movie = {"media_type": "movie", "episode_counts": {}}
        self.assertTrue(show_uses_season_folders(multi))
        self.assertFalse(show_uses_season_folders(single))
        self.assertTrue(show_uses_season_folders(single, [1, 2]))
        self.assertFalse(show_uses_season_folders(movie, [1, 2]))
        self.assertTrue(show_uses_season_folders(None, [1, 2]))
        self.assertFalse(show_uses_season_folders(None, [1]))
        self.assertEqual(season_of_file("02.mkv", "第二季"), 2)
        self.assertEqual(season_of_file("剧.S01E03.mkv"), 1)
        self.assertEqual(tmdb_name_season_folder("庆余年 (2019) - S02E03.mkv", True), "Season 02")
        self.assertEqual(tmdb_name_season_folder("庆余年 (2019) - S02E03.mkv", False), "")
        self.assertEqual(season_folder_name(2), "Season 02")

    def test_saved_record_name_keeps_episode_for_progress(self):
        from app.sdk.pan115_share import progress_record_name

        self.assertEqual(progress_record_name("02.mkv", "第二季"), "S02E02.mkv")
        self.assertEqual(
            progress_record_name("庆余年 (2019) - S01E05.mkv"),
            "庆余年 (2019) - S01E05.mkv",
        )
        self.assertEqual(progress_record_name("海报.jpg", "第一季"), "海报.jpg")

    def test_upload_payload_can_be_built(self):
        packed = make_upload_payload({
            "userid": 1,
            "userkey": "abc",
            "fileid": "A" * 40,
            "filename": "第一集.mkv",
            "filesize": 5,
            "target": "U_1_0",
        })
        self.assertTrue(packed["params"]["k_ec"])
        self.assertTrue(packed["data"])

    def test_115_share_size_includes_folder(self):
        from app.sdk.pan115_share import fetch_115_share_detail

        def http_get(_url, _headers, _timeout):
            return {
                "state": True,
                "data": {
                    "count": 1,
                    "shareinfo": {"user_name": "甲", "file_size": "900"},
                    "list": [{"cid": "folder", "n": "剧集", "s": 900, "fc": 2}],
                },
            }

        detail = fetch_115_share_detail(
            "https://115.com/s/sizetest1",
            "cookie",
            rate_limit_seconds=0,
            cache_ttl_seconds=0,
            http_get=http_get,
        )
        self.assertEqual(detail["share_total_size"], 900)
        self.assertTrue(detail["share_has_files"])

        def http_get_folder(_url, _headers, _timeout):
            return {
                "state": True,
                "data": {
                    "count": 1,
                    "shareinfo": {"user_name": "乙"},
                    "list": [{"cid": "folder", "n": "剧集", "s": 1200, "fc": 3}],
                },
            }

        listed = fetch_115_share_detail(
            "https://115.com/s/sizetest2",
            "cookie",
            rate_limit_seconds=0,
            cache_ttl_seconds=0,
            http_get=http_get_folder,
        )
        self.assertEqual(listed["share_total_size"], 1200)

    def test_share_root_folder_ids_skip_files(self):
        from app.sdk.pan115_share import share_root_folder_ids

        ids = share_root_folder_ids({
            "list": [
                {"fid": "folder-1", "dir": True, "file_name": "第一季"},
                {"fid": "file-1", "dir": False, "file_name": "01.mkv"},
                {"fid": "folder-1", "dir": True, "file_name": "第一季"},
            ]
        })
        self.assertEqual(ids, ["folder-1"])

    def test_share_listed_ids_keep_folders_and_files(self):
        from app.sdk.pan115_share import share_listed_ids

        ids = share_listed_ids({
            "list": [
                {"fid": "folder-1", "dir": True},
                {"fid": "file-1", "dir": False},
                {"fid": "file-1", "dir": False},
            ]
        })
        self.assertEqual(ids, ["folder-1", "file-1"])

    def test_tmdb_renames_folders_to_title_or_season(self):
        from app.sdk.tmdb_naming import build_tmdb_filename

        movie = {"title": "超级倒霉日", "year": "2026", "media_type": "movie"}
        tv = {"title": "庆余年", "year": "2019", "media_type": "tv", "episode_counts": {"1": 46, "2": 50}}
        movie_folder, movie_issue = build_tmdb_filename(
            "超级倒霉日.2026.2160p", movie, is_dir=True, include_folders=True
        )
        self.assertEqual(movie_issue, "")
        self.assertEqual(movie_folder, "超级倒霉日 (2026)")
        season_folder, season_issue = build_tmdb_filename(
            "第一季", tv, is_dir=True, include_folders=True
        )
        self.assertEqual(season_issue, "")
        self.assertEqual(season_folder, "Season 01")
        show_folder, show_issue = build_tmdb_filename(
            "庆余年.2019.1080p", tv, is_dir=True, include_folders=True
        )
        self.assertEqual(show_issue, "")
        self.assertEqual(show_folder, "庆余年 (2019)")

    def test_share_read_log_is_one_line(self):
        from quark_auto_save import _share_read_summary

        line = _share_read_summary("0e95e6cbb9fb", [
            {"file_name": "fanart.jpg", "context_name": "超级倒霉日 (2026)"},
            {"file_name": "poster.jpg", "context_name": "超级倒霉日 (2026)"},
            {"file_name": "Bad Day (2026).mkv", "context_name": "超级倒霉日 (2026)"},
        ])
        self.assertEqual(
            line,
            "分享 0e95e6cbb9fb：1 个文件夹 超级倒霉日 (2026)，3 个文件，fanart.jpg、poster.jpg、Bad Day (2026).mkv",
        )


if __name__ == "__main__":
    unittest.main()
