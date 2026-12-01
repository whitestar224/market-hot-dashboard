"""链上「新报价代币 / 新配对底池」监控（用户 2026-11-30）。

需求原话是：「有没有办法监控到链上的新增底池，比如今天新增了一个腾讯股票代币底池」，
随后澄清了一次：「我说的是新的底池，不是新的币，也就是**之前就没出现过的一个可以用来
做配对的底池报价代币**」。所以这条线盯的不是「又发了个币」，而是：

* **新报价代币（quote token）** —— 某个代币第一次出现在交易对的**计价侧**。比如
  Robinhood 上新出现的 `CLOUD/ANTHROPIC`，`ANTHROPIC` 之前从没被当成计价资产用过，
  这一对就是「新报价池」；又比如 BSC 上的 `ANT/ANTB`，`ANTB` 是新的计价侧。
* **已有报价代币的配对底池** —— `ANTB` 已经被当成计价资产了，之后 `XXX/ANTB` 每开一个
  新池，说明有人在这个计价单位下上新标的。

为什么这条线有价值：新报价代币通常是**某一个题材被验收之后**才出现的 —— 有人先做出
`XXX`，别人觉得它够格当计价单位，才会拿它去配一堆新币。它比「新币」信号更稀缺
（BSC 每小时 228 个新池，其中计价侧是主流资产 BNB/WBNB/USDT 的占九成以上）。

## 数据源：GeckoTerminal ``/networks/{net}/new_pools``

* 免费、无 key、多条链覆盖 —— 实测 `bsc` / `solana` / `robinhood` / `elysium`
  各回 20 个池子，最新池子建池时间是「8 秒前」，`pool_created_at` 精确到秒；
* `attributes.reserve_in_usd` 直接给流动性快照，省掉第二轮请求；
* 计价侧地址在 `relationships.quote_token.data.id`，但**默认响应里没有**，必须显式
  `include=base_token,quote_token,dex` 才能拿到 symbol / name。

## 为什么不去自己扫 factory 的 PairCreated

试过，不可行：BSC 公共 RPC 对不带 address 的 `eth_getLogs` 连 200 个区块都回
`-32005 limit exceeded`（200 / 500 / 1000 / 2000 全失败），Base 官方 RPC 直接 403。
这条路要自建节点或者买付费 RPC，不值当。

## 三层闸：什么叫「真·新报价代币」

1. **主流计价资产白名单直接放过**（:data:`MAINSTREAM_QUOTE_TOKENS`）—— BNB / WBNB /
   USDT / WSOL / USDC / WETH / USDG / HYPE。这些天天都在配对，报出来就是刷屏。
2. **本地 ``quote_tokens`` 表里没有这个合约地址** —— 按**合约地址**判，绝不按 symbol
   （SOL 上 `ANTHROPIC` 有好几个仿盘，symbol 一模一样）。
3. **建池时间在窗口内**（:data:`QUOTE_TOKEN_NEW_WINDOW_SECONDS`，默认 24 小时）——
   先看观察到的这个池子本身；再反查 `／tokens/{addr}/pools` 确认它作为**计价侧**的
   最早建池时间也在窗口内。反查拿不到就退化成「按本地库判定」并标记 `verified=False`
   （诚实标注，不假装核实过）。

## 全量入库 + 少量弹窗

BSC 实测 ≈228 池/小时，其中流动性中位数只有 $2,575、≥$5k 占 22%、≥$50k 占 5%。
所以全部落库（`quote_tokens` + `quote_pools` 两张表，在 `.runtime-cache` 下独立的
sqlite，不碰主库、不用 `AUTH_DB_LOCK`），只有少数强信号弹窗：

* 新报价代币**首次出现** → 一条（要求池子已有流动性）；
* 「已有计价单位又开了个新配对池」默认**不报**（:data:`QUOTE_POOL_ALERTS`）；
* 每小时总量上限 :data:`QUOTE_MAX_PER_HOUR`，超出的只入库不弹。

## 429 是常态

GeckoTerminal 免费档大约 30 次/分钟，实测连着打四个链就会吃 429（`error_code: 429`），
而且**是按链算的**（bsc/robinhood 连打十次都 200，elysium 三十六秒里第二次就 429）。
所以：请求之间用 :class:`_Throttle` 强制间隔；吃 429 的链自己退避
:data:`QUOTE_BACKOFF_SECONDS`，不连坐其他链；每轮轮转起点，保证每条链机会均等。
抓取失败**不许伪装成空榜** —— 失败只记 :attr:`QuoteTokenMonitor.last_error`，
本轮该链不判定，下一轮重来。

GMGN 那条线同理：429 时整体退避 :data:`GMGN_BACKOFF_SECONDS`，期间返回 ``unavailable``，
判定侧一律 ``pending``（不弹也不落库），恢复后自动继续。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import requests

#: GeckoTerminal 的 network id 与项目内部链代号**恰好一致**，所以不需要换算表；
#: 留着这个字典是为了以后哪条链要改名时有个显式的对齐点。
GT_NETWORKS: dict[str, str] = {
    "bsc": "bsc",
    "solana": "solana",
    "robinhood": "robinhood",
    "elysium": "elysium",
}

#: 盯这几条链（用户 2026-11-30 点名 BSC/SOL/ROBINHOOD/ELYSIUM）。
#:
#: 2026-12-01 一度把 Solana 摘掉（GT 的「计价侧」在 pump.fun 上全是噪声），当晚按用户
#: 要求加回来 —— 但**必须先过 GMGN 的 pair 闸**（:data:`GMGN_TOKEN_INFO`）：GT 说某池
#: 的计价侧是 A 不算数，要 GMGN 说「这个标的币的交易对就是 A」才算。
QUOTE_TOKEN_CHAINS: tuple[str, ...] = tuple(
    part.strip().lower()
    for part in str(
        os.getenv("QUOTE_TOKEN_CHAINS", "bsc,solana,robinhood,elysium") or ""
    ).split(",")
    if part.strip()
) or ("bsc", "solana", "robinhood", "elysium")

CHAIN_LABELS: dict[str, str] = {
    "bsc": "BSC",
    "solana": "Solana",
    "robinhood": "Robinhood",
    "elysium": "Elysium",
}

GT_API = "https://api.geckoterminal.com/api/v2"
GT_HEADERS = {
    "Accept": "application/vnd.api+json;version=20230203",
    # 不带浏览器 UA 时偶发被挡；带上是零成本的保险。
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}

#: GMGN 的 token/info：用户 2026-12-01 明确要求「用 GMGN 的 pair」。
#:
#: 为什么必须多这一道：GT 的 `relationships.quote_token` 只说明「这个池子里谁在计价侧」，
#: 而 pump.fun / fourmeme 允许任意两个币开池，所以 GT 上「出现在计价侧」几乎没有信号量
#: （`Orange` 上线 12 分钟就有 8 个 `X/Orange` 池）。GMGN 的
#: ``data.pool.quote_address`` / ``quote_symbol`` 才是卡面那个 badge 的口径。
#:
#: 实测（2026-12-01）：
#: * `马嘉祺` → ``quote_symbol=MINIMAXB``（与用户截图一致）；
#: * `MINIMAXB` 自己 → ``quote_symbol=USDT``；
#: * `Orange` 自己 → ``quote_symbol=SOL``，但 `CLIPPY` → ``quote_symbol=Orange``
#:   （也就是说 CLIPPY 这张卡上的 badge 就是 Orange）。
GMGN_TOKEN_INFO = "https://openapi.gmgn.ai/v1/token/info"
#: GMGN 的公开只读 key（项目里 `gmgn_agentic` 一直用的同一个），env 可覆盖。
GMGN_API_KEY = str(os.getenv("GMGN_API_KEY", "gmgn_basesolbscethmonadtron") or "")
GMGN_CHAINS: dict[str, str] = {
    "bsc": "bsc",
    "solana": "sol",
    "robinhood": "robinhood",
    "elysium": "elysium",
}
#: 「标的币的主对报价是谁」的缓存（秒）。同一个标的币会连着出现在好几轮里。
GMGN_PAIR_CACHE_SECONDS = max(60.0, float(
    os.getenv("GMGN_PAIR_CACHE_SECONDS", "600") or 600
))
#: GMGN 吃到 429 之后整体退避（秒）。
GMGN_BACKOFF_SECONDS = max(10.0, float(
    os.getenv("GMGN_BACKOFF_SECONDS", "90") or 90
))

#: 原生币在 GeckoTerminal 里用全零地址或全 e 地址表示（Robinhood 两种都出现过）。
NATIVE_PSEUDO = "0x0000000000000000000000000000000000000000"
NATIVE_PSEUDO_E = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"

#: 主流计价资产白名单。**地址全部实测取自 GT 的 `new_pools` 响应**，不是猜的：
#: 一次 20 池的分布是 BSC 13×BNB + 5×WBNB + 2×USDT、Solana 20×SOL、
#: Robinhood 10×native WETH + 7×`0x0bd7d308…` + 2×USDG + 1×`0xeeee…`、Elysium 19×HYPE
#: + 1×WHYPE。命中即「不是新报价代币」，只入库不弹。
MAINSTREAM_QUOTE_TOKENS: dict[str, dict[str, str]] = {
    "bsc": {
        NATIVE_PSEUDO: "BNB",
        "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c": "WBNB",
        "0x55d398326f99059ff775485246999027b3197955": "USDT",
        "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d": "USDC",
        "0xe9e7cea3dedca5984780bafc599bd69add087d56": "BUSD",
        "0xc5f0f7b66764f6ec8c8dff7ba683102295e16409": "FDUSD",
    },
    "solana": {
        "So11111111111111111111111111111111111111112": "SOL",
        "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
        "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT",
    },
    "robinhood": {
        NATIVE_PSEUDO: "ETH",
        NATIVE_PSEUDO_E: "ETH",
        "0x0bd7d308f8e1639fab988df18a8011f41eacad73": "WETH",
        "0x5fc5360d0400a0fd4f2af552add042d716f1d168": "USDG",
    },
    "elysium": {
        NATIVE_PSEUDO: "HYPE",
        "0xba876237b0f021a6c6d852d6c26e107997cc5e81": "WHYPE",
    },
}

#: 轮询间隔（秒）。实测 BSC 每分钟约 3.8 个新池，而一页 20 个池子覆盖约 5 分钟 ——
#: 60 秒一轮、BSC 取 2 页，覆盖率绰绰有余。
QUOTE_TOKEN_POLL_SECONDS = max(30.0, float(
    os.getenv("QUOTE_TOKEN_POLL_SECONDS", "60") or 60
))

#: 每轮每链取几页（一页 20 个池子）。BSC 出池最快（实测 ≈228 池/小时 ≈ 3.8 个/分钟），
#: 一页 20 个池子覆盖约 5 分钟，60 秒一轮足够追上。**默认只取 1 页**：多取一页就多一次
#: 请求，而 GT 免费档的漏桶比文档写的更紧（实测连打四次就可能 429）。
QUOTE_TOKEN_PAGES: dict[str, int] = {
    "bsc": max(1, min(5, int(os.getenv("QUOTE_TOKEN_PAGES_BSC", "1") or 1))),
    "solana": max(1, min(5, int(os.getenv("QUOTE_TOKEN_PAGES_SOLANA", "1") or 1))),
    "robinhood": max(1, min(5, int(os.getenv("QUOTE_TOKEN_PAGES_ROBINHOOD", "1") or 1))),
    "elysium": max(1, min(5, int(os.getenv("QUOTE_TOKEN_PAGES_ELYSIUM", "1") or 1))),
}

#: 「新报价代币」的判定窗口（秒）。它作为计价侧的最早建池时间要落在这个窗口内。
QUOTE_TOKEN_NEW_WINDOW_SECONDS = max(3600.0, float(
    os.getenv("QUOTE_TOKEN_NEW_WINDOW_SECONDS", str(24 * 3600)) or 24 * 3600
))

#: 新报价代币第一次弹窗要求的最小建池流动性（USD）。$0 池子说明还没加流动性，
#: 拿它做配对没有意义 —— 只入库（用户 2026-11-30 批准的口径）。
QUOTE_TOKEN_MIN_LIQUIDITY_USD = max(0.0, float(
    os.getenv("QUOTE_TOKEN_MIN_LIQUIDITY_USD", "200") or 200
))

#: 每个报价代币「前 N 个配对池各报一条」的 N（**只在配对池弹窗打开时才生效**）。
QUOTE_POOL_ALERT_FIRST_N = max(0, int(os.getenv("QUOTE_POOL_ALERT_FIRST_N", "3") or 3))

#: 「已有报价代币又开了一个新配对池」要不要弹。**默认关**。
#:
#: 用户 2026-12-01 第三次重申：「我要的不是配对池新币，说了多少遍，我要的是报价代币，
#: 比如这里的 PUMP，但是 PUMP 已经出现过很久了」。也就是说唯一值得打扰的是
#: **「某个币第一次被当成计价单位」**这一件事；`XXX/PUMP` 这种「老计价单位 + 新标的」
#: 每天都在发生，报出来就是他明确不要的东西。
#: 数据仍然照常入库（``quote_pools`` 表里能看到），想看时把
#: ``QUOTE_POOL_ALERTS=1`` 打开即可，不用改代码。
QUOTE_POOL_ALERTS = str(os.getenv("QUOTE_POOL_ALERTS", "0") or "0").strip().lower() in {
    "1", "true", "yes", "on",
}

#: 前 N 个配对池的流动性下限（USD）。
QUOTE_POOL_MIN_LIQUIDITY_USD = max(0.0, float(
    os.getenv("QUOTE_POOL_MIN_LIQUIDITY_USD", "500") or 500
))

#: 第 N+1 个起只报建池流动性 ≥ 这个数的池子。
QUOTE_POOL_BIG_LIQUIDITY_USD = max(0.0, float(
    os.getenv("QUOTE_POOL_BIG_LIQUIDITY_USD", "20000") or 20000
))

#: 池子建了这么久还没报就不报了（秒）。重启、补数据、GT 一次回一堆历史池时防炸。
QUOTE_POOL_MAX_AGE_SECONDS = max(600.0, float(
    os.getenv("QUOTE_POOL_MAX_AGE_SECONDS", str(6 * 3600)) or 6 * 3600
))

#: 报价币**自己**最多能有多老（秒）。用 GMGN 的 ``creation_timestamp`` 判：
#: 一个半个月前就在当计价单位的币（`ANTB` 那种）不该再被当成「新报价代币」报一次。
#: 默认 30 天 —— 比「池子 24 小时窗口」宽松得多，因为用户真正在意的是「这个计价单位
#: 是不是刚崭露头角」，而不是「它是不是今天才发币」。
QUOTE_TOKEN_MAX_AGE_SECONDS = max(3600.0, float(
    os.getenv("QUOTE_TOKEN_MAX_AGE_SECONDS", str(30 * 86400)) or 30 * 86400
))

#: 每小时最多弹几条（安全阀）。超出的只入库。
QUOTE_MAX_PER_HOUR = max(1, int(os.getenv("QUOTE_MAX_PER_HOUR", "12") or 12))

#: 两次 GT 请求之间的最小间隔（秒）。免费档文档说 30 次/分钟，但**实测更紧**：
#: 连续四次请求（4 条链各一页）就可能吃 429，所以按 4 秒一次（≈15 次/分钟）走，
#: 一个 60 秒周期只花 4~7 次请求，留足余量。
QUOTE_REQUEST_INTERVAL_SECONDS = max(0.5, float(
    os.getenv("QUOTE_REQUEST_INTERVAL_SECONDS", "4.0") or 4.0
))

#: 某条链吃到 429 之后，它自己退避这么久（秒）。**只影响这一条链** ——
#: 实测限流是按链算的，elysium 的配额明显比 bsc 紧，别让它把 bsc 一起拖慢。
QUOTE_BACKOFF_SECONDS = max(10.0, float(
    os.getenv("QUOTE_BACKOFF_SECONDS", "120") or 120
))

#: 本地库保留多久的配对池记录（秒）。只是清理，不影响判定。
QUOTE_POOL_RETENTION_SECONDS = max(86400.0, float(
    os.getenv("QUOTE_POOL_RETENTION_SECONDS", str(14 * 86400)) or 14 * 86400
))

#: 「聪明钱买入 → 反查它的计价侧」这一路的开关。默认开。
#:
#: 为什么需要它（2026-12-02 用户报的漏）：BSC 上的 `米兔` 用 `wXIAOx`（小米股票
#: 代币）当计价，池子开在 **`geniusfun`** 这个 launchpad 上 —— GeckoTerminal 的
#: `/networks/bsc/dexes/geniusfun` 直接 **404**（GT 根本不索引它），GMGN 战壕榜的
#: 45 条里也没有。上游两条新池源都不收录，`new_pools` 里永远看不到这个池子。
#:
#: 但我们**本来就看得到 KOL 的买单** —— 由一笔买单反查它所在池子的报价侧，等于
#: 绕开「上游必须先收录这个 dex」这个前提。这是唯一能覆盖新 launchpad 的路子。
QUOTE_KOL_DETECT = str(os.getenv("QUOTE_KOL_DETECT", "1") or "1").strip().lower() in {
    "1", "true", "yes", "on",
}

#: 待反查的买单最多排这么多（超了丢最旧的）。一轮只处理几条 —— GMGN 有缓存，
#: 但别让一笔热币的几十条买单在一轮里连打几十次。
QUOTE_KOL_QUEUE_MAX = max(1, int(os.getenv("QUOTE_KOL_QUEUE_MAX", "200") or 200))
QUOTE_KOL_DRAIN_PER_CYCLE = max(1, int(os.getenv("QUOTE_KOL_DRAIN_PER_CYCLE", "6") or 6))

#: 同一笔（链, 标的）最多问几轮。GMGN 429 时留着，别一次失败就永久放弃。
QUOTE_KOL_MAX_ATTEMPTS = max(1, int(os.getenv("QUOTE_KOL_MAX_ATTEMPTS", "3") or 3))


def tradfi_quote_label(chain: Any, address: Any, symbol: Any) -> str:
    """报价币是不是「代币化股票 / ETF」。命中返回展示标签，否则 ""。

    复用 `market_maker_monitor.looks_like_tokenized_equity` —— 那套判据是 2026-11-16
    为「做市商新标的」定下的（Solana mint ``Xs`` 前缀 + 符号 ``…X`` 形状），
    同一份事实不该有两套写法。这里**懒导入**：两个 monitor 模块互相不 import，
    免得以后谁先加载谁就炸。

    **为什么单独抽出来**：`QUOTE_TOKEN_MAX_AGE_SECONDS`（报价币自己 ≤30 天）挡的是
    「半个月前就在当计价的老 meme」，而「老股票代币第一次被拿来当计价」恰恰是最强的
    信号 —— 2026-12-02 的 `wXIAOx` 建币 123 天，就是被那道闸误杀成 legacy 的。
    """
    try:
        from app.monitors.market_maker_monitor import looks_like_tokenized_equity
    except Exception:  # pragma: no cover - 只在模块循环导入时才会走到
        return ""
    try:
        if looks_like_tokenized_equity(chain, address, symbol):
            return "股票代币"
    except Exception:
        return ""
    return ""


def _now_ms() -> int:
    return int(time.time() * 1000)


def _text(value: Any, limit: int = 120) -> str:
    return str(value or "").strip()[:limit]


def _safe_float(value: Any) -> float | None:
    try:
        parsed = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed == parsed and parsed not in (float("inf"), float("-inf")) else None


def _timestamp_ms(value: Any) -> int:
    """GT 给的是 ISO8601（``2026-11-30T12:00:00Z``），也兼容秒/毫秒时间戳。"""
    parsed = _safe_float(value)
    if parsed is not None:
        return int(parsed * 1000) if parsed < 10_000_000_000 else int(parsed)
    text = str(value or "").strip()
    if not text:
        return 0
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


_EVM_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
_SOL_ADDRESS = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def quote_identity(chain: Any, address: Any) -> str:
    """报价代币的身份：EVM 一律小写，**Solana base58 原样**（小写就是另一个 mint）。

    返回 "" 表示这个地址没法当身份用（格式不认识），调用方应当跳过该行。
    """
    text = _text(address, 120)
    if not text:
        return ""
    chain_key = _text(chain, 20).strip().lower()
    if text.lower().startswith("0x"):
        return text.lower() if _EVM_ADDRESS.match(text) else ""
    if chain_key == "solana" and _SOL_ADDRESS.match(text):
        return text
    return ""


def mainstream_quote_label(chain: Any, address: Any) -> str:
    """命中主流计价资产白名单时返回展示名（``WBNB`` / ``USDG`` …），否则 ""。"""
    identity = quote_identity(chain, address)
    if not identity:
        return ""
    table = MAINSTREAM_QUOTE_TOKENS.get(_text(chain, 20).strip().lower()) or {}
    return table.get(identity, "")


def _token_address_from_id(raw_id: Any, chain: str) -> str:
    """GT 的 token id 形如 ``bsc_0xbb4c…`` / ``solana_So111…``，前缀要剥掉。"""
    text = _text(raw_id, 120)
    prefix = f"{_text(chain, 20).strip().lower()}_"
    if prefix and text.lower().startswith(prefix):
        text = text[len(prefix):]
    return quote_identity(chain, text)


def _dex_label(attributes: Mapping[str, Any], relationships: Mapping[str, Any], chain: str) -> str:
    """DEX 展示名：优先 ``attributes.dex_id``，其次 ``relationships.dex.data.id``。"""
    raw = _text(attributes.get("dex_id"), 60)
    if not raw:
        relation = relationships.get("dex") if isinstance(relationships.get("dex"), Mapping) else {}
        data = relation.get("data") if isinstance(relation.get("data"), Mapping) else {}
        raw = _text(data.get("id"), 60)
    prefix = f"{chain}_"
    if raw.lower().startswith(prefix.lower()):
        raw = raw[len(prefix):]
    return raw.replace("-", " ").replace("_", " ").strip()[:40]


def normalize_new_pool_rows(
    payload: Any,
    chain: Any,
    *,
    observed_at: int | None = None,
) -> list[dict[str, Any]]:
    """把 GT 的一页 ``new_pools`` 归一化成「池子 + 计价侧 + 标的侧」的扁平事实。

    只保留能确认真实身份的池子（池地址与计价侧地址都过校验）。返回的每一行都是
    **不可变事实**：调用方只读、不修改。
    """
    chain_key = _text(chain, 20).strip().lower()
    if chain_key not in GT_NETWORKS:
        return []
    observed = int(observed_at or _now_ms())
    included_rows = payload.get("included") if isinstance(payload, Mapping) else []
    included = {
        str(row.get("id")): row
        for row in (included_rows if isinstance(included_rows, list) else [])
        if isinstance(row, Mapping) and row.get("id")
    }
    data_rows = payload.get("data") if isinstance(payload, Mapping) else []
    rows: list[dict[str, Any]] = []
    for item in data_rows if isinstance(data_rows, list) else []:
        if not isinstance(item, Mapping):
            continue
        attributes = item.get("attributes") if isinstance(item.get("attributes"), Mapping) else {}
        relationships = item.get("relationships") if isinstance(item.get("relationships"), Mapping) else {}

        def side(name: str) -> dict[str, str]:
            relation = relationships.get(name) if isinstance(relationships.get(name), Mapping) else {}
            data = relation.get("data") if isinstance(relation.get("data"), Mapping) else {}
            token_id = _text(data.get("id"), 120)
            token_row = included.get(token_id) if isinstance(included.get(token_id), Mapping) else {}
            token_attr = token_row.get("attributes") if isinstance(token_row.get("attributes"), Mapping) else {}
            address = _token_address_from_id(token_id, chain_key)
            symbol = _text(token_attr.get("symbol"), 40).upper()
            display = _text(token_attr.get("name"), 120)
            if not symbol:
                # 铸币常常没 name/symbol，退回池名的一侧（``XXX / YYY``）。
                parts = [part.strip() for part in _text(attributes.get("name"), 120).split("/")]
                position = 0 if name == "base_token" else 1
                symbol = _text(parts[position] if len(parts) > position else "", 40).upper()
            return {"address": address, "symbol": symbol, "name": display or symbol}

        pool_address = quote_identity(chain_key, attributes.get("address"))
        if not pool_address:
            continue
        base = side("base_token")
        quote = side("quote_token")
        if not quote["address"]:
            continue
        liquidity = _safe_float(attributes.get("reserve_in_usd")) or 0.0
        rows.append(
            {
                "chain": chain_key,
                "pool": pool_address,
                "poolName": _text(attributes.get("name"), 120) or f"{base['symbol']}/{quote['symbol']}",
                "dex": _dex_label(attributes, relationships, chain_key),
                "createdAt": _timestamp_ms(attributes.get("pool_created_at")),
                "liquidityUsd": liquidity,
                "base": base,
                "quote": quote,
                "observedAt": observed,
            }
        )
    return rows


class _Throttle:
    """请求间隔 + 429 退避。

    **独立的一把锁**，绝不和别的监控共用（项目铁律：锁序不可倒挂）。取不到就等，
    因为这里等的只是自己这条线，不牵动 HTTP 线程。
    """

    def __init__(self, interval: float) -> None:
        self.interval = max(0.0, float(interval))
        self.lock = threading.Lock()
        self.next_at = 0.0
        self.penalized_until = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            start = max(self.next_at, self.penalized_until)
            delay = start - now
            self.next_at = max(now, start) + self.interval
        if delay > 0:
            time.sleep(min(delay, 120.0))

    def penalize(self, seconds: float) -> None:
        with self.lock:
            self.penalized_until = max(self.penalized_until, time.monotonic() + max(0.0, seconds))


class _RateLimited(RuntimeError):
    """上游回 429。单独一类，调用方要区别对待（退避 + 熔断反查）。"""


class QuoteTokenStore:
    """独立的 sqlite：``quote_tokens``（报价代币）+ ``quote_pools``（配对底池）。

    **不碰主库** ``xingyunshe_auth.db`` —— 省掉 ``AUTH_DB_LOCK`` 那套锁序纪律，
    也避免和 12 路行情抓取抢锁。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS quote_tokens (
                    chain                   TEXT NOT NULL,
                    address                 TEXT NOT NULL,
                    symbol                  TEXT NOT NULL DEFAULT '',
                    name                    TEXT NOT NULL DEFAULT '',
                    first_pool              TEXT NOT NULL DEFAULT '',
                    first_pool_name         TEXT NOT NULL DEFAULT '',
                    first_dex               TEXT NOT NULL DEFAULT '',
                    first_pool_created_at   INTEGER NOT NULL DEFAULT 0,
                    first_liquidity_usd     REAL NOT NULL DEFAULT 0,
                    first_seen_at           INTEGER NOT NULL DEFAULT 0,
                    status                  TEXT NOT NULL DEFAULT 'new',
                    verified                INTEGER NOT NULL DEFAULT 0,
                    alerted_at              INTEGER NOT NULL DEFAULT 0,
                    pool_count              INTEGER NOT NULL DEFAULT 0,
                    alerted_pools           INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (chain, address)
                );
                CREATE TABLE IF NOT EXISTS quote_pools (
                    chain           TEXT NOT NULL,
                    pool            TEXT NOT NULL,
                    pool_name       TEXT NOT NULL DEFAULT '',
                    dex             TEXT NOT NULL DEFAULT '',
                    quote_address   TEXT NOT NULL DEFAULT '',
                    quote_symbol    TEXT NOT NULL DEFAULT '',
                    base_address    TEXT NOT NULL DEFAULT '',
                    base_symbol     TEXT NOT NULL DEFAULT '',
                    liquidity_usd   REAL NOT NULL DEFAULT 0,
                    created_at      INTEGER NOT NULL DEFAULT 0,
                    seen_at         INTEGER NOT NULL DEFAULT 0,
                    alerted_at      INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (chain, pool)
                );
                CREATE INDEX IF NOT EXISTS idx_quote_pools_quote
                    ON quote_pools(chain, quote_address, created_at);
                CREATE INDEX IF NOT EXISTS idx_quote_pools_alert
                    ON quote_pools(alerted_at);
                CREATE TABLE IF NOT EXISTS settings (
                    key     TEXT PRIMARY KEY,
                    value   TEXT NOT NULL DEFAULT ''
                );
                """
            )
            self.conn.commit()

    # -- 设置 ----------------------------------------------------------
    def setting(self, key: str, default: str = "") -> str:
        with self.lock:
            row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
            self.conn.commit()

    # -- 报价代币 ------------------------------------------------------
    def quote_row(self, chain: str, address: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.conn.execute(
                "SELECT * FROM quote_tokens WHERE chain = ? AND address = ?",
                (chain, address),
            ).fetchone()
        return dict(row) if row else None

    def upsert_quote(
        self,
        row: Mapping[str, Any],
        *,
        status: str,
        verified: bool,
        alerted_at: int = 0,
    ) -> None:
        """登记一个报价代币。已存在时**只补可更新的字段**，不覆盖首次事实。"""
        quote = row.get("quote") if isinstance(row.get("quote"), Mapping) else {}
        with self.lock:
            self.conn.execute(
                """
                INSERT INTO quote_tokens (
                    chain, address, symbol, name, first_pool, first_pool_name, first_dex,
                    first_pool_created_at, first_liquidity_usd, first_seen_at,
                    status, verified, alerted_at, pool_count, alerted_pools
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(chain, address) DO UPDATE SET
                    symbol = CASE WHEN quote_tokens.symbol = '' THEN excluded.symbol
                                  ELSE quote_tokens.symbol END,
                    name = CASE WHEN quote_tokens.name = '' THEN excluded.name
                                ELSE quote_tokens.name END,
                    pool_count = quote_tokens.pool_count + 1
                """,
                (
                    _text(row.get("chain"), 20),
                    _text(quote.get("address"), 120),
                    _text(quote.get("symbol"), 40),
                    _text(quote.get("name"), 120),
                    _text(row.get("pool"), 120),
                    _text(row.get("poolName"), 120),
                    _text(row.get("dex"), 40),
                    int(row.get("createdAt") or 0),
                    float(row.get("liquidityUsd") or 0.0),
                    int(row.get("observedAt") or _now_ms()),
                    status,
                    1 if verified else 0,
                    int(alerted_at or 0),
                    1 if alerted_at else 0,
                ),
            )
            self.conn.commit()

    def bump_quote_pool(self, chain: str, address: str) -> None:
        with self.lock:
            self.conn.execute(
                "UPDATE quote_tokens SET pool_count = pool_count + 1 "
                "WHERE chain = ? AND address = ?",
                (chain, address),
            )
            self.conn.commit()

    def mark_quote_alerted(self, chain: str, address: str, when_ms: int) -> None:
        with self.lock:
            self.conn.execute(
                "UPDATE quote_tokens SET alerted_at = ?, alerted_pools = alerted_pools + 1 "
                "WHERE chain = ? AND address = ?",
                (int(when_ms), chain, address),
            )
            self.conn.commit()

    def set_quote_status(self, chain: str, address: str, status: str, *, verified: bool) -> None:
        """改判定结论。只用于 ``pending``（反查没做成）后来被核实成 new / legacy。"""
        with self.lock:
            self.conn.execute(
                "UPDATE quote_tokens SET status = ?, verified = ? WHERE chain = ? AND address = ?",
                (_text(status, 20), 1 if verified else 0, chain, address),
            )
            self.conn.commit()

    def count_alerted_pools(self, chain: str, address: str) -> int:
        with self.lock:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM quote_pools "
                "WHERE chain = ? AND quote_address = ? AND alerted_at > 0",
                (chain, address),
            ).fetchone()
        return int(row["n"]) if row else 0

    def list_quotes(self, *, chain: str = "", limit: int = 60) -> list[dict[str, Any]]:
        sql = "SELECT * FROM quote_tokens"
        params: list[Any] = []
        if chain:
            sql += " WHERE chain = ?"
            params.append(chain)
        sql += " ORDER BY first_seen_at DESC LIMIT ?"
        params.append(max(1, min(500, int(limit))))
        with self.lock:
            rows = self.conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    # -- 配对底池 ------------------------------------------------------
    def insert_pool(self, row: Mapping[str, Any], *, alerted_at: int = 0) -> bool:
        """插一条池子记录。返回 True 表示**这次是新插入**（之前没见过）。"""
        base = row.get("base") if isinstance(row.get("base"), Mapping) else {}
        quote = row.get("quote") if isinstance(row.get("quote"), Mapping) else {}
        with self.lock:
            cursor = self.conn.execute(
                """
                INSERT OR IGNORE INTO quote_pools (
                    chain, pool, pool_name, dex, quote_address, quote_symbol,
                    base_address, base_symbol, liquidity_usd, created_at, seen_at, alerted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _text(row.get("chain"), 20),
                    _text(row.get("pool"), 120),
                    _text(row.get("poolName"), 120),
                    _text(row.get("dex"), 40),
                    _text(quote.get("address"), 120),
                    _text(quote.get("symbol"), 40),
                    _text(base.get("address"), 120),
                    _text(base.get("symbol"), 40),
                    float(row.get("liquidityUsd") or 0.0),
                    int(row.get("createdAt") or 0),
                    int(row.get("observedAt") or _now_ms()),
                    int(alerted_at or 0),
                ),
            )
            self.conn.commit()
        return bool(cursor.rowcount)

    def seen_pool(self, chain: str, pool: str) -> bool:
        with self.lock:
            row = self.conn.execute(
                "SELECT 1 FROM quote_pools WHERE chain = ? AND pool = ?", (chain, pool)
            ).fetchone()
        return bool(row)

    def popped_since(self, since_ms: int) -> int:
        with self.lock:
            row = self.conn.execute(
                "SELECT COUNT(*) AS n FROM quote_pools WHERE alerted_at >= ?", (int(since_ms),)
            ).fetchone()
        return int(row["n"]) if row else 0

    def recent_pools(self, *, limit: int = 40) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM quote_pools ORDER BY seen_at DESC LIMIT ?",
                (max(1, min(500, int(limit))),),
            ).fetchall()
        return [dict(row) for row in rows]

    def prune(self, before_ms: int) -> int:
        with self.lock:
            cursor = self.conn.execute(
                "DELETE FROM quote_pools WHERE created_at > 0 AND created_at < ? AND alerted_at = 0",
                (int(before_ms),),
            )
            self.conn.commit()
        return int(cursor.rowcount or 0)

    def close(self) -> None:
        with self.lock:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass


