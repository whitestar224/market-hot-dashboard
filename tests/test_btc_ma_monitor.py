"""BTC 上穿日线 90 均线（流动性回归）监控的判据与状态机。

用户 2026-12-06：「给我在事件流里增加一个 BTC 上穿日线 90 均线的红色预警信号，
表示流动性回归」。

这里钉死的是**判据本身**，因为这类宏观信号最怕两件事：
① 假信号（BTC 本来就在均线上方，一装就弹一条「刚刚上穿」）；
② 反复响（贴着均线上下蹭 0.02%，一天弹八遍）。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from app.monitors import btc_ma_monitor as btc  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DAY_MS = 86_400_000


def make_candles(closes: list[float], *, start_ms: int = 1_700_000_000_000) -> list[tuple[int, float]]:
    """``[(日线开时间, 收盘价)]``，最后一根视作「当天未收盘」。"""
    return [(start_ms + index * DAY_MS, float(close)) for index, close in enumerate(closes)]


def flat_series(price: float, *, days: int = 90, last: float | None = None) -> list[tuple[int, float]]:
    """``days`` 根收盘价都一样 + 最后一根「当天」现价。"""
    closes = [float(price)] * days
    closes.append(float(price if last is None else last))
    return make_candles(closes)


class MovingAverageTests(unittest.TestCase):
    def test_mean_of_window(self):
        self.assertAlmostEqual(btc.moving_average([100.0] * 90, 90), 100.0)
        self.assertAlmostEqual(btc.moving_average([0.0] * 89 + [90.0], 90), 1.0)

    def test_only_last_n_bars_count(self):
        # 前 10 根是噪音，只取最后 90 根
        values = [9999.0] * 10 + [100.0] * 90
        self.assertAlmostEqual(btc.moving_average(values, 90), 100.0)

    def test_short_window_raises(self):
        with self.assertRaises(ValueError):
            btc.moving_average([100.0] * 89, 90)


class StateFromRatioTests(unittest.TestCase):
    def test_clear_above_and_below(self):
        self.assertTrue(btc.state_from_ratio(1.05, None))
        self.assertFalse(btc.state_from_ratio(0.95, None))

    def test_dead_band_keeps_previous(self):
        # 贴着均线蹭（±0.1% 以内）不翻状态 —— 否则一天能响八遍
        self.assertTrue(btc.state_from_ratio(1.0005, True))
        self.assertFalse(btc.state_from_ratio(0.9995, False))
        self.assertTrue(btc.state_from_ratio(0.9995, True))
        self.assertFalse(btc.state_from_ratio(1.0005, False))

    def test_unknown_and_inside_band_stays_unknown(self):
        # 从没建过基线、又刚好落在死区里 → 还是「判不出来」，不许瞎记成「在下方」
        self.assertIsNone(btc.state_from_ratio(1.0, None))


class AnalyzeCandlesTests(unittest.TestCase):
    def test_ma_uses_closed_bars_only(self):
        snapshot = btc.analyze_candles(flat_series(100.0, days=90, last=150.0))
        self.assertTrue(snapshot["ok"])
        # 当天那根 150 不进均线，否则均线会被今天的价格拽上去
        self.assertAlmostEqual(snapshot["ma"], 100.0)
        self.assertAlmostEqual(snapshot["price"], 150.0)
        self.assertTrue(snapshot["above"])
        self.assertEqual(snapshot["days"], 90)

    def test_insufficient_bars_is_not_a_verdict(self):
        snapshot = btc.analyze_candles(flat_series(100.0, days=50, last=150.0))
        self.assertFalse(snapshot["ok"])
        self.assertIn("91", snapshot["error"])
        self.assertNotIn("above", snapshot)

    def test_below_ma(self):
        snapshot = btc.analyze_candles(flat_series(100.0, days=90, last=80.0))
        self.assertTrue(snapshot["ok"])
        self.assertFalse(snapshot["above"])
        self.assertAlmostEqual(snapshot["ratio"], 0.8)


class MonitorStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="btc-ma-test-")
        self.addCleanup(lambda: _rmtree(self.tmp))
        self.store = btc.BtcMaStore(Path(self.tmp) / "btc_ma.sqlite")
        self.events: list[dict] = []
        self.feed: list[float] = []
        self.fail_fetch: str = ""

        def provider():
            if self.fail_fetch:
                raise RuntimeError(self.fail_fetch)
            return flat_series(100.0, days=90, last=self.feed[-1]), "test"

        self.monitor = btc.BtcMaMonitor(
            self.store,
            interval=60.0,
            cooldown_seconds=0.0,
            candle_provider=provider,
            alert_callback=self.on_event,
        )

    def on_event(self, event):
        self.events.append(dict(event))

    def cycle(self, last_price: float) -> dict:
        self.feed.append(last_price)
        return self.monitor.run_cycle()

    def test_first_cycle_only_baselines(self):
        # 装在「BTC 早就在均线上方」的时刻：那是现状，不是「刚刚上穿」
        result = self.cycle(120.0)
        self.assertTrue(result["ok"])
        self.assertFalse(result["crossed"])
        self.assertEqual(self.events, [])
        self.assertTrue(self.store.state()["established"])

    def test_cross_up_alerts_once(self):
        self.cycle(90.0)              # 基线：均线下方
        result = self.cycle(105.0)    # 站上均线 → 一次上穿
        self.assertTrue(result["crossed"])
        self.assertEqual(len(self.events), 1)
        event = self.events[0]
        self.assertEqual(event["reason"], "btc-ma-cross")
        self.assertEqual(event["symbol"], "BTC")
        self.assertEqual(event["days"], 90)
        self.assertAlmostEqual(event["price"], 105.0)
        self.assertAlmostEqual(event["ma"], 100.0)
        # 同一波不重复播报
        self.cycle(106.0)
        self.cycle(108.0)
        self.assertEqual(len(self.events), 1)

    def test_cross_down_is_silent_then_up_again_alerts(self):
        self.cycle(90.0)
        self.cycle(105.0)      # 上穿 → 弹
        self.cycle(95.0)       # 跌回均线下方 → 不弹
        self.assertEqual(len(self.events), 1)
        self.cycle(101.0)      # 再上穿 → 新的一波
        self.assertEqual(len(self.events), 2)

    def test_dead_band_does_not_flap(self):
        self.cycle(90.0)
        self.cycle(100.05)     # +0.05%：还在死区，不算上穿
        self.assertEqual(self.events, [])
        self.assertFalse(self.store.state()["above"])
        self.cycle(100.2)      # +0.2%：明确站上
        self.assertEqual(len(self.events), 1)

    def test_fetch_failure_keeps_state(self):
        self.cycle(90.0)
        before = dict(self.store.state())
        self.fail_fetch = "boom"
        result = self.monitor.run_cycle()
        self.assertFalse(result["ok"])
        self.assertIn("日线抓取失败", self.monitor.last_error)
        after = dict(self.store.state())
        self.assertEqual(before["above"], after["above"])
        self.assertEqual(before["established"], after["established"])
        self.assertEqual(self.events, [])

    def test_insufficient_candles_does_not_establish_state(self):
        self.monitor.candle_provider = lambda: (flat_series(100.0, days=40, last=120.0), "test")
        result = self.monitor.run_cycle()
        self.assertFalse(result["ok"])
        self.assertFalse(self.store.state().get("established"))
        self.assertEqual(self.events, [])

    def test_failed_delivery_is_retried_next_cycle(self):
        self.cycle(90.0)
        boom = {"fail": True}

        def picky(event):
            if boom["fail"]:
                raise RuntimeError("event stream down")

        self.monitor.on_event = picky
        self.cycle(105.0)                       # 判出上穿，但投递失败
        self.assertTrue(self.store.state()["pending"])
        self.assertEqual(self.events, [])

        boom["fail"] = False
        self.monitor.on_event = self.on_event
        result = self.cycle(106.0)              # 下一轮还在均线上方 → 补发
        self.assertTrue(result["alerted"])
        self.assertFalse(self.store.state()["pending"])
        self.assertEqual(len(self.events), 1)
        self.assertTrue(self.events[0]["retry"])

    def test_cooldown_suppresses_second_cross(self):
        monitor = btc.BtcMaMonitor(
            btc.BtcMaStore(Path(self.tmp) / "btc_ma_cool.sqlite"),
            cooldown_seconds=12 * 3600,
            candle_provider=lambda: (flat_series(100.0, days=90, last=self.feed[-1]), "test"),
            alert_callback=self.on_event,
        )
        self.monitor = monitor
        self.cycle(90.0)
        self.cycle(105.0)
        self.cycle(95.0)
        self.cycle(105.0)      # 冷静期内再穿一次：不弹，但状态照常推进
        self.assertEqual(len(self.events), 1)
        self.assertTrue(monitor.store.state()["above"])
        self.assertFalse(monitor.store.state()["pending"])

    def test_alerts_switch_off(self):
        self.store.set_alerts_enabled(False)
        self.cycle(90.0)
        self.cycle(105.0)
        self.assertEqual(self.events, [])
        # 关掉弹窗不等于关掉状态机：重新打开后不该把这一波补弹成「新上穿」
        self.store.set_alerts_enabled(True)
        self.cycle(107.0)
        self.assertEqual(self.events, [])

    def test_status_shape(self):
        self.cycle(90.0)
        status = self.monitor.status()
        self.assertEqual(status["symbol"], "BTC")
        self.assertEqual(status["days"], 90)
        self.assertFalse(status["above"])
        self.assertTrue(status["established"])
        self.assertFalse(status["running"])
        self.assertAlmostEqual(status["distancePct"], -10.0)


class SenderSourceTests(unittest.TestCase):
    """弹窗那段在 server.py 里（60k 行，导进来太重）—— 按源码钉关键字段。"""

    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / "server.py").read_text(encoding="utf-8", errors="replace")

    def block(self) -> str:
        start = self.source.index("def send_btc_ma_desktop_alert(")
        end = self.source.index("def big_move_payload(", start)
        return self.source[start:end]

    def test_red_skin_and_priority(self):
        block = self.block()
        self.assertIn('"alertTone": "red"', block)
        self.assertIn('"queuePriority": 88', block)
        self.assertIn('"priority": "流动性回归"', block)

    def test_key_prefix_and_identity(self):
        block = self.block()
        self.assertIn('"key": f"btc-ma:cross:', block)
        self.assertIn('"sourceId": "btc-ma"', block)
        self.assertIn('"board": "btc-ma"', block)
        self.assertIn('"symbol": "BTC"', block)

    def test_title_states_the_cross(self):
        block = self.block()
        self.assertIn("上穿日线", block)
        self.assertIn("流动性回归", block)

    def test_monitor_is_wired_on_primary_port(self):
        self.assertIn("BTC_MA_MONITOR.set_alert_callback(send_btc_ma_desktop_alert)", self.source)
        index = self.source.index("BTC_MA_MONITOR.set_alert_callback(send_btc_ma_desktop_alert)")
        snippet = self.source[index:index + 400]
        self.assertIn("if args.port == primary_monitor_port:", snippet)
        self.assertIn("BTC_MA_MONITOR.start()", snippet)


def _rmtree(path: str) -> None:
    for name in os.listdir(path):
        target = os.path.join(path, name)
        try:
            os.remove(target)
        except OSError:
            _rmtree(target)
    os.rmdir(path)


if __name__ == "__main__":
    unittest.main()
