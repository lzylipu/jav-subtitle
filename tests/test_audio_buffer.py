"""抽音频水闸：转写队列堆满时先别抽，别把整库 wav 铺满盘。

用户现场：40 条片子在转写队列里等着，/data/audio 里先抽好了 40 条 wav = 12GB。
修法：流水的上限 = asr_workers + 1（1 路转写时有 1 条在转 + 1 条备着），
到了上限抽音频阶段就暂停，等转写把前面消化掉再抽下一部。
"""
import shutil
import tempfile
import time
import unittest
from pathlib import Path

import env  # noqa: F401  —— 必须先 import，设置临时 DATA_DIR

from app import pipeline
from app.config import Settings
from app.db import connect, load_settings, save_settings


class ExtractGateBase(unittest.TestCase):
    def setUp(self):
        env.reset()
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "media"
        self.root.mkdir(parents=True)
        self.saved = load_settings()
        save_settings(Settings(media_root=str(self.root), min_file_age=0,
                               asr_workers=1, extract_workers=1, keep_audio=False))

    def tearDown(self):
        save_settings(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mk(self, name: str) -> Path:
        path = self.root / name
        path.write_bytes(b"x" * 64)
        return path

    def _job(self, job_id: int, video: Path, stage: str = "extract",
             status: str = "pending", audio: str = "") -> dict:
        with connect() as conn:
            conn.execute(
                "INSERT INTO jobs(id,video_path,stage,status,audio_path,created_at) "
                "VALUES(?,?,?,?,?,'x')",
                (job_id, str(video), stage, status, audio))
        with connect() as conn:
            return dict(conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


class ExtractGateTests(ExtractGateBase):
    def test_buffer_is_asr_workers_plus_one(self):
        self.assertEqual(pipeline.extract_audio_buffer(load_settings()), 2)
        self.assertEqual(pipeline.extract_audio_buffer(Settings(asr_workers=1)), 2)
        self.assertEqual(pipeline.extract_audio_buffer(Settings(asr_workers=2)), 3)

    def test_extract_pauses_when_asr_backlog_reaches_limit(self):
        self.assertEqual(pipeline.blocked("extract"), "", "队列空的时候抽音频不受影响")
        self._job(1, self._mk("1.mp4"), "asr", "pending", "/data/audio/1.wav")
        self.assertEqual(pipeline.audio_backlog(), 1)
        self.assertEqual(pipeline.blocked("extract"), "", "1 条排队 + 1 条备用，还没满")
        self._job(2, self._mk("2.mp4"), "asr", "running", "/data/audio/2.wav")
        self.assertEqual(pipeline.audio_backlog(), 2)
        self.assertIn("先不抽", pipeline.blocked("extract"))
        # 别的阶段不能被这条水闸连累
        self.assertEqual(pipeline.blocked("asr"), "")
        self.assertEqual(pipeline.blocked("scrape"), "")
        self.assertEqual(pipeline.blocked(), "", "stage=None 时的总览只问暂停/预算")

    def test_gate_reopens_after_asr_drains(self):
        self._job(1, self._mk("1.mp4"), "asr", "pending", "/data/audio/1.wav")
        self._job(2, self._mk("2.mp4"), "asr", "pending", "/data/audio/2.wav")
        self.assertIn("先不抽", pipeline.blocked("extract"))
        with connect() as conn:
            conn.execute("UPDATE jobs SET stage='translate' WHERE id=1")
        self.assertEqual(pipeline.audio_backlog(), 1)
        self.assertEqual(pipeline.blocked("extract"), "", "转写消化掉一条就该继续抽")

    def test_handler_requeues_instead_of_extracting_when_full(self):
        """多路抽音频 worker 同时进来时，handler 里还要再拦一道。"""
        self._job(10, self._mk("old1.mp4"), "asr", "pending", "/data/audio/a.wav")
        self._job(11, self._mk("old2.mp4"), "asr", "running", "/data/audio/b.wav")
        video = self._mk("new.mp4")
        job = self._job(12, video, "extract", "pending")
        before = time.time()
        pipeline.handle_extract(job, load_settings())
        with connect() as conn:
            row = dict(conn.execute("SELECT * FROM jobs WHERE id=12").fetchone())
        self.assertEqual(row["stage"], "extract")
        self.assertEqual(row["status"], "pending")
        self.assertGreater(row["next_attempt_at"], before)
        self.assertEqual(row["audio_path"], "")
        self.assertFalse(pipeline.audio_path_for(video).exists(), "满了就不该真去抽音频")

    def test_permanent_failure_drops_cached_audio_only(self):
        video = self._mk("x.mp4")
        cached = pipeline.audio_path_for(video)
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(b"w")
        outside = self.root / "keep.wav"
        outside.write_bytes(b"media")
        job = {"video_path": str(video), "audio_path": str(cached)}
        pipeline._drop_audio_cache(job)
        self.assertFalse(cached.exists(), "缓存里的 wav 该删")
        pipeline._drop_audio_cache({"video_path": str(video), "audio_path": str(outside)})
        self.assertTrue(outside.is_file(), "媒体目录里的文件永远不碰")


if __name__ == "__main__":
    unittest.main()
