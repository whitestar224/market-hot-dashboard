"""链上新报价代币 / 新配对底池（用户 2026-11-30）。

需求原话：「有没有办法监控到链上的新增底池，比如今天新增了一个腾讯股票代币底池」，
随后澄清「我说的是新的底池，不是新的币，也就是之前就没出现过的一个可以用来做配对的
底池报价代币」。

三条线各自验：

* 归一化：GT 的 `new_pools` 响应（`{net}_{address}` 前缀、ISO 时间、字符串化的
  reserve_in_usd）能被拆成「池子 + 标的侧 + 计价侧」；
* 判定：主流计价资产放过、首轮只建基线、新报价代币弹一条、之后前 3 个配对池各一条、
  第 4 个起要 ≥$20k、老池子不弹、同一池子不重复弹、每小时上限；
* 排版落在 ``server.send_quote_pool_desktop_alert``，断言标题正文能拼出来。

数据源用假 fetcher 注入，不联网。
"""

import sys as _sys
import time
import unittest
from pathlib import Path as _Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

# --- 业务代码在 src/ 下：把它加进 sys.path 才能 `from app.x import y` ---------
_SRC_DIR = _Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in _sys.path:
    _sys.path.insert(0, str(_SRC_DIR))
# ---------------------------------------------------------------------------
from app.monitors import quote_token_monitor as QTM
import server

NOW_MS = int(time.time() * 1000)
WBNB = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"
USDT = "0x55d398326f99059ff775485246999027b3197955"
# 一个**不在**白名单里的报价代币地址（ANTB 那一类）。
QUOTE = "0x38dd2678000000000000000000000000000abcde"
BASE = "0x1111111111111111111111111111111111111111"
# 2026-12-02 那次真实漏报的两个地址：米兔（BSC，geniusfun）与它的计价侧 wXIAOx。
MITU = "0xf8e2f68e4c7c23b72423f40449b8e33aea916ea9"
WXIAOX = "0x076cf393e701839fc7a5832d2c68aafa235682ae"


def pool(
    address="0x" + "a" * 40,
    *,
    chain="bsc",
    name="NEW / ANTB",
    quote=QUOTE,
    quote_symbol="ANTB",
    base=BASE,
    base_symbol="NEW",
    liquidity=32000.0,
    age_seconds=60,
    dex="pancakeswap v2",
):
    return {
        "chain": chain,
        "pool": address,
        "poolName": name,
        "dex": dex,
        "createdAt": NOW_MS - age_seconds * 1000,
        "liquidityUsd": liquidity,
        "base": {"address": base, "symbol": base_symbol, "name": base_symbol},
        "quote": {"address": quote, "symbol": quote_symbol, "name": quote_symbol},
        "observedAt": NOW_MS,
    }


def make_monitor(rows_by_chain, *, pair=None, chains=("bsc",), directory=None):
    # Windows 上 sqlite 句柄偶尔要等 GC 才放，清理失败不该让测试红。
    tmp = directory or TemporaryDirectory(ignore_cleanup_errors=True)
    monitor = QTM.QuoteTokenMonitor(
        _Path(tmp.name) / "quote.sqlite",
        chains=chains,
        fetcher=lambda chain: list(rows_by_chain.get(chain) or []),
        # 默认让 GMGN 闸「不参与」（unsupported = 这条链 GMGN 没有），大多数用例验的
        # 是闸后面的逻辑；闸本身由 ``GmgnPairGateTests`` / ``QuoteAgeTests`` 单独验。
        pair_lookup=pair or (lambda chain, address: ("unsupported", "", "", 0)),
    )
    return monitor, tmp


