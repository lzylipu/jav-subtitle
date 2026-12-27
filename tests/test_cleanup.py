"""清理功能：配置/数据库/缓存可清，媒体库里的所有文件永远只读/只写不删。

重点锁四件事：
1. 媒体库里的视频、程序写入的 `.zh-CN.srt` / `.ja.srt`、原本自带的字幕
   （包括识别不了的 `.srt` / `.ass` 等）都不能被任何清理操作删除；
2. 配置目录/数据库里的任务记录、媒体索引、失效记录、翻译记忆、音频和临时
   工作字幕可以被清理；
3. 作用范围逃不出媒体根目录；
4. 没带 confirm 不许执行，字幕项（subtitles）直接被接口拒绝。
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
        touch(self.movie / "PPPD-424.en.srt", b"english")     # 原本自带/不认识的 .srt
        touch(self.movie / "PPPD-424.ssa", b"unknown subtitle format")
        self.other_video = self.root / "其他" / "X.mp4"
        touch(self.other_video, b"video")
        touch(self.root / "其他" / "X.bak.srt", b"original local subtitle")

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

    def _media_files_still_here(self):
        for path in (
            self.video, self.movie / "PPPD-424.ja.srt",
            self.movie / "PPPD-424.zh-CN.srt", self.movie / "PPPD-424.en.srt",
            self.movie / "PPPD-424.ssa", self.other_video,
            self.root / "其他" / "X.bak.srt",
        ):
            self.assertTrue(path.exists(), f"媒体库文件被删了：{path}")

    def _db_counts(self):
        with connect() as conn:
            return {
                "media": conn.execute("SELECT COUNT(*) FROM media").fetchone()[0],
                "jobs": conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
                "tm": conn.execute("SELECT COUNT(*) FROM tm").fetchone()[0],
                "job_events": conn.execute(
                    "SELECT COUNT(*) FROM events WHERE job_id > 0").fetchone()[0],
            }

    def test_preview_counts_no_subtitles_and_never_deletes(self):
        r = cleanup.preview(str(self.root))
        self.assertEqual(set(r["items"]),
                         {"jobs", "index", "orphans", "work", "audio", "tm"})
        self.assertNotIn("subtitles", r["items"])
        self.assertEqual(r["items"]["jobs"]["count"], 2)
        self.assertEqual(r["items"]["index"]["count"], 2)
        self.assertEqual(r["items"]["audio"]["count"], 2)
        self.assertEqual(r["items"]["work"]["count"], 2)
        self.assertEqual(r["items"]["tm"]["count"], 1)
        self._media_files_still_here()
        self.assertTrue(self.audio.exists())

    def test_preview_respects_scope(self):
        r = cleanup.preview(str(self.root), str(self.movie))
        self.assertEqual(r["items"]["jobs"]["count"], 1)
        self.assertEqual(r["items"]["index"]["count"], 1)
        self.assertEqual(r["items"]["audio"]["count"], 1)
        self.assertEqual(r["items"]["work"]["count"], 1)

    def test_clean_removes_db_and_cache_but_never_any_media_file(self):
        r = cleanup.clean(str(self.root), "", "zh-CN",
                          ["jobs", "index", "orphans", "work", "audio", "tm"])
        self.assertEqual(r["items"]["jobs"], 2)
        self.assertEqual(r["items"]["index"], 2)
        self.assertEqual(r["items"]["audio"], 2)
        self.assertEqual(r["items"]["work"], 2)
        self.assertEqual(r["items"]["tm"], 1)
        self._media_files_still_here()
        self.assertFalse(self.audio.exists(), "配置目录缓存音频该清")
        self.assertFalse(self.work.exists(), "配置目录工作字幕该清")
        self.assertFalse(self.other_audio.exists())
        self.assertFalse(self.other_work.exists())
        self.assertEqual(self._db_counts(),
                         {"media": 0, "jobs": 0, "tm": 0, "job_events": 0})

    def test_subtitles_item_is_forbidden_and_never_deletes_media(self):
        r = cleanup.clean(str(self.root), "", "zh-CN",
                          ["subtitles", "not-a-real-item"])
        self.assertEqual(r["items"], {})
        self._media_files_still_here()
        self.assertTrue(self.audio.exists())
        # 即使同时选了其他可清理项，字幕也还是永远不会被删
        cleanup.clean(str(self.root), "", "zh-CN", ["jobs", "subtitles"])
        self._media_files_still_here()

    def test_clean_jobs_also_removes_events(self):
        cleanup.clean(str(self.root), "", "zh-CN", ["jobs"])
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
            left = conn.execute("SELECT COUNT(*) FROM events WHERE job_id > 0").fetchone()[0]
            self.assertEqual(left, 0)
        self._media_files_still_here()

    def test_clean_scope_limits_jobs(self):
        cleanup.clean(str(self.root), str(self.movie), "zh-CN", ["jobs"])
        with connect() as conn:
            rows = conn.execute("SELECT video_path FROM jobs").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn("其他", rows[0][0])
        self._media_files_still_here()

    def test_scoped_cache_cleanup_preserves_other_cache_and_media(self):
        cleanup.clean(str(self.root), str(self.movie), "zh-CN", ["audio"])
        self.assertFalse(self.audio.exists())
        self.assertTrue(self.other_audio.exists(), "其他目录的缓存不能跟着删")
        self.assertTrue(self.work.exists(), "只勾 audio 时工作字幕别动")
        self._media_files_still_here()

    def test_running_job_blocks_destructive_cleanup_without_deleting(self):
        with connect() as conn:
            conn.execute("UPDATE jobs SET status='running' WHERE video_path=?",
                         (str(self.video),))
        for item in ("jobs", "audio", "work", "orphans"):
            with self.assertRaises(ValueError):
                cleanup.clean(str(self.root), "", "zh-CN", [item])
        self.assertTrue(self.audio.exists())
        self._media_files_still_here()
        with connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        self.assertEqual(count, 2)

    def test_clean_index_and_tm(self):
        r = cleanup.clean(str(self.root), "", "zh-CN", ["index", "tm"])
        self.assertEqual(r["items"]["index"], 2)
        self.assertEqual(r["items"]["tm"], 1)
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM media").fetchone()[0], 0)
        self._media_files_still_here()

    def test_scope_escape_is_rejected(self):
        with self.assertRaises(ValueError):
            cleanup.preview(str(self.root), "/etc")
        with self.assertRaises(ValueError):
            cleanup.clean(str(self.root), "/tmp", "zh-CN", ["jobs"])

    def test_unknown_items_are_ignored(self):
        r = cleanup.clean(str(self.root), "", "zh-CN", ["nonsense"])
        self.assertEqual(r["items"], {})

    def test_disk_usage_reports_paths(self):
        usage = cleanup.disk_usage()
        self.assertIn("data", usage)
        self.assertIn("work", usage)
        self.assertTrue(Path(usage["data"]["path"]).exists())


class CleanApiTests(unittest.TestCase):
    """接口层：没有 confirm 不许真删，字幕项直接被拒绝。"""

    def setUp(self):
        env.reset()
        import app.main  # noqa: F401  确保模块可导入（副作用：建库、读口令）

    def test_api_requires_confirm_and_rejects_subtitles(self):
        from fastapi.testclient import TestClient
        from app.main import app
        client = TestClient(app, headers={"Authorization": "Basic YWRtaW46dGVzdA=="})
        with client:
            r = client.post("/api/clean", json={"items": ["jobs"], "confirm": False})
            self.assertEqual(r.status_code, 400)
            r = client.post("/api/clean", json={"items": [], "confirm": True})
            self.assertEqual(r.status_code, 400)
            for bad in ("subtitles", "bogus"):
                r = client.post("/api/clean", json={"items": [bad], "confirm": True})
                self.assertEqual(r.status_code, 400, bad)
                self.assertIn("媒体库字幕不可清理", r.json()["detail"])

    def test_preview_endpoint_lists_db_cache_not_subtitles(self):
        from fastapi.testclient import TestClient
        from app.main import app
        client = TestClient(app, headers={"Authorization": "Basic YWRtaW46dGVzdA=="})
        with client:
            r = client.get("/api/clean/preview?items=jobs,index,tm,work,audio,orphans")
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertEqual(set(body["items"]),
                             {"jobs", "index", "tm", "work", "audio", "orphans"})
            self.assertNotIn("subtitles", body["items"])
            self.assertIn("scope", body)


if __name__ == "__main__":
    unittest.main()