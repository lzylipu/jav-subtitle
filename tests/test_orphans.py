"""失效记录（源文件被删掉、索引还在）的识别与清理。

用户的实际操作序列：
1. 索引 2000 部 → 硬盘上删掉 100 部 → 再点索引，统计卡从 2000 变 1900（这一步是对的）
2. 回任务页点「删除已失效」→ 以前弹「没有已失效的任务记录」，因为那个按钮只数
   jobs.status='removed'，从没入过队 / 任务早就完成的片子根本没有 removed 任务
3. 全选目录点「批量加入队列」→ 右边毫无反应，也没说为什么

钉死的行为：
- 「失效」的唯一口径是 media.status='missing'，任务只是它的附属
- 入队报告必须带 missing 计数，不能静悄悄跳过
- count_pending 不能把失效的算成「在册视频」
- 清理失效记录要连 media 行、残留任务、产物一起清，且绝不碰还在盘上的片
- 源文件没了的任务不给重试（只会再失败一次）
"""
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import env  # noqa: F401  —— 必须先 import，设置临时 DATA_DIR

from fastapi.testclient import TestClient

from app import cleanup, main, pipeline
from app.config import Settings
from app.db import connect, load_settings, media_get, save_settings
from app.scanner import library_tree, scan_media

AUTH = {"Authorization": "Basic YWRtaW46dGVzdA=="}   # admin:test（tests/env.py 设的）


class OrphanBase(unittest.TestCase):
    def setUp(self):
        env.reset()
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "media"
        (self.root / "A").mkdir(parents=True)
        (self.root / "B").mkdir(parents=True)
        self.saved = load_settings()
        save_settings(Settings(media_root=str(self.root), min_file_age=0,
                               target_language="zh-CN", auto_enqueue=False))

    def tearDown(self):
        save_settings(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mk(self, rel: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 64)
        return path

    def _scan(self):
        scan_media(str(self.root))


class MissingDetectionTests(OrphanBase):
    def test_scan_marks_deleted_files_missing(self):
        a1 = self._mk("A/1.mp4")
        self._mk("A/2.mp4")
        self._mk("B/3.mp4")
        self._scan()
        self.assertEqual(pipeline.stats()["indexed_videos"], 3)
        self.assertEqual(pipeline.stats()["missing_videos"], 0)

        a1.unlink()
        self._scan()
        st = pipeline.stats()
        self.assertEqual(st["indexed_videos"], 2, "在册数只数还在盘上的")
        self.assertEqual(st["missing_videos"], 1, "失效数必须单独报出来")
        self.assertEqual(media_get(str(a1))["status"], "missing")

    def test_missing_is_reported_even_without_any_job(self):
        """从没入过队的片子被删掉，也必须算「失效」。

        老实现只数 jobs.status='removed'，这种片子一条任务都没有 → 按钮说「没有已失效」。
        """
        gone = self._mk("A/1.mp4")
        self._mk("A/2.mp4")
        self._scan()
        gone.unlink()
        self._scan()

        with connect() as conn:
            jobs = conn.execute("SELECT COUNT(*) c FROM jobs").fetchone()["c"]
        self.assertEqual(jobs, 0, "这部片从来没入过队")
        self.assertEqual(pipeline.stats()["missing_videos"], 1)

    def test_library_tree_buckets_missing_separately(self):
        gone = self._mk("A/1.mp4")
        self._mk("A/2.mp4")
        self._scan()
        gone.unlink()
        self._scan()
        lib = library_tree(str(self.root))
        a = {c["name"]: c for c in lib["children"]}["A"]
        self.assertEqual(a["missing"], 1)
        self.assertEqual(a["videos"], 2, "videos 是「索引里一共几行」，界面上减掉 missing 显示")
        self.assertEqual(a["videos"] - a["missing"], 1)
        inner = library_tree(str(self.root), str(self.root / "A"))
        self.assertEqual(inner["self"]["direct"], 1,
                         "本层直属也只数还在盘上的，否则会显示 -N 部")
        self.assertEqual(inner["self"]["missing"], 1)


class EnqueueReportTests(OrphanBase):
    def test_enqueue_report_counts_missing_and_skips_them(self):
        gone = self._mk("A/1.mp4")
        self._mk("A/2.mp4")
        self._scan()
        gone.unlink()
        self._scan()

        report = pipeline.enqueue_report(str(self.root), force=True)
        self.assertEqual(report["missing"], 1, "必须报出「有 1 条失效记录被跳过」")
        self.assertEqual(report["queued"], 1, "只入队还在盘上的那一部")
        self.assertEqual(report["no_file"], 0, "失效在 SQL 里就排除了，不该混进 no_file")

    def test_count_pending_excludes_missing(self):
        gone = self._mk("A/1.mp4")
        self._mk("A/2.mp4")
        self._scan()
        gone.unlink()
        self._scan()
        counts = pipeline.count_pending(str(self.root))
        self.assertEqual(counts["videos"], 1, "「在册视频」不该把失效算进去")
        self.assertEqual(counts["not_queued"], 1)


class CleanOrphansTests(OrphanBase):
    def test_clean_orphans_removes_index_jobs_and_artifacts_only(self):
        gone = self._mk("A/1.mp4")
        keep = self._mk("A/2.mp4")
        self._scan()
        pipeline.enqueue_report(str(self.root), force=True)
        # 给失效那部造一份残留产物，证明清理会一起删掉
        audio = pipeline.audio_path_for(gone)
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"w")
        gone.unlink()
        self._scan()

        result = cleanup.delete_orphans(self.root, self.root, "zh-CN")
        self.assertEqual(result["index"], 1, "索引里的失效行要被删掉")
        self.assertEqual(result["jobs"], 1, "它的残留任务一起删")
        self.assertFalse(audio.exists(), "抽出来的音频一起删")
        self.assertIsNone(media_get(str(gone)))
        self.assertIsNotNone(media_get(str(keep)), "还在盘上的片不能被碰")
        self.assertTrue(keep.is_file(), "原视频永远不删")
        self.assertEqual(pipeline.stats()["missing_videos"], 0, "清完失效数归零")

    def test_orphans_cleanup_never_touches_media_folder_subtitles(self):
        """换文件名/换格式后旧索引行失效，但新旧片共用同名 .zh-CN.srt。

        清失效只能动缓存（音频 / 工作字幕）和索引、任务记录；
        媒体目录里的 .srt 一律不碰，否则新片的字幕会一起没。
        """
        gone = self._mk("A/X.mp4")
        self._scan()
        pipeline.enqueue_report(str(self.root), force=True)
        zh = self.root / "A" / "X.zh-CN.srt"
        ja = self.root / "A" / "X.ja.srt"
        zh.write_text("1\n00:00:00,000 --> 00:00:01,000\n中\n", encoding="utf-8")
        ja.write_text("1\n00:00:00,000 --> 00:00:01,000\n日\n", encoding="utf-8")
        audio = pipeline.audio_path_for(gone)
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"w")
        gone.unlink()
        self._mk("A/X.mkv")          # 用户换成了同一部番号、另一种格式
        self._scan()

        victims = cleanup.orphans_cache_artifacts([str(gone)], "zh-CN", None, self.root)
        self.assertEqual(len(victims), 1,
                         "失效记录的清理清单只算缓存里的音频，媒体目录的 .srt 不算")
        self.assertEqual(victims[0].resolve(), audio.resolve())

        result = cleanup.delete_orphans(self.root, self.root, "zh-CN")
        self.assertEqual(result["index"], 1, "只有旧扩展名那条索引失效")
        self.assertFalse(audio.exists(), "缓存音频该清")
        self.assertTrue(zh.is_file(), "媒体目录里的中文字幕绝不能删")
        self.assertTrue(ja.is_file(), "媒体目录里的日文字幕也绝不能删")
        self.assertTrue((self.root / "A" / "X.mkv").is_file(), "换成的新片不能被碰")
        self.assertEqual(result["errors"], [])