class NormalizeTests(unittest.TestCase):
    def test_strips_network_prefix_and_reads_both_sides(self):
        payload = {
            "data": [
                {
                    "id": "bsc_0x" + "b" * 40,
                    "attributes": {
                        "address": "0x" + "b" * 40,
                        "name": "NEW / ANTB",
                        "pool_created_at": "2026-11-30T10:00:00Z",
                        "reserve_in_usd": "32000.5",
                        "dex_id": "pancakeswap-v2",
                    },
                    "relationships": {
                        "base_token": {"data": {"id": "bsc_0x" + "1" * 40}},
                        "quote_token": {"data": {"id": "bsc_0x" + "2" * 40}},
                    },
                }
            ],
            "included": [
                {"id": "bsc_0x" + "1" * 40, "attributes": {"symbol": "new", "name": "New Coin"}},
                {"id": "bsc_0x" + "2" * 40, "attributes": {"symbol": "antb", "name": "ANTB"}},
            ],
        }
        rows = QTM.normalize_new_pool_rows(payload, "bsc")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["pool"], "0x" + "b" * 40)
        self.assertEqual(row["base"]["address"], "0x" + "1" * 40)
        self.assertEqual(row["base"]["symbol"], "NEW")
        self.assertEqual(row["quote"]["address"], "0x" + "2" * 40)
        self.assertEqual(row["quote"]["symbol"], "ANTB")
        self.assertAlmostEqual(row["liquidityUsd"], 32000.5)
        self.assertEqual(row["createdAt"], 1796032800000)

    def test_solana_mint_keeps_case(self):
        # base58 大小写敏感：小写化就是另一个 mint，绝不能动。
        mint = "So11111111111111111111111111111111111111112"
        self.assertEqual(QTM.quote_identity("solana", mint), mint)
        self.assertEqual(QTM.quote_identity("bsc", "0x" + "A" * 40).lower(), "0x" + "a" * 40)
        self.assertEqual(QTM.quote_identity("bsc", "not-an-address"), "")

    def test_mainstream_whitelist(self):
        self.assertEqual(QTM.mainstream_quote_label("bsc", WBNB), "WBNB")
        self.assertEqual(QTM.mainstream_quote_label("bsc", QTM.NATIVE_PSEUDO), "BNB")
        self.assertEqual(QTM.mainstream_quote_label("robinhood", QTM.NATIVE_PSEUDO_E), "ETH")
        self.assertEqual(QTM.mainstream_quote_label("elysium", QTM.NATIVE_PSEUDO), "HYPE")
        self.assertEqual(QTM.mainstream_quote_label("bsc", QUOTE), "")


