"""保存设置不能卡住。

线上出现过：点「保存」按钮一直显示「保存中…」，永远不返回。
根因是保存路径里 asr.clear_cache() 在等推理锁 —— 而转写一个文件期间那把锁是
整段持有的，于是 HTTP 请求跟着挂到整个文件转写完。

这里锁住三件事：
1. 推理锁被别的线程握着时，clear_cache() 必须立刻返回（只打标记，留给 worker 清）；
2. 推理锁被别的线程握着时，PUT /api/settings 仍要在 1 秒内返回；
3. 前端每个 fetch 都带超时，不会出现「按钮永远转圈」。

注意：_ASR_INFERENCE_LOCK 是 RLock，同一线程可以重复获取，所以「占用」必须放到
另一个线程里做，否则测出来的是假的。
"""
import threading
import time
import unittest
from pathlib import Path

from tests import env  # noqa: F401  (设置 DATA_DIR 等环境变量)

from fastapi.testclient import TestClient

from app import asr, main
from app.db import init_db

HTML = Path(__file__).resolve().parent.parent / "app" / "static" / "index.html"


class LockHolder:
    """在独立线程里占住推理锁，模拟「正在转写一个文件」。"""

    def __init__(self):
        self._release = threading.Event()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        with asr._ASR_INFERENCE_LOCK:
            self._ready.set()
            self._release.wait(30)

    def __enter__(self):
        self._thread.start()
        self._ready.wait(5)
        return self

    def __exit__(self, *exc):
        self._release.set()
        self._thread.join(5)
        return False


class ClearCacheDoesNotBlockTest(unittest.TestCase):
    def tearDown(self):
        asr._CACHE_PENDING_CLEAR = False

    def test_clear_cache_returns_immediately_while_transcribing(self):
        with LockHolder():
            t0 = time.time()
            asr.clear_cache()
            spent = time.time() - t0
        self.assertLess(spent, 0.5, f"clear_cache 卡了 {spent:.1f}s")
        # 抢不到锁就留标记，下一次 get_model 在 worker 线程里清
        self.assertTrue(asr._CACHE_PENDING_CLEAR)


class SaveEndpointDoesNotBlockTest(unittest.TestCase):
    def setUp(self):
        init_db()
        main.reset_web_credentials()
        self.client = TestClient(main.app)
        _, password = main.web_credentials()
        self.client.post("/api/login", json={"username": "admin", "password": password})

    def tearDown(self):
        asr._CACHE_PENDING_CLEAR = False
        main.reset_web_credentials()

    def test_put_settings_returns_fast_while_transcribing(self):
        payload = self.client.get("/api/settings").json()
        box = {}

        def go():
            t0 = time.time()
            box["r"] = self.client.put("/api/settings", json=payload)
            box["secs"] = time.time() - t0

        with LockHolder():
            th = threading.Thread(target=go, daemon=True)
            th.start()
            th.join(timeout=10)
            self.assertFalse(th.is_alive(), "PUT /api/settings 卡在推理锁上没返回")
        self.assertEqual(box["r"].status_code, 200)
        self.assertLess(box["secs"], 1.0, f"保存用了 {box['secs']:.1f}s")

    def test_saving_unrelated_field_does_not_touch_model_cache(self):
        """前端每次都会回传 whisper_model，值没变就不该触发清缓存。"""
        payload = self.client.get("/api/settings").json()
        payload["asr_split_gap"] = 0.8
        self.client.put("/api/settings", json=payload)
        self.assertFalse(asr._CACHE_PENDING_CLEAR)

    def test_changing_model_marks_cache_for_clear(self):
        payload = self.client.get("/api/settings").json()
        payload["whisper_model"] = "medium"
        with LockHolder():                    # 有推理在跑 → 只能留标记
            r = self.client.put("/api/settings", json=payload)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(asr._CACHE_PENDING_CLEAR)


class FrontendTimeoutTest(unittest.TestCase):
    def test_api_helper_always_has_a_timeout(self):
        html = HTML.read_text(encoding="utf-8")
        self.assertIn("AbortSignal.timeout(ms)", html)
        self.assertIn("timeout === undefined ? 20000", html)
        # 慢接口要显式关掉/放宽超时，不能靠默认值
        self.assertIn("api('/api/scan', 'POST', undefined, {timeout: 0})", html)
        self.assertIn("{timeout: 30000}", html)          # 保存设置


if __name__ == "__main__":
    unittest.main()
