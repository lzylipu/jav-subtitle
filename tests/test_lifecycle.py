"""生命周期：索引跟硬盘对齐、按产物续跑、删任务连产物一起删、密钥加密。

这几条锁住的是「删了任务再加回来不用从头再跑」和「删干净不留孤儿文件」，
以前都是靠人肉判断，出过一次「两千部片重算一遍」的亏。
"""
import shutil
import tempfile
import unittest
from pathlib import Path

import env

from app import cleanup, pipeline, secretbox
from app.config import Settings
from app.db import (StaleJobLease, claim, connect, finish, init_db, load_settings,
                    media_get, media_missing, save_settings, source_fingerprint)
from app.scanner import library_tree, scan_media
from app.subtitles import Cue, render_srt, target_paths


class LifecycleBase(unittest.TestCase):
    def setUp(self):
        env.reset()
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = load_settings()
        save_settings(Settings(media_root=str(self.tmp), min_file_age=0,
                               target_language="zh-CN", overwrite_existing=False))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(save_settings, self.saved)

    def video(self, name="v.mp4"):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake video")
        return path

    def scan(self):
        scan_media(str(self.tmp))
        scan_media(str(self.tmp))


class IndexReconcileTests(LifecycleBase):
    def test_deleted_file_is_marked_missing_not_left_in_library(self):
        a = self.video("a.mp4")
        b = self.video("b.mp4")
        self.scan()
        b.unlink()
        result = scan_media(str(self.tmp))
        self.assertEqual(result["missing"], 1)
        self.assertEqual(media_get(str(b))["status"], "missing")
        self.assertEqual(media_get(str(a))["status"], "present")
        lib = library_tree(str(self.tmp))
        self.assertEqual(lib["self"]["videos"], 2, "索引行还在，但要单独标成失效")
        self.assertEqual(lib["self"]["missing"], 1)

    def test_missing_file_settles_its_unfinished_job(self):
        a = self.video("a.mp4")
        self.scan()
        pipeline.queue_indexed(force=True)
        a.unlink()
        scan_media(str(self.tmp))
        with connect() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE video_path=?", (str(a),)).fetchone()
        self.assertEqual(row["status"], "removed", "源文件没了，任务不该继续占着队列")

    def test_file_comes_back_is_requeued(self):
        a = self.video("a.mp4")
        self.scan()
        pipeline.queue_indexed(force=True)
        original = a.read_bytes()
        a.unlink()
        scan_media(str(self.tmp))
        a.write_bytes(original)
        scan_media(str(self.tmp))
        with connect() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE video_path=?", (str(a),)).fetchone()
        self.assertEqual(row["status"], "pending")

    def test_late_worker_cannot_overwrite_removed_job(self):
        a = self.video("a.mp4")
        self.scan()
        pipeline.queue_indexed(force=True)
        job = claim("scrape")
        self.assertIsNotNone(job)
        media_missing(str(self.tmp), set())
        with self.assertRaises(StaleJobLease):
            finish(job["id"], "done", "done", "late result")
        with connect() as conn:
            status = conn.execute("SELECT status FROM jobs WHERE id=?", (job["id"],)).fetchone()[0]
        self.assertEqual(status, "removed")


