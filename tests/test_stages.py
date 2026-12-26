import shutil
import tempfile
import unittest
from pathlib import Path

import env

from app import pipeline, scraping
from app.config import Settings
from app.db import connect, counter_add, load_settings, save_settings, today
from app.subtitles import Cue, parse_srt, render_srt, target_paths


class FakeEngine:
    """记录调用次数的假翻译器。"""
    def __init__(self):
        self.calls = []

    def translate(self, cues):
        self.calls.append([c.text for c in cues])
        return ["中:" + c.text for c in cues]


class StageTests(unittest.TestCase):
    def setUp(self):
        env.reset()
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = load_settings()
        self.settings = Settings(media_root=str(self.tmp), min_file_age=0,
                                 openai_model="m", translation_batch_size=2,
                                 daily_char_budget=0, tm_enabled=True, keep_japanese_srt=True)
        save_settings(self.settings)
        self.video = self.tmp / "ep1.mp4"
        self.video.write_bytes(b"fake")
        with connect() as conn:
            conn.execute(
                "INSERT INTO jobs(id,video_path,stage,status,created_at) VALUES(1,?,'scrape','pending','x')",
                (str(self.video),))

    def tearDown(self):
        save_settings(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _job(self):
        with connect() as conn:
            return dict(conn.execute("SELECT * FROM jobs WHERE id=1").fetchone())

    def test_extract_reuses_existing_japanese_srt(self):
        zh, ja = target_paths(self.video, "zh-CN")
        ja.write_text(render_srt([Cue(1, "00:00:00,000", "00:00:01,000", "おはよう")]), encoding="utf-8")
        pipeline.handle_extract(self._job(), load_settings())
        job = self._job()
        self.assertEqual(job["stage"], "translate")
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["ja_srt"], str(ja))

    def test_translate_writes_srt_and_uses_memory(self):
        _, ja = target_paths(self.video, "zh-CN")
        cues = [Cue(1, "00:00:00,000", "00:00:01,000", "おはよう"),
                Cue(2, "00:00:02,000", "00:00:03,000", "こんばんは")]
        ja.write_text(render_srt(cues), encoding="utf-8")
        with connect() as conn:
            conn.execute("UPDATE jobs SET stage='translate',ja_srt=? WHERE id=1", (str(ja),))

        engine = FakeEngine()
        original = pipeline.translator
        pipeline.translator = lambda settings: engine   # noqa: ARG005
        try:
            pipeline.handle_translate(self._job(), load_settings())
            job = self._job()
            self.assertEqual(job["status"], "done")
            self.assertEqual(len(engine.calls), 1, "两条一批，一次调用")

            zh, _ = target_paths(self.video, "zh-CN")
            self.assertTrue(zh.is_file())
            self.assertEqual([c.text for c in parse_srt(zh.read_text())], ["中:おはよう", "中:こんばんは"])

            # 同一批台词再翻一次应全部命中翻译记忆，不再请求 API
            zh.unlink()
            with connect() as conn:
                conn.execute("UPDATE jobs SET status='pending',stage='translate' WHERE id=1")
            pipeline.handle_translate(self._job(), load_settings())
            self.assertEqual(len(engine.calls), 1, "缓存命中不应再调用翻译接口")
        finally:
            pipeline.translator = original

    def test_budget_blocks_translation(self):
        _, ja = target_paths(self.video, "zh-CN")
        ja.write_text(render_srt([Cue(1, "00:00:00,000", "00:00:01,000", "長い台詞です")]), encoding="utf-8")
        with connect() as conn:
            conn.execute("UPDATE jobs SET stage='translate',ja_srt=? WHERE id=1", (str(ja),))
        save_settings(Settings(**{**self.settings.__dict__, "daily_char_budget": 5}))
        counter_add(f"chars:{today()}", 100)
        engine = FakeEngine()
        original = pipeline.translator
        pipeline.translator = lambda settings: engine   # noqa: ARG005
        try:
            with self.assertRaises(pipeline.BudgetExceeded):
                pipeline.handle_translate(self._job(), load_settings())
            self.assertEqual(engine.calls, [], "预算耗尽时一次都不该请求")
            self.assertGreater(pipeline.budget_block_until["ts"], 0)
        finally:
            pipeline.translator = original
            pipeline.budget_block_until["ts"] = 0.0

    def test_missing_audio_falls_back_to_extract(self):
        with connect() as conn:
            conn.execute("UPDATE jobs SET stage='asr',audio_path='/nope/x.wav' WHERE id=1")
        pipeline.handle_asr(self._job(), load_settings())
        self.assertEqual(self._job()["stage"], "extract")


