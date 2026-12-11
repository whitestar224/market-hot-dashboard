"""AIcoin 热门榜「取不到时」的表现（2026-11-05）。

用户截图反馈：官方加密接口和桌面端调试口同时挂掉时，卡片把两条 requests 异常的
全文（URL / 端口 / WinError 编号）直接糊在中间 —— 既看不懂，也不知道该做什么。

这一组用例守三件事：

* 实时源断了要**回落展示上一次真实榜单**，但必须标成 stale 并写明「X 分钟前」，
  绝不允许把旧榜单伪装成实时（否则就是 2026 年那次 "Fix AICoin hot list refresh"
  要治的老毛病）；
* 空卡上只留一句人话 + 该干什么，完整异常进 ``detail``；
* 官方接口失败后要有冷却，别让每次刷新都白等 18 秒超时。
"""

import json
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

import server


def source_payload(updated_at_ms=None, rows=None):
    rows = rows if rows is not None else [
        {"rank": index + 1, "symbol": symbol, "name": symbol, "rows": []}
        for index, symbol in enumerate(("SNDK", "ZEC", "SOXL", "XAU", "AKE"))
    ]
    payload = {
        "id": "aicoin",
        "title": "AIcoin 热门榜",
        "status": "ok",
        "subtitle": "AICoin encrypted getHotCoinHour, count=666, currency USD",
        "sourceName": "AICoin encrypted getHotCoinHour",
        "rows": rows,
    }
    if updated_at_ms is not None:
        payload["updatedAt"] = updated_at_ms
    return payload


class AicoinStaleFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "market-hot_aicoin.json"

    def tearDown(self):
        self.tmp.cleanup()

    def write_cache(self, payload):
        self.path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_expired_cache_is_still_offered_instead_of_a_dead_card(self):
        """缓存 3 小时前的也必须能回落 —— 以前「超过 30 分钟就不许回落」才导致空卡。"""

        three_hours_ago = int(time.time() * 1000) - 3 * 3600 * 1000
        self.write_cache(source_payload(three_hours_ago))
        self.assertTrue(server.source_fallback_allowed("aicoin", self.path))

    def test_fallback_is_marked_stale_with_its_age(self):
        two_hours_ago = int(time.time() * 1000) - 2 * 3600 * 1000
        self.write_cache(source_payload(two_hours_ago))

        fallback = server.cached_source_fallback("aicoin", self.path)

        self.assertEqual(fallback["status"], "stale")
        self.assertEqual(len(fallback["rows"]), 5)
        self.assertIn("小时前", fallback["subtitle"])
        self.assertIn("实时源不可用", fallback["subtitle"])
        # 时间戳保持原始抓取时间，别让「读缓存」把它刷新成现在。
        self.assertEqual(fallback["updatedAt"], two_hours_ago)
        self.assertGreaterEqual(fallback["staleMinutes"], 119)

    def test_minutes_old_cache_says_minutes(self):
        twelve_minutes_ago = int(time.time() * 1000) - 12 * 60 * 1000
        self.write_cache(source_payload(twelve_minutes_ago))

        fallback = server.cached_source_fallback("aicoin", self.path)

        self.assertIn("12 分钟前", fallback["subtitle"])

    def test_empty_cache_still_yields_nothing(self):
        """没有行就还是让它报错 —— 回落不是用来掩盖「一次都没成功过」的。

        要连市场缓存一起隔离：本机 ``api_market-hot.json`` 里常年存着上一份真实榜单，
        不隔离的话这个用例会随当天有没有成功抓到数据而时绿时红。
        """

        self.write_cache(source_payload(int(time.time() * 1000), rows=[]))
        with unittest.mock.patch.object(
            server, "api_cache_path", lambda key: Path(self.tmp.name) / "api_missing.json"
        ):
            self.assertEqual(server.cached_source_fallback("aicoin", self.path), {})

    def test_other_sources_are_not_touched_by_the_stale_marking(self):
        self.write_cache({
            "id": "binance", "title": "币安热门", "status": "ok",
            "sourceName": "币安", "rows": [{"rank": 1, "symbol": "BTC"}],
            "updatedAt": int(time.time() * 1000) - 5 * 3600 * 1000,
        })

        fallback = server.cached_source_fallback("binance", self.path)

        self.assertNotEqual(fallback["status"], "stale")
        self.assertEqual(len(fallback["rows"]), 1)