class ResumeStageTests(LifecycleBase):
    def test_existing_audio_resumes_from_asr(self):
        a = self.video("a.mp4")
        self.scan()
        pipeline.audio_path_for(a).parent.mkdir(parents=True, exist_ok=True)
        pipeline.audio_path_for(a).write_bytes(b"RIFFfake")
        stage, extra = pipeline.resume_stage(a, load_settings())
        self.assertEqual(stage, "asr")
        self.assertEqual(extra["audio_path"], str(pipeline.audio_path_for(a)))

    def test_existing_japanese_srt_resumes_from_translate(self):
        a = self.video("a.mp4")
        self.scan()
        ja = pipeline.ja_work_path_for(a)
        ja.parent.mkdir(parents=True, exist_ok=True)
        ja.write_text("1\n00:00:00,000 --> 00:00:01,000\nテスト\n", encoding="utf-8")
        stage, extra = pipeline.resume_stage(a, load_settings())
        self.assertEqual(stage, "translate")
        self.assertEqual(extra["ja_srt"], str(ja))

    def test_same_path_media_change_invalidates_generated_cache(self):
        a = self.video("a.mp4")
        self.scan()
        ja = pipeline.ja_work_path_for(a)
        ja.parent.mkdir(parents=True, exist_ok=True)
        ja.write_text("old subtitle", encoding="utf-8")
        with connect() as conn:
            conn.execute("UPDATE media SET cache_fingerprint=? WHERE path=?",
                         (source_fingerprint(a), str(a)))
        self.assertEqual(pipeline.resume_stage(a, load_settings())[0], "translate")
        a.write_bytes(b"replacement video with a different size")
        self.assertEqual(pipeline.resume_stage(a, load_settings()), ("scrape", {}))

    def test_existing_chinese_srt_is_done(self):
        a = self.video("a.mp4")
        self.scan()
        zh, _ = target_paths(a, "zh-CN")
        zh.write_text("1\n00:00:00,000 --> 00:00:01,000\n好了\n", encoding="utf-8")
        stage, _ = pipeline.resume_stage(a, load_settings())
        self.assertEqual(stage, "done")

    def test_local_sidecar_subtitles_are_done(self):
        cases = {
            "plain.mp4": "plain.srt",
            "zh.mp4": "zh.zh.srt",
            "chs.mp4": "chs.chs.ass",
            "cjk.mp4": "cjk.中文字幕.srt",
            "upper.mp4": "UPPER.ZH-CN.SRT",
        }
        videos = []
        for video_name, subtitle_name in cases.items():
            video = self.video(video_name)
            (self.tmp / subtitle_name).write_text(
                "1\n00:00:00,000 --> 00:00:01,000\n好了\n", encoding="utf-8")
            videos.append(video)
        self.scan()
        for video in videos:
            stage, _ = pipeline.resume_stage(video, load_settings())
            self.assertEqual(stage, "done", video.name)
            self.assertEqual(media_get(str(video))["translate_done"], 1, video.name)

    def test_local_japanese_sidecar_still_goes_to_translate(self):
        a = self.video("jp.mp4")
        (self.tmp / "jp.ja.srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nテスト\n", encoding="utf-8")
        self.scan()
        stage, extra = pipeline.resume_stage(a, load_settings())
        self.assertEqual(stage, "translate")
        self.assertEqual(extra["ja_srt"], str(self.tmp / "jp.ja.srt"))

    def test_enqueue_ignores_local_subtitles_and_marks_done(self):
        a = self.video("a.mp4")
        (self.tmp / "a.zh.srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\n好了\n", encoding="utf-8")
        self.scan()
        report = pipeline.enqueue_report(force=True)
        self.assertEqual(report["queued"], 0)
        self.assertEqual(report["done"], 1)
        self.assertEqual(media_get(str(a))["translate_done"], 1)
        self.assertEqual(library_tree(str(self.tmp))["self"]["done"], 1)
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM jobs").fetchone()["c"], 0)

    def test_enqueue_reports_why_it_skipped(self):
        a = self.video("a.mp4")
        b = self.video("b/b.mp4")
        self.scan()
        zh, _ = target_paths(b, "zh-CN")
        zh.write_text("1\n00:00:00,000 --> 00:00:01,000\n好了\n", encoding="utf-8")
        pipeline.audio_path_for(a).parent.mkdir(parents=True, exist_ok=True)
        pipeline.audio_path_for(a).write_bytes(b"RIFFfake")
        report = pipeline.enqueue_report(force=True)
        self.assertEqual(report["queued"], 1)
        self.assertEqual(report["done"], 1)
        self.assertEqual(report["by_stage"], {"asr": 1}, "有音频的片子从转写开始，不重刮")
        again = pipeline.enqueue_report(force=True)
        self.assertEqual(again["queued"], 0)
        self.assertEqual(again["already"], 1)


class DeleteTests(LifecycleBase):
    def test_delete_job_removes_cache_but_never_media_subtitles_or_video(self):
        a = self.video("a.mp4")
        self.scan()
        pipeline.queue_indexed(force=True)
        with connect() as conn:
            job_id = conn.execute("SELECT id FROM jobs WHERE video_path=?", (str(a),)).fetchone()[0]
        audio = pipeline.audio_path_for(a)
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"RIFFfake")
        ja = pipeline.ja_work_path_for(a)
        ja.parent.mkdir(parents=True, exist_ok=True)
        ja.write_text("1\n00:00:00,000 --> 00:00:01,000\nテスト\n", encoding="utf-8")
        # 媒体库里的成品字幕/日文旁挂字幕属于只写不删，即使任务记录里指向它们也不能动
        zh_side = a.with_suffix(".zh-CN.srt")
        ja_side = a.with_suffix(".ja.srt")
        zh_side.write_text("zh", encoding="utf-8")
        ja_side.write_text("ja", encoding="utf-8")
        with connect() as conn:
            conn.execute("UPDATE jobs SET zh_srt=?, ja_srt=? WHERE id=?",
                         (str(zh_side), str(ja_side), job_id))
        result = cleanup.delete_jobs([job_id], "zh-CN", subtitles=True)
        self.assertEqual(result["jobs"], 1)
        self.assertEqual(result["files"], 2)
        self.assertFalse(audio.exists())
        self.assertFalse(ja.exists())
        self.assertTrue(a.exists(), "原视频绝不删")
        self.assertTrue(zh_side.exists(), "媒体库中文字幕绝不删")
        self.assertTrue(ja_side.exists(), "媒体库日文字幕绝不删")
        with connect() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone())

    def test_delete_resets_manifest_so_requeue_starts_over(self):
        a = self.video("a.mp4")
        self.scan()
        pipeline.queue_indexed(force=True)
        audio = pipeline.audio_path_for(a)
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"RIFFfake")
        with connect() as conn:
            job_id = conn.execute("SELECT id FROM jobs WHERE video_path=?", (str(a),)).fetchone()[0]
        cleanup.delete_jobs([job_id], "zh-CN")
        stage, _ = pipeline.resume_stage(a, load_settings())
        self.assertEqual(stage, "scrape", "产物删了，清单也要清，否则会以为做过了")

    def test_delete_orphans_clears_record_and_artifacts(self):
        a = self.video("a.mp4")
        self.scan()
        pipeline.queue_indexed(force=True)
        audio = pipeline.audio_path_for(a)
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"RIFFfake")
        a.unlink()
        scan_media(str(self.tmp))
        result = cleanup.delete_orphans(Path(self.tmp), Path(self.tmp), "zh-CN")
        self.assertEqual(result["index"], 1)
        self.assertEqual(result["jobs"], 1)
        self.assertFalse(audio.exists())
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM media").fetchone()["c"], 0)