class ScrapeFirstTests(unittest.TestCase):
    """先刮后转：刮削是独立的第一道阶段，刮不到要留到下一轮，轮数用完才转写。"""

    def setUp(self):
        env.reset()
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = load_settings()
        self.settings = Settings(media_root=str(self.tmp), min_file_age=0,
                                 scrape_min_interval=0, scrape_hourly_limit=0,
                                 scrape_rounds=2, scrape_round_gap=0)
        save_settings(self.settings)
        self.video = self.tmp / "ep1.mp4"
        self.video.write_bytes(b"fake")
        with connect() as conn:
            conn.execute(
                "INSERT INTO jobs(id,video_path,stage,status,created_at) VALUES(1,?,'scrape','pending','x')",
                (str(self.video),))
        self._orig = dict(scraping.PROVIDER_CLASSES)
        self._orig_scrape = scraping.scrape
        outer = self

        class FakeCat:
            needs_key = False

            def __init__(self, settings):
                pass

            def available(self):
                return True, ""

            def search(self, query):
                return []

        scraping.PROVIDER_CLASSES.update({"subtitlecat": FakeCat})
        scraping.GATE.reset()

        def fake_scrape(name, settings, duration=0.0, wait=True):
            return outer.result

        scraping.scrape = fake_scrape

    def tearDown(self):
        scraping.PROVIDER_CLASSES.clear()
        scraping.PROVIDER_CLASSES.update(self._orig)
        scraping.scrape = self._orig_scrape
        scraping.GATE.reset()
        save_settings(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _job(self):
        with connect() as conn:
            return dict(conn.execute("SELECT * FROM jobs WHERE id=1").fetchone())

    def _srt_bytes(self, text: str) -> bytes:
        return render_srt([Cue(i, "00:00:00,000", "00:00:01,000", text)
                           for i in range(1, 12)]).encode()

    def test_missing_subtitle_goes_to_next_round_not_to_asr(self):
        self.result = scraping.ScrapeResult()
        pipeline.handle_scrape(self._job(), load_settings())
        job = self._job()
        self.assertEqual(job["stage"], "scrape", "没刮到不能马上转写")
        self.assertEqual(job["status"], "pending")
        self.assertEqual(job["scrape_round"], 1)

    def test_second_round_miss_finally_falls_back_to_extract(self):
        self.result = scraping.ScrapeResult()
        pipeline.handle_scrape(self._job(), load_settings())
        pipeline.handle_scrape(self._job(), load_settings())
        pipeline.handle_scrape(self._job(), load_settings())
        job = self._job()
        self.assertEqual(job["stage"], "extract", "轮数用完才抽音频")
        self.assertEqual(job["scrape_round"], 1, "第二轮空手后 round 停在 1，不再排下一轮")

    def test_blocked_round_is_not_counted_as_absent(self):
        self.result = scraping.ScrapeResult(blocking="搜索失败", attempted=True)
        pipeline.handle_scrape(self._job(), load_settings())
        job = self._job()
        self.assertEqual(job["stage"], "scrape")
        self.assertEqual(job["scrape_blocked"], 1)
        self.assertEqual(job["scrape_round"], 1)

    def test_rate_limit_block_does_not_consume_scrape_round(self):
        """每小时限额挡住时没有请求站点，不能消耗该视频的两次机会。"""
        self.result = scraping.ScrapeResult(blocking="达到每小时上限", attempted=False)
        pipeline.handle_scrape(self._job(), load_settings())
        job = self._job()
        self.assertEqual(job["stage"], "scrape")
        self.assertEqual(job["scrape_round"], 0)
        self.assertEqual(job["scrape_blocked"], 1)

    def test_temporary_failure_is_bounded_and_falls_back_to_extract(self):
        """网络故障也不能无限重试；用完配置的刮削次数后必须进入 ASR。"""
        self.result = scraping.ScrapeResult(blocking="搜索失败", attempted=True)
        pipeline.handle_scrape(self._job(), load_settings())
        self.assertEqual(self._job()["stage"], "scrape")
        pipeline.handle_scrape(self._job(), load_settings())
        job = self._job()
        self.assertEqual(job["stage"], "extract")
        self.assertEqual(job["status"], "pending")

    def test_chinese_hit_finishes_without_touching_audio(self):
        self.result = scraping.ScrapeResult(ok=True, provider="subtitlecat", language="zh",
                                            source_name="ep1-zh",
                                            cues=[Cue(i, "00:00:00,000", "00:00:01,000", "你好")
                                                  for i in range(1, 12)])
        pipeline.handle_scrape(self._job(), load_settings())
        job = self._job()
        self.assertEqual(job["status"], "done")
        zh, _ = target_paths(self.video, "zh-CN")
        self.assertTrue(zh.is_file())
        self.assertEqual(job["audio_path"], "", "刮到字幕就不该抽音频")

    def test_japanese_hit_skips_asr_and_goes_to_translate(self):
        self.result = scraping.ScrapeResult(ok=True, provider="subtitlecat", language="ja",
                                            source_name="ep1-ja",
                                            cues=[Cue(i, "00:00:00,000", "00:00:01,000", "こんにちは")
                                                  for i in range(1, 12)])
        pipeline.handle_scrape(self._job(), load_settings())
        job = self._job()
        self.assertEqual(job["stage"], "translate")
        self.assertEqual(job["status"], "pending")

    def test_existing_local_subtitle_skips_scrape_without_request(self):
        local = self.tmp / "ep1.zh.srt"
        local.write_text("1\n00:00:00,000 --> 00:00:01,000\n好了\n", encoding="utf-8")
        called = []
        scraping.scrape = lambda *a, **k: called.append(1)
        pipeline.handle_scrape(self._job(), load_settings())
        job = self._job()
        self.assertEqual(job["stage"], "done")
        self.assertEqual(job["status"], "skipped")
        self.assertEqual(job["zh_srt"], "", "本地原创字幕不写进任务产物路径，避免清理任务时误删")
        self.assertEqual(called, [], "有本地字幕时一次刮削请求都不发")
        self.assertTrue(local.is_file())


if __name__ == "__main__":
    unittest.main()