class DecisionTests(unittest.TestCase):
    def test_first_cycle_does_not_swallow_recent_quote_token(self):
        """首轮也照报 —— 没有「基线静默」这回事。

        2026-12-01 的一天：`MINIMAXB` 13:59 第一次被当成计价侧（`马嘉祺 / MINIMAXB`），
        服务 15:18 才起，旧逻辑的「首轮基线」把它整批吞了，用户对着 GMGN 截图问
        「我要的是报价代币，比如这里的 MINIMAXB」。
        """
        monitor, tmp = make_monitor({"bsc": [pool()]})
        with tmp:
            hits = monitor.poll_once()
            self.assertEqual([hit["kind"] for hit in hits], ["new-quote"])
            self.assertEqual(monitor.store.quote_row("bsc", QUOTE)["status"], "new")
            monitor.close()

    def test_first_cycle_still_rejects_old_quote_token(self):
        # 首轮同样要过三层闸：反查说它一个月前就当过计价侧 → 不报。
        monitor, tmp = make_monitor(
            {"bsc": [pool()]},
            pair=lambda chain, address: ("ok", QUOTE, "ANTB", NOW_MS - 60 * 86400 * 1000),
        )
        with tmp:
            self.assertEqual(monitor.poll_once(), [])
            self.assertEqual(monitor.store.quote_row("bsc", QUOTE)["status"], "legacy")
            monitor.close()

    def test_mainstream_quote_never_enters_quote_table(self):
        monitor, tmp = make_monitor({"bsc": [pool(quote=WBNB, quote_symbol="WBNB")]})
        with tmp:
            monitor.poll_once()
            monitor.poll_once()
            self.assertIsNone(monitor.store.quote_row("bsc", WBNB))
            monitor.close()

    def test_new_quote_token_alerts_once_then_first_three_pools(self):
        # 配对池弹窗默认是**关**的（用户只要「新报价代币」），这条用例专门验那套阈值，
        # 所以显式打开。
        monitor, tmp = make_monitor({"bsc": []})
        with tmp:
            monitor.set_pool_alerts_enabled(True)
            events = []
            monitor.set_alert_callback(events.append)

            monitor._fetch_chain = lambda chain: [pool("0x" + "1" * 40)]
            hits = monitor.poll_once()
            self.assertEqual([hit["kind"] for hit in hits], ["new-quote"])
            self.assertEqual(hits[0]["quoteSymbol"], "ANTB")

            # 第 2、3 个配对池（流动性 600 ≥ 500）各一条
            for index, address in enumerate(("0x" + "2" * 40, "0x" + "3" * 40), start=2):
                monitor._fetch_chain = lambda chain, a=address, i=index: [
                    pool(a, name=f"N{i} / ANTB", base_symbol=f"N{i}", liquidity=600.0)
                ]
                hits = monitor.poll_once()
                self.assertEqual([hit["kind"] for hit in hits], ["new-pool"])
                self.assertEqual(hits[0]["pairIndex"], index)

            # 第 4 个池子只有 600 → 低于 $20k 门槛，不弹
            monitor._fetch_chain = lambda chain: [
                pool("0x" + "4" * 40, name="N4 / ANTB", base_symbol="N4", liquidity=600.0)
            ]
            self.assertEqual(monitor.poll_once(), [])

            # 第 5 个池子 25,000 → 弹
            monitor._fetch_chain = lambda chain: [
                pool("0x" + "5" * 40, name="BIG / ANTB", base_symbol="BIG", liquidity=25000.0)
            ]
            hits = monitor.poll_once()
            self.assertEqual([hit["kind"] for hit in hits], ["new-pool"])
            self.assertEqual(hits[0]["baseSymbol"], "BIG")

            # 同一批再给一次 → 不重复弹
            self.assertEqual(monitor.poll_once(), [])
            monitor.close()

    def test_low_liquidity_first_pool_is_silent_but_token_is_kept(self):
        monitor, tmp = make_monitor({"bsc": []})
        with tmp:
            monitor.poll_once()
            monitor._fetch_chain = lambda chain: [pool(liquidity=0.0)]
            self.assertEqual(monitor.poll_once(), [])
            self.assertEqual(monitor.store.quote_row("bsc", QUOTE)["status"], "new")
            # 下一个池子流动性够了 → 补报「新报价代币」那条，而不是「第 1 个配对池」
            monitor._fetch_chain = lambda chain: [
                pool("0x" + "9" * 40, name="GOOD / ANTB", liquidity=900.0)
            ]
            hits = monitor.poll_once()
            self.assertEqual([hit["kind"] for hit in hits], ["new-quote"])
            monitor.close()

    def test_pool_older_than_window_is_legacy(self):
        # 池子自己都老过 24 小时窗口了 → 不是「刚出现的报价代币」，只入库。
        monitor, tmp = make_monitor({"bsc": []})
        with tmp:
            monitor.poll_once()
            monitor._fetch_chain = lambda chain: [pool(age_seconds=30 * 3600)]
            self.assertEqual(monitor.poll_once(), [])
            self.assertEqual(monitor.store.quote_row("bsc", QUOTE)["status"], "legacy")
            monitor.close()

    def test_known_quote_old_pair_pool_is_silent(self):
        # 已知报价代币：8 小时前建的配对池超过 6 小时窗口，静默入册（防重启补数据炸屏）。
        monitor, tmp = make_monitor({"bsc": []})
        with tmp:
            monitor.set_pool_alerts_enabled(True)
            monitor._fetch_chain = lambda chain: [pool("0x" + "1" * 40)]
            self.assertEqual(len(monitor.poll_once()), 1)
            monitor._fetch_chain = lambda chain: [
                pool("0x" + "2" * 40, name="OLD / ANTB", base_symbol="OLD",
                     liquidity=99999.0, age_seconds=8 * 3600)
            ]
            self.assertEqual(monitor.poll_once(), [])
            monitor.close()

    def test_ancient_quote_token_is_legacy(self):
        # GMGN 说这个报价币两个月前就建了 → 不是「新报价代币」，只入库。
        old = NOW_MS - 60 * 86400 * 1000
        monitor, tmp = make_monitor(
            {"bsc": []}, pair=lambda chain, address: ("ok", QUOTE, "ANTB", old)
        )
        with tmp:
            monitor._fetch_chain = lambda chain: [pool()]
            self.assertEqual(monitor.poll_once(), [])
            self.assertEqual(monitor.store.quote_row("bsc", QUOTE)["status"], "legacy")
            monitor.close()

    def test_gmgn_unavailable_never_alerts_until_verified(self):
        """GMGN 查不到就不许弹（2026-12-01 用户对着误报问「之前就有了啊」）。

        **故意 fail-closed**：拿不到就什么都不判定、也不落库，等下一轮（同一个池子还在
        `new_pools` 里）再问；问到「是新币」才弹一条。
        """
        monitor, tmp = make_monitor(
            {"bsc": []}, pair=lambda chain, address: ("unavailable", "", "", 0)
        )
        with tmp:
            monitor._fetch_chain = lambda chain: [pool("0x" + "1" * 40)]
            self.assertEqual(monitor.poll_once(), [])
            self.assertIsNone(monitor.store.quote_row("bsc", QUOTE))

            # GMGN 恢复 → 同一批数据再来，这时才报
            monitor.pair_resolver = lambda chain, address: ("ok", QUOTE, "ANTB", NOW_MS)
            hits = monitor.poll_once()
            self.assertEqual([hit["kind"] for hit in hits], ["new-quote"])
            self.assertEqual(monitor.store.quote_row("bsc", QUOTE)["status"], "new")
            monitor.close()

    def test_legacy_quote_token_only_reports_big_pools(self):
        """老计价单位（比如 solana 上的 PUMP）不能享受「前 3 个配对池各报一条」。

        2026-12-01 的误报就是这个：``Ye / PUMP`` 只有 $3,210，却因为「PUMP 是本轮新
        出现的报价代币」被当成第 1 个配对池弹了出来 —— 而 PUMP 早在当计价单位。
        """
        monitor, tmp = make_monitor(
            {"bsc": []},
            pair=lambda chain, address: ("ok", QUOTE, "ANTB", NOW_MS - 60 * 86400 * 1000),
        )
        with tmp:
            monitor.set_pool_alerts_enabled(True)
            monitor._fetch_chain = lambda chain: [pool("0x" + "1" * 40, liquidity=3210.0)]
            self.assertEqual(monitor.poll_once(), [])
            self.assertEqual(monitor.store.quote_row("bsc", QUOTE)["status"], "legacy")

            # 小池子（$3,210）静默
            monitor._fetch_chain = lambda chain: [
                pool("0x" + "2" * 40, name="Ye / ANTB", liquidity=3210.0)
            ]
            self.assertEqual(monitor.poll_once(), [])

            # 大池子（$45,000）照报
            monitor._fetch_chain = lambda chain: [
                pool("0x" + "3" * 40, name="BIG / ANTB", base_symbol="BIG", liquidity=45000.0)
            ]
            hits = monitor.poll_once()
            self.assertEqual([hit["kind"] for hit in hits], ["new-pool"])
            monitor.close()

    def test_hourly_cap_stops_alerting_but_keeps_recording(self):
        chains = ("bsc", "solana", "robinhood", "elysium")
        monitor, tmp = make_monitor({chain: [] for chain in chains}, chains=chains)
        with tmp:
            monitor.poll_once()

            def fresh(chain):
                # 每轮每链给一个新的报价代币（地址不同，symbol 相同 —— 按地址去重）
                seed = monitor._rotation
                address = "0x" + f"{abs(hash((chain, seed))) % (16 ** 40):040x}"
                return [pool(address, chain=chain, quote=address, liquidity=9000.0)]

            monitor._fetch_chain = fresh
            total = 0
            for _ in range(QTM.QUOTE_MAX_PER_HOUR + 4):
                total += len(monitor.poll_once())
            self.assertEqual(total, QTM.QUOTE_MAX_PER_HOUR)
            monitor.close()

    def test_fetch_failure_is_not_an_empty_board(self):
        monitor, tmp = make_monitor({"bsc": []})
        with tmp:
            def boom(chain):
                raise RuntimeError("boom")

            monitor._fetch_chain = boom
            self.assertEqual(monitor.poll_once(), [])
            status = monitor.status()
            self.assertIn("bsc", status["chainErrors"])
            # 失败那轮**不算**基线：下一轮仍按「首轮」处理，绝不把突发当新币炸出来。
            self.assertFalse(status["firstCycleDone"]["bsc"])
            monitor.close()