class SecretBoxTests(unittest.TestCase):
    def test_roundtrip_and_no_plaintext_on_disk(self):
        env.reset()
        original = "abc-123:fx"
        cipher = secretbox.encrypt(original)
        self.assertTrue(cipher.startswith(secretbox.PREFIX))
        self.assertNotIn("abc-123", cipher)
        self.assertEqual(secretbox.decrypt(cipher), original)

    def test_settings_are_encrypted_in_database(self):
        env.reset()
        save_settings(Settings(deepl_api_key="abc-123:fx", openai_api_key="sk-xyz"))
        with connect() as conn:
            raw = conn.execute("SELECT value FROM settings WHERE key='main'").fetchone()["value"]
        self.assertNotIn("abc-123", raw)
        self.assertNotIn("sk-xyz", raw)
        loaded = load_settings()
        self.assertEqual(loaded.deepl_api_key, "abc-123:fx", "进程内存里要能拿到明文去发请求")

    def test_broken_ciphertext_becomes_empty_not_crash(self):
        env.reset()
        self.assertEqual(secretbox.decrypt(secretbox.PREFIX + "not-base64!!"), "")

    def test_old_plaintext_setting_still_loads(self):
        env.reset()
        with connect() as conn:
            conn.execute(
                "INSERT INTO settings(key,value) VALUES('main',?) ON CONFLICT(key) DO UPDATE "
                "SET value=excluded.value",
                ('{"deepl_api_key": "legacy:fx"}',))
        self.assertEqual(load_settings().deepl_api_key, "legacy:fx")


class BlockedScopeTests(unittest.TestCase):
    def test_translate_budget_does_not_block_other_stages(self):
        env.reset()
        pipeline.budget_block_until["ts"] = __import__("time").time() + 3600
        try:
            self.assertTrue(pipeline.blocked("translate"))
            self.assertEqual(pipeline.blocked("scrape"), "", "预算只管翻译，别把刮削一起按住")
            self.assertEqual(pipeline.blocked("asr"), "")
        finally:
            pipeline.budget_block_until["ts"] = 0.0

    def test_pause_still_blocks_everything(self):
        env.reset()
        pipeline.pause("测试")
        try:
            for stage in ("scrape", "extract", "asr", "translate"):
                self.assertTrue(pipeline.blocked(stage))
        finally:
            pipeline.resume()


class BudgetAtomicTests(unittest.TestCase):
    def test_concurrent_reserve_never_overspends(self):
        import threading
        env.reset()
        ok_count = [0]

        def worker():
            from app.db import counter_reserve
            granted, _ = counter_reserve("chars:test", 60, 100)
            if granted:
                ok_count[0] += 1

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(ok_count[0], 1, "100 字预算只允许一次 60 字的预扣")


class ScrapeNumberMatchTests(unittest.TestCase):
    def test_same_digits_different_release_is_rejected(self):
        from app.scraping import build_query, score_candidate
        query = build_query("PPBD-424-C.mp4")
        self.assertEqual(query.release, "PPBD-424")
        score = score_candidate(query, "SSIS-424 某标题")
        self.assertEqual(score, 0.0, "数字一样但番号不同的字幕不能认领")

    def test_exact_release_still_scores_full(self):
        from app.scraping import build_query, score_candidate
        query = build_query("SSIS-424-C.mp4")
        self.assertEqual(score_candidate(query, "ssis 424 标题"), 1.0)


if __name__ == "__main__":
    unittest.main()