def _pick_url(value: Any) -> str:
    """GT 的 ``links.next`` 有时是相对路径。"""
    text = _text(value, 300)
    if not text:
        return ""
    if text.startswith("http"):
        return text
    return f"https://api.geckoterminal.com{text}" if text.startswith("/") else ""


class QuoteTokenMonitor:
    """轮询各链的新池，发现「新报价代币」就回调（排版在 ``server.py``）。"""

    def __init__(
        self,
        path: str | Path,
        *,
        chains: Iterable[str] | None = None,
        fetcher: Callable[[str], list[dict[str, Any]]] | None = None,
        pair_lookup: Callable[[str, str], tuple[str, str, str, int]] | None = None,
        session: Any = None,
    ) -> None:
        self.store = QuoteTokenStore(path)
        self.chains: tuple[str, ...] = tuple(chains or QUOTE_TOKEN_CHAINS)
        # ``fetcher`` / ``pair_lookup`` 只给测试注入；生产走真实请求。
        self.fetcher = fetcher
        self.pair_resolver = pair_lookup or self._gmgn_token
        self.session = session
        self.alert_callback: Callable[[dict[str, Any]], Any] | None = None
        self.poll_seconds = QUOTE_TOKEN_POLL_SECONDS
        self.throttle = _Throttle(QUOTE_REQUEST_INTERVAL_SECONDS)
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.lock = threading.RLock()
        # 一轮只允许一个线程跑（后台轮询 + 手动刷新会撞）。try-lock：撞上就放弃这一轮。
        self._cycle_lock = threading.Lock()
        self.last_error = ""
        self.last_poll_at = 0
        self.last_cycle_finished_at = 0
        self.last_cycle_alerted = 0
        #: 每链的失败原因（成功即清空）。**失败绝不写成空榜**。
        self.chain_errors: dict[str, str] = {}
        #: 每链最近一次成功取数的时刻（毫秒）。
        self.chain_last_ok_at: dict[str, int] = {}
        #: 每链自己的退避截止时刻（monotonic 秒）。实测 GT 的 429 是**按链**发生的，
        #: 一条链被限流不该连坐其他三条。
        self.chain_backoff_until: dict[str, float] = {}
        #: 还没成功跑过一轮的链（**只用于诊断展示**，不参与任何判定 —— 2026-12-01
        #: 把「首轮基线」这个闸删了，见 ``_classify_new_quote`` 的说明）。
        self._pending_first_cycle: set[str] = {
            chain for chain in self.chains
            if self.store.setting(f"firstcycle:{chain}", "0") != "1"
        }
        self._last_prune_at = 0.0
        #: 轮转起点。链的顺序每轮转一格 —— 万一某条链总在「配额用完的位置」，
        #: 固定顺序会让它永远吃不到；轮转保证每条链机会均等。
        self._rotation = 0
        #: GMGN pair 判定：「标的币 → 它的主对报价是谁」的短期缓存。
        self._pair_cache: dict[tuple[str, str], tuple[float, tuple[str, str, str, int]]] = {}
        self._gmgn_backoff_until = 0.0
        #: GMGN 明确不认的链（返回 400/404/501）。这些链退回 GT 单源，别每轮白问。
        self._gmgn_unsupported: set[str] = set()
        # -- 「聪明钱买单反查计价侧」这一路（见 QUOTE_KOL_DETECT 的说明）--------
        #: 待反查的买单：``(chain, 标的地址) -> 最新一条上下文``。用 dict 而不是 list，
        #: 同一个币被五个钱包买只要问一次。
        self._kol_queue: dict[tuple[str, str], dict[str, Any]] = {}
        self._kol_lock = threading.Lock()
        #: 已经问出结论的 (链, 标的)。进程内去重，避免同一笔被反复问。
        self._kol_done: set[tuple[str, str]] = set()
        #: 问了几轮还没结论（GMGN 429）。到 QUOTE_KOL_MAX_ATTEMPTS 就放弃这一笔。
        self._kol_attempts: dict[tuple[str, str], int] = {}

    # -- 聪明钱买单入口（跨线程调用）------------------------------------------------
    def enqueue_kol_buy(
        self,
        chain: Any,
        token_address: Any,
        *,
        symbol: Any = "",
        wallet: Any = "",
        usd: Any = 0.0,
    ) -> bool:
        """聪明钱买入了一个币 → 排队反查「它这个池子的计价侧是谁」。

        由 ``server.py`` 在聪明钱弹窗路径上调用（**另一个线程**），所以只入队不干活；
        真正判定在轮询线程里做（``_drain_kol_queue``），避免多线程抢 store。

        返回 True 表示确实入队了。以下情况直接忽略：总闸关着、地址不像链上地址、
        这个标的已经问出过结论。
        """
        if not QUOTE_KOL_DETECT or not self.alerts_enabled():
            return False
        chain_key = _text(chain, 20).strip().lower()
        base = quote_identity(chain_key, token_address)
        if not base:
            return False
        key = (chain_key, base)
        with self._kol_lock:
            if key in self._kol_done:
                return False
            if key not in self._kol_queue and len(self._kol_queue) >= QUOTE_KOL_QUEUE_MAX:
                # 队列满了丢最旧的一条：新买单永远比旧的有价值。
                self._kol_queue.pop(next(iter(self._kol_queue)), None)
            self._kol_queue[key] = {
                "chain": chain_key,
                "address": base,
                "symbol": _text(symbol, 40),
                "wallet": _text(wallet, 40),
                "usd": max(0.0, _safe_float(usd) or 0.0),
                "queuedAt": _now_ms(),
            }
        return True

    def _drain_kol_queue(self) -> list[dict[str, Any]]:
        with self._kol_lock:
            if not self._kol_queue:
                return []
            keys = list(self._kol_queue)[:QUOTE_KOL_DRAIN_PER_CYCLE]
            items = [self._kol_queue.pop(key) for key in keys]
        return items

    def _kol_settle(self, key: tuple[str, str], *, done: bool) -> None:
        with self._kol_lock:
            if done:
                self._kol_done.add(key)
                self._kol_attempts.pop(key, None)
                if len(self._kol_done) > 4000:  # 进程内防无限涨
                    self._kol_done.clear()
                return
            attempts = self._kol_attempts.get(key, 0) + 1
            if attempts >= QUOTE_KOL_MAX_ATTEMPTS:
                self._kol_done.add(key)
                self._kol_attempts.pop(key, None)
            else:
                self._kol_attempts[key] = attempts


    # -- 回调 / 开关 ---------------------------------------------------
    def set_alert_callback(self, callback: Callable[[dict[str, Any]], Any] | None) -> None:
        self.alert_callback = callback

    def alerts_enabled(self) -> bool:
        return self.store.setting("alerts_enabled", "1") != "0"

    def set_alerts_enabled(self, enabled: bool) -> None:
        self.store.set_setting("alerts_enabled", "1" if enabled else "0")

    def pool_alerts_enabled(self) -> bool:
        """「已有报价代币又开了个新配对池」要不要弹。默认跟着环境变量，可运行时改。"""
        return self.store.setting("pool_alerts_enabled", "1" if QUOTE_POOL_ALERTS else "0") != "0"

    def set_pool_alerts_enabled(self, enabled: bool) -> None:
        self.store.set_setting("pool_alerts_enabled", "1" if enabled else "0")

    # -- 取数 ----------------------------------------------------------
    def _client(self) -> Any:
        if self.session is None:
            self.session = requests.Session()
            # 项目铁律：外网抓取一律 trust_env=True（系统代理在 Clash 上才通）。
            self.session.trust_env = True
        return self.session

    # -- GMGN 「这个标的币的交易对是谁」 ----------------------------------
    def _gmgn_token(self, chain: str, address: str) -> tuple[str, str, str, int]:
        """问 GMGN 一个代币：主对报价是谁、币本身什么时候建的。

        返回 ``(状态, 报价地址, 报价符号, 建币时间ms)``，状态四选一：

        * ``ok`` —— GMGN 有数据（报价地址为空表示「知道这个币，但还没有池子」）；
        * ``unavailable`` —— 429 / 网络失败 / key 没配：**不判定**，下一轮再来
          （绝不把「查不到」当成「不是」或「是」）；
        * ``unsupported`` —— 这条链 GMGN 没有（如 elysium 可能）；跳过 GMGN 闸，
          退回 GT 单源判定，避免整条链彻底哑掉。
        """
        chain_key = _text(chain, 20).strip().lower()
        token_key = _text(address, 120)
        gmgn_chain = GMGN_CHAINS.get(chain_key, "")
        if not token_key or not gmgn_chain or not GMGN_API_KEY:
            return ("unsupported", "", "", 0)
        if chain_key in self._gmgn_unsupported:
            return ("unsupported", "", "", 0)
        cache_key = (chain_key, token_key)
        cached = self._pair_cache.get(cache_key)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        if time.monotonic() < self._gmgn_backoff_until:
            return ("unavailable", "", "", 0)
        try:
            response = self._client().get(
                GMGN_TOKEN_INFO,
                params={"chain": gmgn_chain, "address": token_key},
                headers={
                    "X-APIKEY": GMGN_API_KEY,
                    "Accept": "application/json",
                    "User-Agent": GT_HEADERS["User-Agent"],
                },
                timeout=20,
            )
        except Exception:
            self._gmgn_backoff_until = time.monotonic() + 60
            return ("unavailable", "", "", 0)
        if response.status_code == 429:
            self._gmgn_backoff_until = time.monotonic() + GMGN_BACKOFF_SECONDS
            return ("unavailable", "", "", 0)
        if response.status_code in (400, 404, 501):
            # 这条链/这个接口 GMGN 不认 —— 整条链以后别再问，退回 GT 单源。
            self._gmgn_unsupported.add(chain_key)
            return ("unsupported", "", "", 0)
        if response.status_code != 200:
            self._gmgn_backoff_until = time.monotonic() + 60
            return ("unavailable", "", "", 0)
        try:
            payload = response.json()
        except ValueError:
            return ("unavailable", "", "", 0)
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(data, Mapping) or not data:
            # 明确回「没这个币」（GMGN 还没索引到刚发的币）。缓存短一点，等它入库。
            result = ("ok", "", "", 0)
            self._pair_cache[cache_key] = (time.monotonic() + 60, result)
            return result
        pool = data.get("pool") if isinstance(data.get("pool"), Mapping) else {}
        created_raw = _safe_float(data.get("creation_timestamp")) or 0.0
        created_ms = int(created_raw * 1000) if 0 < created_raw < 10_000_000_000 else int(created_raw)
        result = (
            "ok",
            _text(pool.get("quote_address"), 120),
            _text(pool.get("quote_symbol"), 40).upper(),
            created_ms,
        )
        self._pair_cache[cache_key] = (time.monotonic() + GMGN_PAIR_CACHE_SECONDS, result)
        return result

    def _get(self, url: str, *, params: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        self.throttle.wait()
        try:
            response = self._client().get(url, params=dict(params or {}), headers=GT_HEADERS, timeout=20)
        except (requests.RequestException, TimeoutError) as exc:
            raise RuntimeError(f"{type(exc).__name__}: {str(exc)[:140]}") from exc
        if response.status_code == 429:
            # 429 是**套餐漏桶**，重试只会加倍惩罚。这里只抛出，退避交给调用方按链记
            # （实测限流是**按链**算的：bsc / robinhood 连着打十次都 200，而 elysium
            # 三十六秒里第二次就 429 —— 全局罚一次会把好好的链一起拖死）。
            raise _RateLimited("GeckoTerminal 429 rate limit")
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}: {response.text[:140]}")
        try:
            return response.json()
        except ValueError as exc:
            raise RuntimeError(f"invalid JSON: {str(exc)[:100]}") from exc

    def _fetch_chain(self, chain: str) -> list[dict[str, Any]]:
        """取一链的新池。翻页遇到「整页都见过」就停 —— 省请求也省 429。"""
        if self.fetcher is not None:
            return list(self.fetcher(chain) or [])
        network = GT_NETWORKS.get(chain, chain)
        pages = QUOTE_TOKEN_PAGES.get(chain, 1)
        rows: list[dict[str, Any]] = []
        for page in range(1, pages + 1):
            payload = self._get(
                f"{GT_API}/networks/{network}/new_pools",
                params={"page": page, "include": "base_token,quote_token,dex"},
            )
            batch = normalize_new_pool_rows(payload, chain)
            rows.extend(batch)
            if not batch:
                break
            # 整页都是见过的池子 → `new_pools` 是新→旧排序，后面几页只会更旧，不用再翻。
            # 这是 429 的主要省钱点：稳态下每轮每链只花 1 次请求。
            if all(self.store.seen_pool(chain, row["pool"]) for row in batch):
                break
        return rows

    # -- 判定 ----------------------------------------------------------
    def _classify_new_quote(
        self, chain: str, row: Mapping[str, Any], now_ms: int, *, tradfi: str = ""
    ) -> tuple[str, bool]:
        """新报价代币的判定，返回 ``(status, verified)``。

        status ∈ ``new`` / ``legacy`` / ``pending``，三个闸：

        1. 观察到的这个池子本身不能太老（:data:`QUOTE_TOKEN_NEW_WINDOW_SECONDS`）——
           重启补数据时别把历史池子当新事件；
        2. **报价币自己不能是个老币**（GMGN 的 ``creation_timestamp``，
           :data:`QUOTE_TOKEN_MAX_AGE_SECONDS`）—— ``ANTB`` 那种半个月前就在当计价
           单位的，不该再报一次；
        3. 问不到 GMGN 就 ``pending``：**故意不弹**。宁可等下一个池子再核实，也不能把
           「不知道」当成「新」报给用户（2026-12-01 用户对着一张 ANTHROPIC 的卡片问
           「之前就有了啊」—— 就是这类误差最刺眼的样子）。

        **``tradfi`` 非空时跳过第 2 闸**（代币化股票/ETF 当计价）。理由见
        :func:`tradfi_quote_label`：30 天的本意是挡「老 meme 又当计价」，而老股票代币
        第一次被拿来当计价恰恰是最强的信号。2026-12-02 的 `wXIAOx`（建币 123 天）
        就是被这道闸误杀成 legacy 的。

        **没有「首轮基线」这回事**（2026-12-01 删掉）。原来第一轮只入库不弹，结果
        当天 13:59 第一次被当成计价侧的 `MINIMAXB` 被整批吞了 —— 而 `new_pools` 本来
        只回最近 20 个池子，历史根本进不来，那个「防炸屏」是凭想象加的闸。
        """
        window_ms = int(QUOTE_TOKEN_NEW_WINDOW_SECONDS * 1000)
        created = int(row.get("createdAt") or 0)
        if created and now_ms - created > window_ms:
            return ("legacy", True)
        if tradfi:
            return ("new", True)
        address = _text((row.get("quote") or {}).get("address"), 120)
        status, _quote_addr, _quote_symbol, token_created_ms = self.pair_resolver(chain, address)
        if status == "unavailable":
            return ("pending", False)
        if status == "ok" and token_created_ms > 0:
            if now_ms - token_created_ms > int(QUOTE_TOKEN_MAX_AGE_SECONDS * 1000):
                return ("legacy", True)
        return ("new", True)

    @staticmethod
    def _quote_context(row: Mapping[str, Any], now_ms: int, *, verified: bool) -> dict[str, Any]:
        base = row.get("base") if isinstance(row.get("base"), Mapping) else {}
        quote = row.get("quote") if isinstance(row.get("quote"), Mapping) else {}
        return {
            "kind": "new-quote",
            "chain": _text(row.get("chain"), 20),
            "pool": _text(row.get("pool"), 120),
            "poolName": _text(row.get("poolName"), 120),
            "dex": _text(row.get("dex"), 40),
            "liquidityUsd": float(row.get("liquidityUsd") or 0.0),
            "createdAt": int(row.get("createdAt") or 0),
            "detectedAt": int(now_ms),
            "verified": bool(verified),
            "quoteAddress": _text(quote.get("address"), 120),
            "quoteSymbol": _text(quote.get("symbol"), 40),
            "quoteName": _text(quote.get("name"), 120),
            "baseAddress": _text(base.get("address"), 120),
            "baseSymbol": _text(base.get("symbol"), 40),
            # 代币化股票/ETF 当计价（""=不是）。排版层据此换措辞，并把「老币」的
            # 那点疑虑讲清楚 —— 见 tradfi_quote_label 的说明。
            "tradfi": tradfi_quote_label(
                _text(row.get("chain"), 20), _text(quote.get("address"), 120),
                _text(quote.get("symbol"), 40),
            ),
        }

    @staticmethod
    def _pool_context(row: Mapping[str, Any], now_ms: int, *, pair_index: int) -> dict[str, Any]:
        context = QuoteTokenMonitor._quote_context(row, now_ms, verified=True)
        context["kind"] = "new-pool"
        context["pairIndex"] = int(pair_index)
        return context

    def _observe(self, chain: str, row: Mapping[str, Any], now_ms: int, *, budget_left: int) -> dict[str, Any] | None:
        """判一个池子，返回要弹的 context（不要弹就返回 None）。"""
        quote = row.get("quote") if isinstance(row.get("quote"), Mapping) else {}
        quote_address = _text(quote.get("address"), 120)
        pool = _text(row.get("pool"), 120)
        if not quote_address or not pool:
            return None
        # ① 主流计价资产：天天都在配，报出来就是刷屏。只入库，连弹窗判定都不走。
        if mainstream_quote_label(chain, quote_address):
            self.store.insert_pool(row)
            return None

        # ② GMGN 口径（用户 2026-12-01：「用 GMGN 的 pair」）：
        #    GT 说「这个池子的计价侧是 X」不算数 —— pump.fun / fourmeme 允许任意两个币
        #    开池，``CLIPPY/Orange`` 这种池满街都是。必须 GMGN 说「这个**标的币**的交易对
        #    就是 X」才算「X 被当成计价单位」。
        base = row.get("base") if isinstance(row.get("base"), Mapping) else {}
        pair_status, pair_quote, _pair_symbol, _created = self.pair_resolver(
            chain, _text(base.get("address"), 120)
        )
        if pair_status == "unavailable":
            # 查不到就**不判定也不落库**：下一轮这个池子还在 new_pools 里，到时候再问。
            # 把「查不到」当成「不是」会漏真信号，当成「是」会误报 —— 都不行。
            return None
        if pair_status == "ok" and quote_identity(chain, pair_quote) != quote_address:
            # GMGN 认的交易对不是它 → 只是一个有人随手开的池子，记下来但不判定。
            self.store.insert_pool(row)
            return None

        known = self.store.quote_row(chain, quote_address)
        # 代币化股票/ETF 当计价 → 免掉「报价币自己 ≤30 天」那道闸（见 tradfi_quote_label）。
        tradfi = tradfi_quote_label(chain, quote_address, _text(quote.get("symbol"), 40))
        if known is None:
            liquidity = float(row.get("liquidityUsd") or 0.0)
            status, verified = self._classify_new_quote(chain, row, now_ms, tradfi=tradfi)
            should_alert = (
                status == "new"
                and liquidity >= QUOTE_TOKEN_MIN_LIQUIDITY_USD
                and budget_left > 0
            )
            self.store.upsert_quote(
                row,
                status=status,
                verified=verified,
                alerted_at=now_ms if should_alert else 0,
            )
            self.store.insert_pool(row, alerted_at=now_ms if should_alert else 0)
            if not should_alert:
                return None
            return self._quote_context(row, now_ms, verified=verified)

        # ② 已知报价代币 → 池级。池子本身早就见过就什么都不做。
        if self.store.seen_pool(chain, pool):
            return None
        liquidity = float(row.get("liquidityUsd") or 0.0)
        created = int(row.get("createdAt") or 0)
        too_old = bool(created) and now_ms - created > int(QUOTE_POOL_MAX_AGE_SECONDS * 1000)
        known_status = _text(known.get("status"), 20) or "new"

        if known_status == "pending":
            # 上次没核实成（反查 429 / 熔断）。这一轮再试，核实之前**绝不弹**。
            if too_old:
                self.store.set_quote_status(chain, quote_address, "legacy", verified=True)
            else:
                status, verified = self._classify_new_quote(chain, row, now_ms, tradfi=tradfi)
                if status == "pending":
                    self.store.insert_pool(row)
                    self.store.bump_quote_pool(chain, quote_address)
                    return None
                self.store.set_quote_status(chain, quote_address, status, verified=verified)
                if status == "new" and liquidity >= QUOTE_TOKEN_MIN_LIQUIDITY_USD and budget_left > 0:
                    self.store.insert_pool(row, alerted_at=now_ms)
                    self.store.mark_quote_alerted(chain, quote_address, now_ms)
                    return self._quote_context(row, now_ms, verified=True)
            self.store.insert_pool(row)
            self.store.bump_quote_pool(chain, quote_address)
            return None

        if known_status == "new" and int(known.get("alerted_at") or 0) <= 0:
            # 之前判成「新报价代币」，但当轮流动性不够 / 预算用完，所以**还没报过**。
            # 这一次要补的是「新报价代币」那条，不能降级成「第 n 个配对池」——
            # 否则用户会看到「XXX 第 1 个配对池」，却从来没有被告知 XXX 是个新计价单位。
            if not too_old and liquidity >= QUOTE_TOKEN_MIN_LIQUIDITY_USD and budget_left > 0:
                self.store.insert_pool(row, alerted_at=now_ms)
                self.store.mark_quote_alerted(chain, quote_address, now_ms)
                return self._quote_context(row, now_ms, verified=bool(known.get("verified")))
            self.store.insert_pool(row)
            self.store.bump_quote_pool(chain, quote_address)
            return None
        if too_old:
            self.store.insert_pool(row)
            self.store.bump_quote_pool(chain, quote_address)
            return None
        if not self.pool_alerts_enabled():
            # 配对池弹窗默认关：用户要的只有「某个币第一次当计价单位」。
            # 数据照常入库，只是不打扰。
            self.store.insert_pool(row)
            self.store.bump_quote_pool(chain, quote_address)
            return None
        alerted_pools = self.store.count_alerted_pools(chain, quote_address)
        # 「前 3 个配对池各报一条」**只给真·新报价代币**。legacy（当计价单位的历史超过
        # 24 小时）和 baseline（我们上线前就存在的）只报 ≥$20k 的大池 —— 否则像 solana
        # 上的 PUMP 这种早就在当计价单位的币，随便配个 $3k 的池子都要弹，等于刷屏
        # （2026-12-01 `Ye / PUMP` $3,210 就是这么误报的）。
        if known_status in ("legacy", "baseline"):
            threshold = QUOTE_POOL_BIG_LIQUIDITY_USD
        elif alerted_pools < QUOTE_POOL_ALERT_FIRST_N:
            threshold = QUOTE_POOL_MIN_LIQUIDITY_USD
        else:
            threshold = QUOTE_POOL_BIG_LIQUIDITY_USD
        if liquidity < threshold or budget_left <= 0:
            self.store.insert_pool(row)
            self.store.bump_quote_pool(chain, quote_address)
            return None
        self.store.insert_pool(row, alerted_at=now_ms)
        self.store.mark_quote_alerted(chain, quote_address, now_ms)
        return self._pool_context(row, now_ms, pair_index=alerted_pools + 1)

    # -- 聪明钱买单反查（另一条入口，见 QUOTE_KOL_DETECT）-----------------------------
    @staticmethod
    def _kol_row(
        item: Mapping[str, Any], quote_address: str, quote_symbol: str, base_symbol: str
    ) -> dict[str, Any]:
        """把一条 KOL 买单拼成 ``_quote_context`` 认的「假池子」行。

        ``pool`` 留空是**故意的**：这一路根本没有池子地址（上游没收录这个 dex），
        ``quote_pools`` 表里也不该凭空多一条空池子。``poolName`` 只用来排版。
        """
        return {
            "chain": _text(item.get("chain"), 20).strip().lower(),
            "pool": "",
            "poolName": f"{base_symbol or '?'} / {quote_symbol or '?'}",
            "dex": "",
            "liquidityUsd": 0.0,
            "createdAt": 0,
            "base": {
                "address": _text(item.get("address"), 120), "symbol": base_symbol, "name": "",
            },
            "quote": {"address": quote_address, "symbol": quote_symbol, "name": ""},
        }

    def _record_kol_quote(
        self,
        item: Mapping[str, Any],
        quote_address: str,
        quote_symbol: str,
        base_symbol: str,
        *,
        status: str,
        alerted: bool,
        now_ms: int,
    ) -> None:
        row = self._kol_row(item, quote_address, quote_symbol, base_symbol)
        self.store.upsert_quote(
            row, status=status, verified=True, alerted_at=now_ms if alerted else 0
        )

    def _observe_kol_buy(
        self, item: Mapping[str, Any], now_ms: int, *, budget_left: int
    ) -> dict[str, Any] | None:
        """一笔聪明钱买单 → 反查这个币的计价侧，判定是不是「新报价代币」。

        与 :meth:`_observe` 的区别：这里**没有池子行**（上游根本没收录这个池子，
        比如 BSC 的 ``geniusfun``），所以「池子够新」「流动性够」两条都套不上 ——
        手上唯一的事实是「GMGN 说这个标的的交易对是 X，而 X 不是主流计价资产」。
        """
        chain = _text(item.get("chain"), 20).strip().lower()
        base_address = _text(item.get("address"), 120)
        base_symbol = _text(item.get("symbol"), 40)
        key = (chain, base_address)

        status, quote_address, quote_symbol, _created = self.pair_resolver(chain, base_address)
        if status != "ok" or not quote_address:
            # 与池子路径同一条原则：**问不到不猜**。只有 GMGN 明确不认这条链才放弃。
            self._kol_settle(key, done=(status == "unsupported"))
            return None
        if mainstream_quote_label(chain, quote_address):
            self._kol_settle(key, done=True)  # 主流计价，不是信号
            return None
        if quote_identity(chain, quote_address) == base_address:
            self._kol_settle(key, done=True)  # 自己配自己
            return None

        known = self.store.quote_row(chain, quote_address)
        if known is not None and (_text(known.get("status"), 20) or "new") != "pending":
            # 已经判过了（报过的 / 判成老币的）。pending 的例外：那正是要在这里补判的。
            self._kol_settle(key, done=True)
            return None

        tradfi = tradfi_quote_label(chain, quote_address, quote_symbol)
        if not tradfi:
            q_status, _a, _s, quote_created = self.pair_resolver(chain, quote_address)
            if q_status == "unavailable":
                self._kol_settle(key, done=False)  # 年龄问不到 → 留到下轮再问
                return None
            if q_status == "ok" and quote_created > 0:
                if now_ms - quote_created > int(QUOTE_TOKEN_MAX_AGE_SECONDS * 1000):
                    # 老币第一次被拿来当计价 —— 只记账，不弹（这是用户否掉的那类噪音）。
                    self._record_kol_quote(
                        item, quote_address, quote_symbol, base_symbol,
                        status="legacy", alerted=False, now_ms=now_ms,
                    )
                    self._kol_settle(key, done=True)
                    return None

        if budget_left <= 0:
            return None  # 这一轮预算用完，**不 settle**，下一轮还有机会
        self._record_kol_quote(
            item, quote_address, quote_symbol, base_symbol,
            status="new", alerted=True, now_ms=now_ms,
        )
        self._kol_settle(key, done=True)
        row = self._kol_row(item, quote_address, quote_symbol, base_symbol)
        context = self._quote_context(row, now_ms, verified=True)
        context.update(
            {
                "via": "kol",
                "kolWallet": _text(item.get("wallet"), 40),
                "kolUsd": float(item.get("usd") or 0.0),
            }
        )
        return context

    # -- 主循环 --------------------------------------------------------
    def poll_once(self, *, now: float | None = None) -> list[dict[str, Any]]:
        if not self._cycle_lock.acquire(blocking=False):
            return []
        try:
            return self._poll_locked(now=now)
        finally:
            self._cycle_lock.release()

    def _poll_locked(self, *, now: float | None = None) -> list[dict[str, Any]]:
        now_ms = int((now if now is not None else time.time()) * 1000)
        self.last_poll_at = now_ms // 1000
        contexts: list[dict[str, Any]] = []
        errors: list[str] = []
        popped_this_hour = self.store.popped_since(now_ms - 3_600_000)
        budget_left = max(0, QUOTE_MAX_PER_HOUR - popped_this_hour)

        # ① 先处理聪明钱买单：数据最新、也最贴用户此刻关心的事。而且它不受
        #    「GT 有没有收录这个 dex」影响 —— 这是唯一能覆盖 geniusfun 这类新
        #    launchpad 的入口（见 QUOTE_KOL_DETECT 的说明）。
        for item in self._drain_kol_queue():
            try:
                context = self._observe_kol_buy(item, now_ms, budget_left=budget_left)
            except Exception as exc:  # 单笔出问题不拖垮整轮
                errors.append(
                    f"kol/{_text(item.get('address'), 20)}: {type(exc).__name__}: {str(exc)[:120]}"
                )
                continue
            if not context:
                continue
            contexts.append(context)
            budget_left -= 1

        chain_order = list(self.chains)
        if chain_order:
            shift = self._rotation % len(chain_order)
            chain_order = chain_order[shift:] + chain_order[:shift]
            self._rotation += 1

        for chain in chain_order:
            if time.monotonic() < self.chain_backoff_until.get(chain, 0.0):
                # 这条链还在自己的退避期里 —— 跳过，**不是**「今天没有新池」。
                errors.append(f"{chain}: 退避中")
                continue
            try:
                rows = self._fetch_chain(chain)
            except _RateLimited as exc:
                # 实测 GT 的 429 是按链发生的（bsc / robinhood 连打十次都 200，elysium
                # 三十六秒里第二次就 429），所以只罚这一条链，其他三条照跑。
                self.chain_errors[chain] = str(exc)
                self.chain_backoff_until[chain] = time.monotonic() + QUOTE_BACKOFF_SECONDS
                errors.append(f"{chain}: {exc}")
                continue
            except Exception as exc:
                self.chain_errors[chain] = f"{type(exc).__name__}: {str(exc)[:160]}"
                self.chain_backoff_until[chain] = time.monotonic() + QUOTE_BACKOFF_SECONDS / 3
                errors.append(f"{chain}: {self.chain_errors[chain]}")
                continue
            self.chain_errors.pop(chain, None)
            self.chain_backoff_until.pop(chain, None)
            self.chain_last_ok_at[chain] = now_ms
            for row in rows:
                try:
                    context = self._observe(chain, row, now_ms, budget_left=budget_left)
                except Exception as exc:  # 单个池子出问题不拖垮整链
                    errors.append(f"{chain}/{_text(row.get('pool'), 30)}: {type(exc).__name__}: {str(exc)[:120]}")
                    continue
                if not context:
                    continue
                contexts.append(context)
                budget_left -= 1
            # 只记「这条链跑通过一轮」，给诊断看；不参与判定。
            if chain in self._pending_first_cycle:
                self._pending_first_cycle.discard(chain)
                self.store.set_setting(f"firstcycle:{chain}", "1")

        self.last_cycle_finished_at = now_ms
        self.last_cycle_alerted = len(contexts)
        self.last_error = " | ".join(errors)[:600]

        if time.monotonic() - self._last_prune_at > 3600:
            self._last_prune_at = time.monotonic()
            try:
                self.store.prune(now_ms - int(QUOTE_POOL_RETENTION_SECONDS * 1000))
            except Exception:
                pass

        callback = self.alert_callback
        if callback:
            for context in contexts:
                try:
                    callback(context)
                except Exception as exc:
                    self.last_error = f"callback: {type(exc).__name__}: {str(exc)[:160]}"
        return contexts

    # -- 线程 ----------------------------------------------------------
    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._worker, name="quote-token-monitor", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def _worker(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # 线程不能死
                self.last_error = f"{type(exc).__name__}: {str(exc)[:160]}"
            # 429 退避时下一轮自然被 throttle 拖住，不必额外睡。
            self.stop_event.wait(self.poll_seconds)

    def close(self) -> None:
        self.stop()
        self.store.close()

    # -- 诊断 ----------------------------------------------------------
    def status(self) -> dict[str, Any]:
        first_cycle = {chain: chain not in self._pending_first_cycle for chain in self.chains}
        return {
            "ok": True,
            "chains": list(self.chains),
            "alertsEnabled": self.alerts_enabled(),
            "poolAlertsEnabled": self.pool_alerts_enabled(),
            "pollSeconds": self.poll_seconds,
            "newWindowSeconds": int(QUOTE_TOKEN_NEW_WINDOW_SECONDS),
            "maxPerHour": QUOTE_MAX_PER_HOUR,
            "lastPollAt": self.last_poll_at * 1000,
            "lastCycleFinishedAt": self.last_cycle_finished_at,
            "lastCycleAlerted": self.last_cycle_alerted,
            "lastError": self.last_error,
            "chainErrors": dict(self.chain_errors),
            "chainLastOkAt": dict(self.chain_last_ok_at),
            "chainBackoffSeconds": {
                chain: max(0, int(until - time.monotonic()))
                for chain, until in self.chain_backoff_until.items()
                if until > time.monotonic()
            },
            "firstCycleDone": first_cycle,
            "gmgnUnsupportedChains": sorted(self._gmgn_unsupported),
            "gmgnBackoffSeconds": max(0, int(self._gmgn_backoff_until - time.monotonic())),
            "gmgnPairCacheEntries": len(self._pair_cache),
            "kolDetectEnabled": bool(QUOTE_KOL_DETECT),
            "kolQueuePending": len(self._kol_queue),
            "kolJudged": len(self._kol_done),
            "quotes": self.store.list_quotes(limit=40),
            "recentPools": self.store.recent_pools(limit=40),
        }

    def payload(self) -> dict[str, Any]:
        """给 ``/api/quote-token-monitor`` 的快照。"""
        return self.status()


def dumps_status(status: Mapping[str, Any]) -> str:
    return json.dumps(status, ensure_ascii=False, indent=1, default=str)