class GmgnPairGateTests(unittest.TestCase):
    """GMGN 的 pair 闸（用户 2026-12-01：「用 GMGN 的 pair」）。

    GT 说某个池子的计价侧是 X 不算数 —— pump.fun / fourmeme 允许任意两个币开池。
    必须 GMGN 说「这个**标的币**的交易对就是 X」才算。
    """

    def test_mismatch_is_silent(self):
        # GMGN 说这个标的币的交易对是 WBNB，不是我们的报价币 → 不报。
        monitor, tmp = make_monitor(
            {"bsc": [pool()]}, pair=lambda chain, base: ("ok", WBNB, "WBNB", NOW_MS)
        )
        with tmp:
            self.assertEqual(monitor.poll_once(), [])
            self.assertIsNone(monitor.store.quote_row("bsc", QUOTE))
            monitor.close()

    def test_match_alerts(self):
        monitor, tmp = make_monitor(
            {"bsc": [pool()]}, pair=lambda chain, base: ("ok", QUOTE, "ANTB", NOW_MS)
        )
        with tmp:
            hits = monitor.poll_once()
            self.assertEqual([hit["kind"] for hit in hits], ["new-quote"])
            monitor.close()

    def test_unavailable_is_silent_and_does_not_poison_store(self):
        # GMGN 429/超时 → 不判定、**也不落库**，下一轮还能重新判。
        monitor, tmp = make_monitor(
            {"bsc": [pool()]}, pair=lambda chain, base: ("unavailable", "", "", 0)
        )
        with tmp:
            self.assertEqual(monitor.poll_once(), [])
            self.assertIsNone(monitor.store.quote_row("bsc", QUOTE))
            monitor.close()