class RetryMissingTests(OrphanBase):
    def test_retry_on_deleted_file_is_refused(self):
        gone = self._mk("A/1.mp4")
        self._scan()
        pipeline.enqueue_report(str(self.root), force=True)
        with connect() as conn:
            job_id = conn.execute("SELECT id FROM jobs").fetchone()["id"]
        gone.unlink()
        self._scan()

        client = TestClient(main.app, headers=AUTH)
        r = client.post(f"/api/jobs/{job_id}/retry")
        self.assertEqual(r.status_code, 409, r.text)
        self.assertIn("源文件已不存在", r.text)


class OrphanApiTests(OrphanBase):
    def test_clean_orphans_endpoint(self):
        gone = self._mk("A/1.mp4")
        self._mk("A/2.mp4")
        self._scan()
        gone.unlink()
        self._scan()
        self.assertEqual(pipeline.stats()["missing_videos"], 1)

        client = TestClient(main.app, headers=AUTH)
        r = client.post("/api/clean/orphans")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["index"], 1)
        self.assertEqual(pipeline.stats()["missing_videos"], 0)


class FrontendWiringTests(unittest.TestCase):
    """按钮和口径必须真的按「失效=索引」来，不许退回只数任务。"""

    @classmethod
    def setUpClass(cls):
        cls.page = (Path(__file__).resolve().parents[1] / "app/static/index.html").read_text("utf-8")

    def test_purge_button_uses_orphan_cleanup(self):
        self.assertIn("api('/api/clean/orphans'", self.page)
        self.assertIn("missing_videos", self.page)
        # 不许再靠 jobs 的 removed 计数来判定「有没有失效」
        self.assertNotIn("(await api('/api/stats')).removed || 0", self.page)

    def test_purge_button_shows_count(self):
        self.assertIn("$('purgeRemoved').textContent = `删除已失效 ${miss}`", self.page)
        self.assertIn("$('purgeRemoved').hidden = !miss", self.page)
        # 和 .banner 一样的坑：写了 display 就要给 [hidden] 兜底
        self.assertIn(".metaRow button[hidden]{display:none", self.page)

    def test_library_has_missing_column(self):
        self.assertIn("<th>失效</th>", self.page)
        self.assertIn("${c.videos - c.missing}", self.page)
        self.assertIn('colspan="7"', self.page)

    def test_index_and_enqueue_toasts_mention_missing(self):
        self.assertIn("r.missing ? `，${r.missing} 部源文件已不在", self.page)
        self.assertIn("sum.missing += r.missing || 0", self.page)
        self.assertIn("失效记录 ${sum.missing} 条已跳过", self.page)

    def test_removed_job_has_no_retry_button(self):
        self.assertIn("${j.status === 'failed' ? `<button class=\"mini\" onclick=\"retry(", self.page)
        self.assertNotIn("j.status === 'failed' || j.status === 'removed'", self.page)

    def test_stats_bar_has_orphan_card(self):
        self.assertIn("if (s.missing_videos) stats.push(['失效记录', s.missing_videos, 'alert'])",
                      self.page)


if __name__ == "__main__":
    unittest.main()