class AicoinFailureHintTests(unittest.TestCase):
    """空卡上的一句话必须说清「哪条断了」，而不是甩 requests 的全文。"""

    def test_ssl_reset_reads_as_needs_a_proxy(self):
        hint = server.aicoin_rest_hint(
            OSError("SSLError(SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING]'))")
        )
        self.assertIn("连不上", hint)

    def test_timeout_reads_as_timeout(self):
        self.assertIn("超时", server.aicoin_rest_hint(TimeoutError("connection timed out")))

    def test_missing_local_state_is_named(self):
        hint = server.aicoin_rest_hint(RuntimeError("AICoin local authorized state was not found"))
        self.assertIn("授权态", hint)

    def test_client_refused_port_reads_as_debug_port_closed(self):
        hint = server.aicoin_client_hint(
            ConnectionError("[WinError 10061] 由于目标计算机积极拒绝，无法连接。")
        )
        self.assertIn("9222", hint)

    def test_proxy_swallowed_debug_port_is_called_out(self):
        """http_proxy 把 127.0.0.1 也代理走时 /json/list 回的是 HTML → JSON 解析失败。"""

        hint = server.aicoin_client_hint(json.JSONDecodeError("Expecting value", "<html>", 0))
        self.assertIn("http_proxy", hint)

    def test_card_message_stays_short_and_actionable(self):
        raw = (
            "SSLError(HTTPSConnectionPool(host='vip-pcapi.aicoin.com', port=443): "
            "Max retries exceeded with url: /api/upgrade/billboard/getHotCoinHour)"
        )
        message = server.aicoin_unavailable_message(
            server.aicoin_rest_hint(OSError(raw)),
            server.aicoin_client_hint(ConnectionError("[WinError 10061] refused")),
        )
        self.assertNotIn("HTTPSConnectionPool", message)
        self.assertLess(len(message), 200)
        self.assertIn("--remote-debugging-port=9222", message)


class AicoinUnavailableCardTests(unittest.TestCase):
    def test_unavailable_card_keeps_the_raw_reason_in_detail(self):
        card = server.aicoin_unavailable("官方接口连不上。", detail="rest: boom")
        self.assertEqual(card["status"], "unavailable")
        self.assertEqual(card["rows"], [])
        self.assertEqual(card["detail"], "rest: boom")
        self.assertIn("官方接口连不上", card["emptyMessage"])


class AicoinNeverLaunchesTheDesktopAppTests(unittest.TestCase):
    """用户 2026-11-05：不要在后台反复起 AiCoin 桌面端，要「无感」。

    老实现会在调试口没开时「强杀 AiCoin → 带 --remote-debugging-port 重开 → 等 18 秒」，
    现象是桌面上的 AiCoin 窗口隔一会儿自己弹出来。这一组守住「永不启动 GUI 进程」。
    """

    def test_ensure_never_spawns_a_process(self):
        calls = []

        def record(*args, **kwargs):
            calls.append(args)
            raise AssertionError("服务端不允许拉起 AiCoin 桌面端")

        with unittest.mock.patch.object(server.subprocess, "Popen", record), \
                unittest.mock.patch.object(server.subprocess, "run", record):
            server.ensure_aicoin_cdp_ready("127.0.0.1", "9222")

        self.assertEqual(calls, [])

    def test_card_message_does_not_ask_the_service_to_relaunch_the_client(self):
        message = server.aicoin_unavailable_message(
            "官方接口连不上（本机直连被重置，需要代理）",
            "AiCoin 客户端没开调试口（127.0.0.1:9222）",
        )
        self.assertIn("不会在后台启停客户端", message)
        self.assertNotIn("让服务自动", message)
        # 仍然告诉用户「想走客户端通道该怎么做」。
        self.assertIn("--remote-debugging-port=9222", message)


class AicoinDebugPortProbeCooldownTests(unittest.TestCase):
    """客户端没开时，别每次刷新都去敲 9222 白等 2~4 秒。"""

    def setUp(self):
        server.AICOIN_CDP_PROBE["until"] = 0.0

    def tearDown(self):
        server.AICOIN_CDP_PROBE["until"] = 0.0

    def test_probe_failure_is_remembered_for_a_minute(self):
        probes = []

        def boom(*args, **kwargs):
            probes.append(args)
            raise ConnectionError("[WinError 10061] 目标计算机积极拒绝")

        with unittest.mock.patch.object(server.requests, "get", boom):
            with self.assertRaises(Exception):
                server.aicoin_client_hot_payload()
            self.assertGreater(server.AICOIN_CDP_PROBE["until"], time.time())
            # 第二次不再真的去敲调试口。
            with self.assertRaises(RuntimeError):
                server.aicoin_client_hot_payload()

        self.assertEqual(len(probes), 1)