class KolDetectTests(unittest.TestCase):
    """「聪明钱买入 → 反查它的计价侧」（用户 2026-12-02）。

    起因是一次真实的漏报：BSC 的 `米兔` 用 `wXIAOx`（小米股票代币）当计价，池子开在
    `geniusfun` 这个 launchpad 上 —— GeckoTerminal 的 `/networks/bsc/dexes/geniusfun`
    直接 **404**，GMGN 战壕榜也不收。上游两条新池源都不认它，`new_pools` 里永远没有
    这个池子。但聪明钱的买单我们本来就实时看得到，从买单反查就能覆盖这类 dex。

    同时钉住第二件事：`wXIAOx` 建币 123 天，**股票代币当计价免掉「报价币 ≤30 天」闸**，
    否则反查出来了也会被判 legacy。
    """

    def _monitor(self, pair, directory=None):
        return make_monitor({}, pair=pair, directory=directory)

    def test_tradfi_quote_bypasses_age_gate(self):
        """本次真实场景：wXIAOx 建币 123 天，但因为它是股票代币，照样要报。"""
        old = NOW_MS - 123 * 86400 * 1000

        def pair(chain, address):
            if address.lower() == WXIAOX:
                return ("ok", USDT, "USDT", old)
            return ("ok", WXIAOX, "wXIAOx", old)

        monitor, tmp = self._monitor(pair)
        with tmp:
            self.assertTrue(
                monitor.enqueue_kol_buy("bsc", MITU, symbol="米兔", wallet="antiposition", usd=467.4)
            )
            hits = monitor.poll_once()
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["kind"], "new-quote")
            self.assertEqual(hits[0]["quoteSymbol"], "wXIAOx")
            self.assertEqual(hits[0]["baseSymbol"], "米兔")
            self.assertEqual(hits[0]["via"], "kol")
            self.assertEqual(hits[0]["tradfi"], "股票代币")
            self.assertEqual(hits[0]["kolWallet"], "antiposition")
            self.assertAlmostEqual(hits[0]["kolUsd"], 467.4, places=1)
            # 报过之后不再重复。
            self.assertFalse(monitor.enqueue_kol_buy("bsc", MITU, symbol="米兔"))
            monitor.close()

    def test_old_non_tradfi_quote_is_silent_but_bookkept(self):
        """老 meme 第一次被当计价 —— 只记账不弹（用户明确否掉的 PUMP 那一类）。"""
        old = NOW_MS - 400 * 86400 * 1000

        def pair(chain, address):
            if address.lower() == QUOTE:
                return ("ok", USDT, "USDT", old)
            return ("ok", QUOTE, "ANTB", old)

        monitor, tmp = self._monitor(pair)
        with tmp:
            monitor.enqueue_kol_buy("bsc", BASE, symbol="NEW", wallet="x", usd=500)
            self.assertEqual(monitor.poll_once(), [])
            row = monitor.store.quote_row("bsc", QUOTE)
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "legacy")
            self.assertEqual(int(row["alerted_at"] or 0), 0)
            monitor.close()

    def test_mainstream_quote_is_not_a_signal(self):
        monitor, tmp = self._monitor(lambda chain, address: ("ok", WBNB, "WBNB", NOW_MS))
        with tmp:
            monitor.enqueue_kol_buy("bsc", BASE, symbol="NEW")
            self.assertEqual(monitor.poll_once(), [])
            self.assertIsNone(monitor.store.quote_row("bsc", WBNB))
            monitor.close()

    def test_gmgn_unavailable_is_silent_and_retried(self):
        # 问不到就什么都不判，而且**不 settle**：下一轮还能再问。
        monitor, tmp = self._monitor(lambda chain, address: ("unavailable", "", "", 0))
        with tmp:
            self.assertTrue(monitor.enqueue_kol_buy("bsc", BASE, symbol="NEW"))
            self.assertEqual(monitor.poll_once(), [])
            self.assertIsNone(monitor.store.quote_row("bsc", QUOTE))
            self.assertTrue(monitor.enqueue_kol_buy("bsc", BASE, symbol="NEW"))
            monitor.close()

    def test_unsupported_chain_settles_immediately(self):
        # GMGN 明确不认这条链 → 不用重试，直接放弃这一笔。
        monitor, tmp = self._monitor(lambda chain, address: ("unsupported", "", "", 0))
        with tmp:
            self.assertTrue(monitor.enqueue_kol_buy("bsc", BASE, symbol="NEW"))
            self.assertEqual(monitor.poll_once(), [])
            self.assertFalse(monitor.enqueue_kol_buy("bsc", BASE, symbol="NEW"))
            monitor.close()

    def test_retry_gives_up_after_max_attempts(self):
        monitor, tmp = self._monitor(lambda chain, address: ("unavailable", "", "", 0))
        with tmp:
            for _ in range(QTM.QUOTE_KOL_MAX_ATTEMPTS):
                monitor.enqueue_kol_buy("bsc", BASE, symbol="NEW")
                monitor.poll_once()
            # 用完次数后不再入队（避免 429 期被同一笔反复打）。
            self.assertFalse(monitor.enqueue_kol_buy("bsc", BASE, symbol="NEW"))
            monitor.close()

    def test_already_alerted_quote_is_not_repeated(self):
        monitor, tmp = self._monitor(lambda chain, address: ("ok", QUOTE, "ANTB", NOW_MS))
        with tmp:
            monitor.enqueue_kol_buy("bsc", BASE, symbol="NEW")
            self.assertEqual(len(monitor.poll_once()), 1)
            # 换一个标的币、同一个报价币 → 不重复报。
            other = "0x2222222222222222222222222222222222222222"
            monitor.enqueue_kol_buy("bsc", other, symbol="NEW2")
            self.assertEqual(monitor.poll_once(), [])
            monitor.close()

    def test_toggle_off_drops_everything(self):
        monitor, tmp = make_monitor({}, pair=lambda c, a: ("ok", QUOTE, "ANTB", NOW_MS))
        with tmp:
            with patch.object(QTM, "QUOTE_KOL_DETECT", False):
                self.assertFalse(monitor.enqueue_kol_buy("bsc", BASE, symbol="NEW"))
            self.assertEqual(monitor.poll_once(), [])
            monitor.close()


