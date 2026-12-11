import os
import tempfile
import unittest

from app.sdk.cross_fill import (
    JobStore,
    cross_fill_settings,
    execute_job,
    limit_cross_fill_files,
    new_job,
    run_batch,
    space_report,
    task_wants_cross_fill,
)
from app.sdk.pan115_cipher import make_upload_payload
from app.sdk.pan115_upload import UploadRateLimited


class CrossFillTests(unittest.TestCase):
    def test_task_switch_defaults_off(self):
        self.assertFalse(task_wants_cross_fill({"provider": "115"}))
        self.assertFalse(task_wants_cross_fill({"provider": "115", "cross_fill": False}))
        self.assertFalse(task_wants_cross_fill({"provider": "quark", "cross_fill": True}))
        self.assertTrue(task_wants_cross_fill({"provider": "115", "cross_fill": True}))

    def test_settings_are_clamped(self):
        settings = cross_fill_settings({})
        self.assertEqual(settings["tmp_path"], "/app/Tmp")
        self.assertEqual(settings["max_files"], 1)
        self.assertEqual(settings["download_parallel"], 1)
        self.assertEqual(settings["file_interval_seconds"], 15)
        tight = cross_fill_settings({
            "cross_fill_max_files": 99,
            "cross_fill_file_interval_seconds": 1,
            "cross_fill_download_parallel": 0,
            "cross_fill_backoff_seconds": 1,
        })
        self.assertEqual(tight["max_files"], 5)
        self.assertEqual(tight["file_interval_seconds"], 5)
        self.assertEqual(tight["download_parallel"], 1)
        self.assertEqual(tight["backoff_seconds"], 30)

    def test_only_limited_files_are_kept(self):
        chosen = [{"file_name": str(index)} for index in range(4)]
        self.assertEqual(len(limit_cross_fill_files(chosen, 1)), 1)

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
            settings = cross_fill_settings({"cross_fill_tmp_path": directory})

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


if __name__ == "__main__":
    unittest.main()
