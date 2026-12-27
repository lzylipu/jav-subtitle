"""清理功能：只清理持久化缓存，媒体库字幕只写不删。

重点锁四件事：
1. 媒体库里的视频、`.zh-CN.srt` / `.ja.srt`、其他 .srt 永远删不掉；
2. 数据库里的任务记录、索引、翻译记忆不会被清理接口删除；
3. 只清 DATA_DIR 的 audio/work 缓存，作用范围逃不出媒体根目录；
4. 没带 confirm 不许执行，非缓存项直接拒绝。
"""
import unittest
from pathlib import Path

from tests import env

from app import cleanup
from app.db import connect
from app.pipeline import audio_path_for, ja_work_path_for


def touch(path: Path, content: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


class CleanupTests(unittest.TestCase):
    def setUp(self):
        env.reset()
        self.root = Path(env.os.environ["MEDIA_ROOT"])
        self.movie = self.root / "JULIA" / "PPPD-424"
        self.video = touch(self.movie / "PPPD-424.mp4", b"video" * 100)
        touch(self.movie / "PPPD-424.ja.srt", b"japanese subtitle")
        touch(self.movie / "PPPD-424.zh-CN.srt", b"chinese subtitle")
        touch(self.movie / "PPPD-424.en.srt", b"english")     # 不是我们生成的
        self.other_video = self.root / "其他" / "X.mp4"
        touch(self.other_video, b"video")

        self.audio = touch(audio_path_for(self.video), b"RIFF")
        self.work = touch(ja_work_path_for(self.video), b"ja work")
        self.other_audio = touch(audio_path_for(self.other_video), b"RIFF")
        self.other_work = touch(ja_work_path_for(self.other_video), b"ja work")

        with connect() as conn:
            for p in (self.video, self.other_video):
                conn.execute(
                    "INSERT INTO media(path,size,mtime,discovered_at,updated_at) "
                    "VALUES(?,?,?,?,?)", (str(p), 1, 1.0, "t", "t"))
            job_id = conn.execute(
                "INSERT INTO jobs(video_path,stage,status,created_at) VALUES(?,?,?,?)",
                (str(self.video), "translate", "done", "t")).lastrowid
            conn.execute(
                "INSERT INTO jobs(video_path,stage,status,created_at) VALUES(?,?,?,?)",
                (str(self.other_video), "asr", "failed", "t"))
            conn.execute("INSERT INTO tm(key,source,target,created_at) VALUES(?,?,?,?)",
                         ("k", "あ", "啊", "t"))
            conn.execute("INSERT INTO events(job_id,created_at,level,message) VALUES(?,?,?,?)",
                         (job_id, "t", "info", "hi"))

    def _db_counts(self):
        with connect() as conn:
            return {
                "media": conn.execute("SELECT COUNT(*) FROM media").fetchone()[0],
                "jobs": conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
                "tm": conn.execute("SELECT COUNT(*) FROM tm").fetchone()[0],
                "job_events": conn.execute(
                    "SELECT COUNT(*) FROM events WHERE job_id > 0").fetchone()[0],
            }

    def test_preview_only_lists_cache_and_never_deletes(self):
        r = cleanup.preview(str(self.root))
        self.assertEqual(set(r["items"]), {"work", "audio"})
        self.assertEqual(r["items"]["audio"]["count"], 2)
        self.assertEqual(r["items"]["work"]["count"], 2)
        # 预览不能动硬盘
        self.assertTrue((self.movie / "PPPD-424.zh-CN.srt").exists())
        self.assertTrue(self.video.exists())
        self.assertTrue(self.audio.exists())

    def test_preview_respects_scope(self):
        r = cleanup.preview(str(self.root), str(self.movie))
        self.assertEqual(r["items"]["audio"]["count"], 1)
        self.assertEqual(r["items"]["work"]["count"], 1)

    def test_clean_only_removes_cache_never_media_or_database(self):
        before = self._db_counts()
        cleanup.clean(str(self.root), "", "zh-CN", ["work", "audio"])
        self.assertTrue((self.movie / "PPPD-424.mp4").exists(), "原视频被删了！")
        self.assertTrue((self.movie / "PPPD-424.ja.srt").exists(), "媒体库日文字幕绝不能删")
        self.assertTrue((self.movie / "PPPD-424.zh-CN.srt").exists(), "媒体库中文字幕绝不能删")
        self.assertTrue((self.movie / "PPPD-424.en.srt").exists(), "不认识的 .srt 不该动")
        self.assertFalse(self.audio.exists(), "缓存音频该清")
        self.assertFalse(self.work.exists(), "缓存工作字幕该清")
        self.assertFalse(self.other_audio.exists())
        self.assertFalse(self.other_work.exists())
        self.assertEqual(self._db_counts(), before, "数据库记录不能因清理缓存被删")

    def test_forbidden_database_or_subtitle_items_are_noops(self):
        before = self._db_counts()
        r = cleanup.clean(str(self.root), "", "zh-CN",
                          ["jobs", "index", "subtitles", "tm", "orphans"])
        self.assertEqual(r["items"], {})
        self.assertEqual(self._db_counts(), before)
        self.assertTrue((self.movie / "PPPD-424.ja.srt").exists())
        self.assertTrue((self.movie / "PPPD-424.zh-CN.srt").exists())
        self.assertTrue(self.audio.exists(), "未勾缓存项时缓存也不动")

    def test_scoped_cache_cleanup_preserves_other_cache_and_media(self):
        cleanup.clean(str(self.root), str(self.movie), "zh-CN", ["audio"])
        self.assertFalse(self.audio.exists())
        self.assertTrue(self.other_audio.exists(), "其他目录的缓存不能跟着删")
        self.assertTrue(self.work.exists(), "只勾 audio 时工作字幕别动")
        self.assertTrue((self.movie / "PPPD-424.zh-CN.srt").exists())

    def test_running_job_blocks_cache_cleanup_without_deleting(self):
        with connect() as conn:
            conn.execute("UPDATE jobs SET status='running' WHERE video_path=?",
                         (str(self.video),))
        with self.assertRaises(ValueError):
            cleanup.clean(str(self.root), "", "zh-CN", ["audio"])
        self.assertTrue(self.audio.exists(), "有运行中任务时不能删缓存")
        with connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        self.assertEqual(count, 2)

    def test_scope_escape_is_rejected(self):
        with self.assertRaises(ValueError):
            cleanup.preview(str(self.root), "/etc")
        with self.assertRaises(ValueError):
            cleanup.clean(str(self.root), "/tmp", "zh-CN", ["audio"])

    def test_unknown_items_are_ignored(self):
        r = cleanup.clean(str(self.root), "", "zh-CN", ["nonsense"])
        self.assertEqual(r["items"], {})

    def test_disk_usage_reports_paths(self):
        usage = cleanup.disk_usage()
        self.assertIn("data", usage)
        self.assertIn("work", usage)
        self.assertTrue(Path(usage["data"]["path"]).exists())


class CleanApiTests(unittest.TestCase):
    """接口层：没有 confirm 不许真删，只接受缓存项。"""

    def setUp(self):
        env.reset()
        import app.main  # noqa: F401  确保模块可导入（副作用：建库、读口令）

    def test_api_requires_confirm_and_rejects_non_cache_items(self):
        from fastapi.testclient import TestClient
        from app.main import app
        client = TestClient(app, headers={"Authorization": "Basic YWRtaW46dGVzdA=="})
        with client:
            r = client.post("/api/clean", json={"items": ["audio"], "confirm": False})
            self.assertEqual(r.status_code, 400)
            r = client.post("/api/clean", json={"items": [], "confirm": True})
            self.assertEqual(r.status_code, 400)
            for bad in ("subtitles", "jobs", "index", "tm", "orphans", "bogus"):
                r = client.post("/api/clean", json={"items": [bad], "confirm": True})
                self.assertEqual(r.status_code, 400, bad)
                self.assertIn("只能清理缓存项", r.json()["detail"])

    def test_preview_endpoint_only_cache(self):
        from fastapi.testclient import TestClient
        from app.main import app
        client = TestClient(app, headers={"Authorization": "Basic YWRtaW46dGVzdA=="})
        with client:
            r = client.get("/api/clean/preview?items=work,audio")
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertEqual(set(body["items"]), {"work", "audio"})
            self.assertIn("scope", body)


if __name__ == "__main__":
    unittest.main()