class AlertFormatTests(unittest.TestCase):
    def _capture(self, context):
        with patch.object(server, "launch_desktop_alert", side_effect=lambda payload: payload):
            return server.send_quote_pool_desktop_alert(context)

    def test_new_quote_title_and_body(self):
        payload = self._capture(
            {
                "kind": "new-quote", "chain": "robinhood",
                "pool": "0x" + "b" * 40, "poolName": "CLOUD / ANTHROPIC",
                "dex": "uniswap v3", "quoteAddress": "0x" + "c" * 40,
                "quoteSymbol": "ANTHROPIC", "baseAddress": "0x" + "d" * 40,
                "baseSymbol": "CLOUD", "liquidityUsd": 8249.0,
                "createdAt": int(time.time() * 1000) - 120000, "verified": True,
            }
        )
        self.assertEqual(payload["kind"], "新报价代币")
        self.assertIn("ANTHROPIC", payload["title"])
        self.assertIn("$8,249", payload["title"])
        self.assertIn("首池 CLOUD / ANTHROPIC", payload["body"])
        self.assertIn("Robinhood", payload["body"])
        self.assertEqual(payload["queuePriority"], 110)
        self.assertLessEqual(len(payload["title"]), 92)
        self.assertLessEqual(len(payload["body"]), 180)
        self.assertLessEqual(len(payload["priority"]), 18)

    def test_unverified_is_labelled(self):
        payload = self._capture(
            {
                "kind": "new-quote", "chain": "bsc", "quoteSymbol": "ANTB",
                "quoteAddress": "0x" + "c" * 40, "baseSymbol": "ANT",
                "liquidityUsd": 32000.0, "verified": False,
                "createdAt": int(time.time() * 1000) - 60000,
            }
        )
        self.assertIn("历史未核实", payload["body"])

    def test_kol_detected_card_says_who_found_it(self):
        """聪明钱反查出来的那条：**没有池子数据**，措辞不能假装有。"""
        payload = self._capture(
            {
                "kind": "new-quote", "chain": "bsc", "via": "kol",
                "quoteSymbol": "wXIAOx", "quoteAddress": WXIAOX,
                "baseSymbol": "米兔", "baseAddress": MITU,
                "poolName": "米兔 / wXIAOx", "liquidityUsd": 0.0,
                "createdAt": 0, "verified": True, "tradfi": "股票代币",
                "kolWallet": "antiposition", "kolUsd": 467.4,
            }
        )
        self.assertEqual(payload["kind"], "新报价代币")
        self.assertIn("wXIAOx", payload["title"])
        self.assertIn("米兔", payload["title"])
        self.assertIn("股票代币当计价", payload["body"])
        self.assertIn("antiposition", payload["body"])
        self.assertIn("$467", payload["body"])
        # 绝不能出现「流动性 $0」/「尚未注入」这种把「没收录」说成「池子是空的」的话。
        self.assertNotIn("流动性 $0", payload["body"])
        self.assertNotIn("尚未注入", payload["body"])
        self.assertNotIn("首池", payload["body"])
        self.assertEqual(payload["priority"], "股票代币作计价")
        self.assertLessEqual(len(payload["body"]), 180)
        self.assertLessEqual(len(payload["priority"]), 18)

    def test_new_pool_title_uses_pair(self):
        payload = self._capture(
            {
                "kind": "new-pool", "chain": "bsc", "pool": "0x" + "e" * 40,
                "poolName": "ZEC / ANTB", "quoteSymbol": "ANTB", "baseSymbol": "ZEC",
                "quoteAddress": "0x" + "c" * 40, "baseAddress": "0x" + "f" * 40,
                "liquidityUsd": 24500.0, "pairIndex": 2, "verified": True,
                "createdAt": int(time.time() * 1000) - 300000,
            }
        )
        self.assertEqual(payload["kind"], "新配对池")
        self.assertIn("ZEC/ANTB", payload["title"])
        self.assertIn("第 2 个配对池", payload["body"])
        self.assertEqual(payload["queuePriority"], 110)

    def test_disabled_switch_skips(self):
        original = server.QUOTE_TOKENS.alerts_enabled()
        try:
            server.QUOTE_TOKENS.set_alerts_enabled(False)
            result = server.send_quote_pool_desktop_alert(
                {"kind": "new-pool", "chain": "bsc", "quoteSymbol": "X", "baseSymbol": "Y"}
            )
            self.assertTrue(result.get("skipped"))
        finally:
            server.QUOTE_TOKENS.set_alerts_enabled(original)


if __name__ == "__main__":
    unittest.main()
