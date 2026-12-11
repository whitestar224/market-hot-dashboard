"""服务启动时「带调试口拉起 AiCoin」的边界（2026-12-11 用户拍板新增）。

背景：2026-11-05 用户投诉过「后台反复起 AiCoin，窗口隔一会儿自己弹出来」，当时
定的是**永不启动 GUI**。2026-12-11 AICoin 登录态失效、卡片一直吃缓存，用户改口：
「启动的时候就用调试口打开」。

所以这条策略只在**进程启动**跑一次，并且必须守住四条：

* 客户端已经在跑 → 不动它（绝不杀窗口重启）；
* 9222 已经就绪 → 什么都不做；
* 十分钟内刚试过 → 不再试（进程被守护反复拉起时不会变成弹窗风暴）；
* ``AICOIN_CDP_AUTOSTART=0`` 或 ``--no-aicoin-autostart`` → 完全不碰。

刷新路径（``ensure_aicoin_cdp_ready``）仍然一个 GUI 都不许起 —— 那条由
``test_aicoin_stale_fallback`` 里的 ``AicoinNeverLaunchesTheDesktopAppTests`` 守着。
"""

import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

import server


class AicoinAutostartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "aicoin_autostart.json"
        self.exe = Path(self.tmp.name) / "AiCoin.exe"
        self.exe.write_bytes(b"MZ")
        self.launched: list[list[str]] = []

        server.AICOIN_AUTOSTART["attempted"] = False
        server.AICOIN_AUTOSTART["lastSkipped"] = ""
        self._patches = [
            unittest.mock.patch.object(server, "AICOIN_AUTOSTART_STATE_PATH", self.state_path),
            unittest.mock.patch.object(server, "AICOIN_AUTOSTART_WAIT_SECONDS", 0.05),
            unittest.mock.patch.object(server, "AICOIN_AUTOSTART_SETTLE_SECONDS", 0),
            unittest.mock.patch.object(server, "env_value", self._env({})),
            unittest.mock.patch.object(server, "aicoin_cdp_ready", lambda host, port: False),
            unittest.mock.patch.object(server, "aicoin_client_running", lambda: False),
            unittest.mock.patch.object(server, "aicoin_executable_path", lambda: self.exe),
            unittest.mock.patch.object(server.subprocess, "Popen", self._popen),
        ]
        for patch in self._patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self._patches):
            patch.stop()
        server.AICOIN_AUTOSTART["attempted"] = False
        server.AICOIN_AUTOSTART["lastSkipped"] = ""
        self.tmp.cleanup()

    def _env(self, values):
        def env_value(name, default=""):
            return values.get(name, default)
        return env_value

    def _popen(self, args, **kwargs):
        self.launched.append(list(args))
        return object()

    def test_launches_once_with_the_debug_port(self):
        result = server.maybe_autostart_aicoin_client()

        self.assertTrue(result["started"])
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(self.launched[0][0], str(self.exe))
        self.assertIn("--remote-debugging-port=9222", self.launched[0])
        # 同一进程里第二次调用绝不能再起一个窗口。
        again = server.maybe_autostart_aicoin_client()
        self.assertFalse(again["started"])
        self.assertEqual(again["skipped"], "already-attempted")
        self.assertEqual(len(self.launched), 1)

    def test_switch_off_never_spawns(self):
        with unittest.mock.patch.object(server, "env_value", self._env({"AICOIN_CDP_AUTOSTART": "0"})):
            result = server.maybe_autostart_aicoin_client()

        self.assertFalse(result["started"])
        self.assertEqual(result["skipped"], "disabled-by-env")
        self.assertEqual(self.launched, [])

    def test_running_client_is_left_alone(self):
        """开着但没调试口时不杀窗口 —— 2026-11-05 就是死在「强杀 + 重开」上。"""

        with unittest.mock.patch.object(server, "aicoin_client_running", lambda: True):
            result = server.maybe_autostart_aicoin_client()

        self.assertFalse(result["started"])
        self.assertEqual(result["skipped"], "client-running-without-cdp")
        self.assertEqual(self.launched, [])

    def test_ready_debug_port_short_circuits(self):
        with unittest.mock.patch.object(server, "aicoin_cdp_ready", lambda host, port: True):
            result = server.maybe_autostart_aicoin_client()

        self.assertFalse(result["started"])
        self.assertEqual(result["skipped"], "cdp-already-ready")
        self.assertEqual(self.launched, [])

    def test_recent_attempt_is_remembered_across_restarts(self):
        self.state_path.write_text(
            '{"lastAttemptAt": %d}' % int((time.time() - 60) * 1000), encoding="utf-8"
        )

        result = server.maybe_autostart_aicoin_client()

        self.assertFalse(result["started"])
        self.assertEqual(result["skipped"], "cooldown")
        self.assertEqual(self.launched, [])

    def test_missing_executable_is_reported_not_crashed(self):
        with unittest.mock.patch.object(server, "aicoin_executable_path", lambda: None):
            result = server.maybe_autostart_aicoin_client()

        self.assertFalse(result["started"])
        self.assertEqual(result["skipped"], "exe-not-found")
        self.assertEqual(self.launched, [])

    def test_launch_failure_does_not_raise(self):
        def boom(*args, **kwargs):
            raise OSError("拒绝访问")

        with unittest.mock.patch.object(server.subprocess, "Popen", boom):
            result = server.maybe_autostart_aicoin_client()

        self.assertFalse(result["started"])
        self.assertIn("launch-failed", result["skipped"])

    def test_cdp_ready_flag_is_reported(self):
        calls = {"n": 0}

        def ready(host, port):
            calls["n"] += 1
            return calls["n"] > 1  # 第一次探活失败（决定性），拉起后就绪

        with unittest.mock.patch.object(server, "aicoin_cdp_ready", ready):
            result = server.maybe_autostart_aicoin_client()

        self.assertTrue(result["started"])
        self.assertTrue(result["cdpReady"])
        self.assertTrue(result["stillReady"])

    def test_client_that_quits_right_after_is_not_reported_as_ok(self):
        """实测：登录态失效时客户端起来 6 秒就 app quit，只探一次会写假成功。"""

        answers = iter([False, True, False])  # 等待前 / 拉起后 / 复检

        def ready(host, port):
            return next(answers, False)

        with unittest.mock.patch.object(server, "aicoin_cdp_ready", ready), \
                unittest.mock.patch.object(server, "aicoin_client_running", lambda: False):
            result = server.maybe_autostart_aicoin_client()

        self.assertTrue(result["started"])
        self.assertTrue(result["cdpReady"])
        self.assertFalse(result["stillReady"])


class AicoinRefreshPathStillNeverSpawnsTests(unittest.TestCase):
    """刷新路径（每轮都走的那个）不许因为启动策略改了就开始起 GUI。"""

    def test_ensure_cdp_ready_is_a_noop(self):
        calls = []

        def record(*args, **kwargs):
            calls.append(args)
            raise AssertionError("刷新路径不允许拉起 AiCoin")

        with unittest.mock.patch.object(server.subprocess, "Popen", record), \
                unittest.mock.patch.object(server.subprocess, "run", record):
            server.ensure_aicoin_cdp_ready("127.0.0.1", "9222")

        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