class AicoinSourceNoteTests(unittest.TestCase):
    """``sourceName`` 追加注解必须去重限长。

    2026-12-11 现场：兜底每轮拼一次「· 实时返回为空」，payload 里同一句重复了 50 次。
    """

    def test_same_note_is_not_appended_twice(self):
        source = {"sourceName": "AICoin encrypted getHotCoinHour"}
        for _ in range(5):
            server.append_source_note(source, "实时返回为空")
        self.assertEqual(source["sourceName"].count("实时返回为空"), 1)

    def test_notes_are_capped_and_keep_the_first_segment(self):
        source = {"sourceName": "市场缓存"}
        for index in range(10):
            server.append_source_note(source, f"第{index}次失败")
        parts = source["sourceName"].split(" · ")
        self.assertEqual(parts[0], "市场缓存")
        self.assertLessEqual(len(parts), 4)          # 首段 + keep 3 段
        self.assertIn("第9次失败", source["sourceName"])
        self.assertLessEqual(len(source["sourceName"]), 160)

    def test_empty_note_is_a_noop(self):
        source = {"sourceName": "本地缓存"}
        server.append_source_note(source, "")
        self.assertEqual(source["sourceName"], "本地缓存")

    def test_legacy_repeats_are_cleaned_up(self):
        """历史 payload 里已经堆了 50 次的旧字符串，路过这里也要被归一。"""

        legacy = " · ".join(["AICoin encrypted getHotCoinHour", "市场缓存"] + ["实时返回为空"] * 50)
        source = {"sourceName": legacy}
        server.append_source_note(source, "实时返回为空")
        self.assertEqual(source["sourceName"].count("实时返回为空"), 1)
        self.assertLessEqual(len(source["sourceName"]), 160)
        self.assertTrue(source["sourceName"].startswith("AICoin encrypted getHotCoinHour"))

    def test_cache_provenance_notes_are_exclusive(self):
        copied = server.cached_source_copy(
            {"rows": [{"rank": 1}], "sourceName": "AICoin encrypted getHotCoinHour · 市场缓存"},
            "本地缓存",
        )
        self.assertNotIn("市场缓存", copied["sourceName"])
        self.assertIn("本地缓存", copied["sourceName"])


class AicoinCorruptCacheRepairTests(unittest.TestCase):
    """坏缓存（全 \\0）要能被市场缓存重建，否则重启即空卡。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "market-hot_aicoin.json"
        self.api_payload = self.root / "api_market-hot.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_zero_filled_cache_is_detected(self):
        self.path.write_bytes(b"\x00" * 64)
        self.assertTrue(server.source_cache_file_is_corrupt(self.path))
        # 不存在 / 空文件是冷启动，不算坏。
        self.assertFalse(server.source_cache_file_is_corrupt(self.root / "missing.json"))
        self.path.write_bytes(b"")
        self.assertFalse(server.source_cache_file_is_corrupt(self.path))

    def test_corrupt_cache_is_rebuilt_from_the_market_payload(self):
        self.path.write_bytes(b"\x00" * 2978)   # 2026-12-11 现场那个文件的形态
        three_hours_ago = int(time.time() * 1000) - 3 * 3600 * 1000
        self.api_payload.write_text(
            json.dumps({"sources": [source_payload(three_hours_ago)]}, ensure_ascii=False),
            encoding="utf-8",
        )

        with unittest.mock.patch.object(server, "api_cache_path", lambda key: self.api_payload):
            fallback = server.cached_source_fallback("aicoin", self.path)

        self.assertEqual(fallback["status"], "stale")
        self.assertIn("小时前", fallback["subtitle"])
        # 关键：坏文件被重建了，而且年龄没被刷新成「刚刚」。
        self.assertFalse(server.source_cache_file_is_corrupt(self.path))
        rebuilt = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(rebuilt["updatedAt"], three_hours_ago)
        self.assertEqual(len(rebuilt["rows"]), 5)


class AicoinLiveReasonTests(unittest.TestCase):
    """实时失败原因要跟着缓存一起送到副标题，不能只剩「实时返回为空」。"""

    def test_login_required_is_named(self):
        hint = server.aicoin_rest_hint(
            RuntimeError("AICoin encrypted API returned no hot rows (login required)")
        )
        self.assertIn("login required", hint)
        self.assertIn("登录", hint)

    def test_reason_lands_on_the_stale_subtitle(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "market-hot_aicoin.json"
            cache_path.write_text(
                json.dumps(source_payload(int(time.time() * 1000) - 20 * 60 * 1000), ensure_ascii=False),
                encoding="utf-8",
            )

            def fetcher():
                return server.aicoin_unavailable(
                    "官方接口要求重新登录（login required）。",
                    reason="官方接口要求重新登录（login required）",
                )

            with unittest.mock.patch.object(server, "source_cache_path", lambda key, api_key: cache_path):
                fallback = server.cached_or_fallback_source(
                    "aicoin",
                    fetcher,
                    api_key="market-hot",
                    fallback_group="aicoin",
                    error_title="",
                    error_subtitle="",
                    error_empty_title="",
                )

            self.assertEqual(fallback["status"], "stale")
            self.assertIn("实时源不可用", fallback["subtitle"])
            self.assertIn("login required", fallback["subtitle"])
            self.assertEqual(fallback["liveError"], "官方接口要求重新登录（login required）")


class AicoinTokenPersistenceTests(unittest.TestCase):
    """能用的 token 要落盘，下一轮别再从失效那条开始试。

    2026-12-11：用户重新登录后可用 token 只出现在 leveldb 里，而
    ``aicoin_payload_token.txt`` 里还是旧会话 —— 每轮刷新都先拿旧 token 打一次
    （实测白等 1.9 秒 + 403），才轮到能用的那条。成功时把赢家写回去就没有这笔开销。
    """

    def test_working_token_is_persisted_for_the_next_round(self):
        dead, good = "dead-token-0000000000000000", "good-token-1111111111111111"
        calls: list[str] = []

        class FakeResponse:
            def __init__(self, token):
                self.token = token
                self.headers: dict[str, str] = {}

            def raise_for_status(self):
                return None

        def fake_post(url, json=None, headers=None, cookies=None, timeout=None):
            token = (json or {}).get("token", "")
            calls.append(token)
            return FakeResponse(token)

        def fake_decrypt(response, aes_key, aes_iv):
            if response.token == dead:
                return {"success": False, "message": "login required", "status": 403, "data": None}
            return {"list": [{"coinShow": "ZEC"}], "count": 1}

        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "aicoin_payload_token.txt"
            token_path.write_text(dead, encoding="utf-8")
            with unittest.mock.patch.object(server, "AICOIN_PAYLOAD_TOKEN_PATH", token_path), \
                    unittest.mock.patch.object(server, "aicoin_token_candidates", lambda: [dead, good]), \
                    unittest.mock.patch.object(server, "aicoin_encrypt_body", lambda body: ({"token": body["token"]}, b"", b"")), \
                    unittest.mock.patch.object(server, "aicoin_decrypt_response", fake_decrypt), \
                    unittest.mock.patch.object(server.requests, "post", fake_post):
                payload = server.aicoin_rest_hot_payload()

            self.assertEqual(calls, [dead, good])
            self.assertEqual(payload["count"], 1)
            self.assertEqual(token_path.read_text(encoding="utf-8").strip(), good)


class AicoinRestCooldownTests(unittest.TestCase):
    """只有「网络层」失败才吃 5 分钟冷却，token 类失败 30 秒就能重试。

    2026-12-11：``login required``（token 被客户端滚动作废）套了 300 秒冷却，
    结果卡片在缓存上僵了整整 5 分钟，而实际上 30 秒后换条 token 就通了。
    """

    def test_login_failure_uses_the_short_cooldown(self):
        self.assertEqual(server.aicoin_rest_cooldown("官方接口要求重新登录（login required）"),
                         server.AICOIN_TOKEN_COOLDOWN_SECONDS)
        self.assertLess(server.AICOIN_TOKEN_COOLDOWN_SECONDS, server.AICOIN_REST_COOLDOWN_SECONDS)

    def test_network_failure_keeps_the_long_cooldown(self):
        self.assertEqual(server.aicoin_rest_cooldown("官方接口连不上（本机直连被重置，需要代理）"),
                         server.AICOIN_REST_COOLDOWN_SECONDS)
        self.assertEqual(server.aicoin_rest_cooldown("官方接口超时"), server.AICOIN_REST_COOLDOWN_SECONDS)

    def test_empty_board_also_retries_soon(self):
        self.assertEqual(server.aicoin_rest_cooldown("官方接口返回了空榜单（empty response）"),
                         server.AICOIN_TOKEN_COOLDOWN_SECONDS)

    def test_fetch_aicoin_sets_the_cooldown_from_the_failure_kind(self):
        with unittest.mock.patch.object(server, "AICOIN_REST_FAILURE", {"until": 0.0, "reason": ""}), \
                unittest.mock.patch.object(server, "aicoin_rest_hot_payload",
                                           side_effect=RuntimeError("AICoin encrypted API returned no hot rows (login required)")), \
                unittest.mock.patch.object(server, "aicoin_client_hot_payload",
                                           side_effect=RuntimeError("127.0.0.1:9222 调试口未开启")), \
                unittest.mock.patch.object(server, "source_fallback_allowed", lambda *a, **k: False), \
                unittest.mock.patch.object(server, "cached_or_fallback_source", side_effect=lambda key, fetcher, **kw: fetcher()):
            before = time.time()
            server.fetch_aicoin()
            state = server.AICOIN_REST_FAILURE
        self.assertAlmostEqual(state["until"] - before, server.AICOIN_TOKEN_COOLDOWN_SECONDS, delta=5)
        self.assertIn("login required", state["reason"])


if __name__ == "__main__":
    unittest.main()
