"""BTC 上穿日线 90 均线监控：**流动性回归**的红色预警（用户 2026-12-06 提）。

口径（全部钉在下面，改之前先想清楚）：

* **标的**：币安现货 ``BTCUSDT`` 日线（UTC 日界）。取不到就退 OKX ``BTC-USDT`` 日线
  （``1Dutc``）—— 两个源都拿不到就**不判定**，绝不把「查不到」写成「没上穿」
  （项目铁律：抓取失败不许伪装成结论）。
* **MA90 用最近 90 根「已收盘」日线算**，当天那根日线只当**现价**。
  为什么不把当天并进均线：日内均线会跟着价格一起往上爬，价格涨一点均线就贴上来一点，
  穿越就变成「均线自己追上去」的伪信号。用收盘价均线，阈值一天之内是**不动的一条线**，
  穿过去就是真穿过去。
* **上穿 = 状态机翻转**：上一轮明确在均线下方 → 这一轮明确在上方。带 **0.1% 死区**
  （``ratio > 1.001`` 才算上、``< 0.999`` 才算下，中间保持原状态）——
  BTC 贴着均线来回蹭个 0.02% 不该一天响八遍。
* **首轮只建基线不弹**：服务刚起 / 刚装这条规则时，如果 BTC 本来就在均线上方，
  那不是「刚刚上穿」，弹出来是假信号。基线落盘（sqlite），重启不会把老状态当新穿越。
* **同一波只弹一次**：真的跨越才弹；弹完记 ``last_alert_at``（12 小时冷静期只是兜底，
  真正防重靠状态机）。弹窗通道抛异常时**不记账**，留 ``pending`` 下一轮重试 ——
  没发出去就锁死，用户就永远看不到这一波。

数据只有一条曲线，请求量极轻（一轮 1 个请求），5 分钟一轮完全够。
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import json
import os
import sqlite3
import threading
import time
from typing import Any, Callable

import requests

from app.core.paths import runtime_dir


#: 监控的标的（弹窗 key、库里主键、页面状态都用它）。
BTC_MA_SYMBOL = "BTC"
#: 均线周期：日线 90 均线。
BTC_MA_DAYS = 90
#: 上穿/跌破的判定死区（±0.1%）。贴着均线蹭不算穿越。
BTC_MA_DEAD_BAND = 0.001
#: 采样节奏（秒）。只有 1 个请求，5 分钟一轮。
BTC_MA_CYCLE_SECONDS = 300.0
#: 取多少根日线：MA90 要 90 根已收盘 + 1 根当天 = 91，多取一些方便人工核对。
BTC_MA_CANDLE_LIMIT = 120
#: 必要的日线根数（90 已收盘 + 当天）。
BTC_MA_MIN_BARS = BTC_MA_DAYS + 1
#: 同一波上穿的兜底冷静期（真正防重靠状态机，这条只防「来回穿」被反复播报）。
BTC_MA_ALERT_COOLDOWN_SECONDS = 12 * 3600
#: 启动先歇一拍：不和 server 起来时那一堆监控线程抢网络。
BTC_MA_STARTUP_DELAY_SECONDS = 60.0

#: 币安现货行情镜像（``api.binance.com`` 在部分地区 ConnectTimeout，
#: ``data-api.binance.vision`` 是官方公开镜像，一直通，放最前）。
BINANCE_SPOT_HOSTS = (
    "https://data-api.binance.vision",
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api2.binance.com",
)
OKX_CANDLES_URL = "https://www.okx.com/api/v5/market/candles"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

ALERTS_SETTING_KEY = "alertsEnabled"


def default_db_path() -> Path:
    return runtime_dir() / "btc_ma_monitor.sqlite"


# ---------------------------------------------------------------------------
# 取数
# ---------------------------------------------------------------------------
def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number == number else default   # NaN 挡掉


def _session() -> requests.Session:
    """每轮一个新 Session。``trust_env=True`` 是默认值且**必须保留**：
    项目铁律 —— 外网抓取一律跟随系统代理，代理端口会变，禁固化直连。
    """
    session = requests.Session()
    session.trust_env = True
    session.headers.update(HEADERS)
    return session


def fetch_btc_daily_candles(
    *,
    limit: int = BTC_MA_CANDLE_LIMIT,
    session: requests.Session | None = None,
) -> tuple[list[tuple[int, float]], str]:
    """BTC 日线收盘价序列（**旧 → 新**），最后一根是当天还没走完的日线。

    返回 ``(candles, 来源标签)``；两个源都失败时抛 ``RuntimeError``，
    **不返回空列表**（空列表会被下游当成「数据不足」，说不清是没数据还是抓取挂了）。
    """
    count = max(2, int(limit))
    client = session or _session()
    errors: list[str] = []
    try:
        for host in BINANCE_SPOT_HOSTS:
            try:
                response = client.get(
                    host + "/api/v3/klines",
                    params={"symbol": "BTCUSDT", "interval": "1d", "limit": count},
                    timeout=10,
                )
                response.raise_for_status()
                rows = response.json()
                if not isinstance(rows, list) or len(rows) < 2:
                    raise RuntimeError(f"币安日线条数异常（{len(rows) if isinstance(rows, list) else 0}）")
                candles = [
                    (int(row[0]), _safe_float(row[4]))
                    for row in rows
                    if isinstance(row, list) and len(row) >= 5
                ]
                candles = [item for item in candles if item[1] > 0]
                if len(candles) < 2:
                    raise RuntimeError("币安日线收盘价不可用")
                return candles, "Binance Spot"
            except Exception as exc:
                errors.append(f"币安 {host.split('//')[-1][:24]}：{type(exc).__name__}")
                continue
        # OKX 兜底：返回体是**倒序**的，翻回正序。
        try:
            response = client.get(
                OKX_CANDLES_URL,
                params={"instId": "BTC-USDT", "bar": "1Dutc", "limit": str(count)},
                timeout=10,
            )
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("data") if isinstance(payload, dict) else []
            if not isinstance(rows, list) or len(rows) < 2:
                raise RuntimeError("OKX 日线条数异常")
            candles = [
                (int(row[0]), _safe_float(row[4]))
                for row in reversed(rows)
                if isinstance(row, list) and len(row) >= 5
            ]
            candles = [item for item in candles if item[1] > 0]
            if len(candles) < 2:
                raise RuntimeError("OKX 日线收盘价不可用")
            return candles, "OKX Spot"
        except Exception as exc:
            errors.append(f"OKX：{type(exc).__name__}")
    finally:
        try:
            client.close()
        except Exception:
            pass
    raise RuntimeError("BTC 日线不可用：" + " | ".join(errors[:3]))


# ---------------------------------------------------------------------------
# 判据
# ---------------------------------------------------------------------------
def moving_average(values: list[float], days: int) -> float:
    """简单均线。``values`` 不足 ``days`` 根时抛 ``ValueError``（别悄悄算半截）。"""
    window = max(1, int(days))
    if len(values) < window:
        raise ValueError(f"均线需要 {window} 根，只有 {len(values)} 根")
    sample = values[-window:]
    return sum(float(value) for value in sample) / window


def state_from_ratio(ratio: float, previous: bool | None) -> bool | None:
    """带死区的状态判定：只认明确的上/下，中间地带保持原状态。

    从来没有过状态（``previous is None``）又不巧落在死区里 → 返回 ``None``：
    「还判不出来」。这时**不许建基线**，否则第一次刚好贴着均线就会被记成「在下方」，
    下一次 +0.1% 就被误判成一次上穿。
    """
    if ratio >= 1.0 + BTC_MA_DEAD_BAND:
        return True
    if ratio <= 1.0 - BTC_MA_DEAD_BAND:
        return False
    return previous


def analyze_candles(
    candles: list[tuple[int, float]],
    *,
    days: int = BTC_MA_DAYS,
    previous_above: bool | None = None,
) -> dict[str, Any]:
    """日线序列 → 这一轮的快照（不含「弹不弹」，那是状态机的事）。

    ``candles`` 最后一根视作**当天未收盘**的日线（只用来取现价）。
    """
    window = max(2, int(days))
    rows = [(int(ts), float(close)) for ts, close in candles if _safe_float(close) > 0]
    if len(rows) < window + 1:
        return {
            "ok": False,
            "error": f"日线只有 {len(rows)} 根，MA{window} 需要 {window + 1} 根（含当天）",
            "bars": len(rows),
            "days": window,
        }
    closed = rows[:-1]
    try:
        ma = moving_average([close for _, close in closed], window)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "bars": len(rows), "days": window}
    candle_ts, price = rows[-1]
    ratio = (price / ma) if ma > 0 else 0.0
    return {
        "ok": True,
        "error": "",
        "days": window,
        "bars": len(rows),
        "price": price,
        "ma": ma,
        "ratio": ratio,
        "above": state_from_ratio(ratio, previous_above),
        "candleTs": candle_ts,
        # 均线窗口的起止：人工核对时一眼看出用的是哪 90 天。
        "windowStart": closed[-window][0],
        "windowEnd": closed[-1][0],
    }


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------
class BtcMaStore:
    """状态机 + 弹窗台账 + 开关。独立库，不和 auth_db 抢锁。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_db_path()
        self._lock = threading.Lock()
        self.ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @contextmanager
    def _session(self):
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        with self._lock, self._session() as conn:
            conn.executescript(
                """
                -- 状态机：只在「上一轮明确在哪一侧」时才算数（established=1）。
                -- pending=1 表示这一轮判出上穿但弹窗没发出去，下一轮重试。
                CREATE TABLE IF NOT EXISTS btc_ma_state (
                    symbol TEXT PRIMARY KEY,
                    above INTEGER NOT NULL DEFAULT 0,
                    established INTEGER NOT NULL DEFAULT 0,
                    pending INTEGER NOT NULL DEFAULT 0,
                    price REAL NOT NULL DEFAULT 0,
                    ma REAL NOT NULL DEFAULT 0,
                    ratio REAL NOT NULL DEFAULT 0,
                    window_days INTEGER NOT NULL DEFAULT 0,
                    candle_ts INTEGER NOT NULL DEFAULT 0,
                    at INTEGER NOT NULL DEFAULT 0
                );

                -- 弹窗台账：同一波上穿只弹一次。
                CREATE TABLE IF NOT EXISTS btc_ma_alerts (
                    symbol TEXT PRIMARY KEY,
                    last_alert_at INTEGER NOT NULL DEFAULT 0,
                    last_cross_at INTEGER NOT NULL DEFAULT 0,
                    price REAL NOT NULL DEFAULT 0,
                    ma REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS btc_ma_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    def state(self) -> dict[str, Any]:
        with self._lock, self._session() as conn:
            row = conn.execute(
                "SELECT * FROM btc_ma_state WHERE symbol = ?", (BTC_MA_SYMBOL,)
            ).fetchone()
        return dict(row) if row else {}

    def save_state(self, snapshot: dict[str, Any], *, pending: bool | None = None) -> None:
        """整份覆盖状态。快照里没带的字段沿用库里已有的值；``pending`` 不传也沿用。"""
        current = self.state()
        has_above = "above" in snapshot and snapshot.get("above") is not None
        above = bool(snapshot.get("above")) if has_above else bool(current.get("above"))
        established = 1 if (has_above or current.get("established")) else 0
        pending_flag = bool(current.get("pending")) if pending is None else bool(pending)
        with self._lock, self._session() as conn:
            conn.execute(
                "INSERT INTO btc_ma_state (symbol, above, established, pending, price, ma, ratio,"
                " window_days, candle_ts, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(symbol) DO UPDATE SET"
                " above = excluded.above, established = excluded.established,"
                " pending = excluded.pending, price = excluded.price, ma = excluded.ma,"
                " ratio = excluded.ratio, window_days = excluded.window_days,"
                " candle_ts = excluded.candle_ts, at = excluded.at",
                (
                    BTC_MA_SYMBOL,
                    1 if above else 0,
                    established,
                    1 if pending_flag else 0,
                    _safe_float(snapshot.get("price"), _safe_float(current.get("price"))),
                    _safe_float(snapshot.get("ma"), _safe_float(current.get("ma"))),
                    _safe_float(snapshot.get("ratio"), _safe_float(current.get("ratio"))),
                    int(_safe_float(snapshot.get("days"), _safe_float(current.get("window_days")))),
                    int(_safe_float(snapshot.get("candleTs"), _safe_float(current.get("candle_ts")))),
                    int(time.time() * 1000),
                ),
            )

    def alert_state(self) -> dict[str, Any]:
        with self._lock, self._session() as conn:
            row = conn.execute(
                "SELECT * FROM btc_ma_alerts WHERE symbol = ?", (BTC_MA_SYMBOL,)
            ).fetchone()
        return dict(row) if row else {}

    def mark_alerted(self, *, price: float, ma: float, cross_at_ms: int | None = None) -> None:
        now_ms = int(time.time() * 1000)
        with self._lock, self._session() as conn:
            conn.execute(
                "INSERT INTO btc_ma_alerts (symbol, last_alert_at, last_cross_at, price, ma)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT(symbol) DO UPDATE SET"
                " last_alert_at = excluded.last_alert_at,"
                " last_cross_at = excluded.last_cross_at,"
                " price = excluded.price, ma = excluded.ma",
                (BTC_MA_SYMBOL, now_ms, int(cross_at_ms or now_ms), float(price), float(ma)),
            )

    def setting(self, key: str, default: str = "") -> str:
        with self._lock, self._session() as conn:
            row = conn.execute("SELECT value FROM btc_ma_settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self._session() as conn:
            conn.execute(
                "INSERT INTO btc_ma_settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def alerts_enabled(self) -> bool:
        return self.setting(ALERTS_SETTING_KEY, "1") != "0"

    def set_alerts_enabled(self, value: Any) -> bool:
        self.set_setting(ALERTS_SETTING_KEY, "1" if value else "0")
        return self.alerts_enabled()


# ---------------------------------------------------------------------------
# 监控
# ---------------------------------------------------------------------------
class BtcMaMonitor:
    """5 分钟一轮拉 BTC 日线，判「上穿 MA90」并弹红色预警。"""

    def __init__(
        self,
        store: BtcMaStore | None = None,
        *,
        days: int = BTC_MA_DAYS,
        interval: float | None = None,
        cooldown_seconds: float = BTC_MA_ALERT_COOLDOWN_SECONDS,
        candle_provider: Callable[[], tuple[list[tuple[int, float]], str]] | None = None,
        alert_callback: Callable[[dict[str, Any]], Any] | None = None,
    ):
        self.store = store or BtcMaStore()
        self.days = max(2, int(days))
        self.interval = float(
            interval if interval is not None
            else (os.getenv("BTC_MA_SECONDS") or BTC_MA_CYCLE_SECONDS)
        )
        self.cooldown_seconds = float(cooldown_seconds)
        self.candle_provider = candle_provider or fetch_btc_daily_candles
        self.on_event = alert_callback
        self.stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._cycle_lock = threading.Lock()
        self.last_cycle_at = 0.0
        self.last_error = ""
        self.last_source = ""
        self._last_snapshot: dict[str, Any] = {}

    # -- 注入 / 开关 -------------------------------------------------------- #
    def set_candle_provider(self, provider: Callable[[], tuple[list[tuple[int, float]], str]]) -> None:
        self.candle_provider = provider

    def set_alert_callback(self, callback: Callable[[dict[str, Any]], Any] | None) -> None:
        self.on_event = callback

    def alerts_enabled(self) -> bool:
        return self.store.alerts_enabled()

    def set_alerts_enabled(self, value: Any) -> bool:
        return self.store.set_alerts_enabled(value)

    # -- 生命周期 ----------------------------------------------------------- #
    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return False
        self.stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="btc-ma-monitor", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self.stop_event.set()

    def close(self) -> None:
        self.stop()

    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _loop(self) -> None:
        self.stop_event.wait(BTC_MA_STARTUP_DELAY_SECONDS)
        while not self.stop_event.is_set():
            started = time.time()
            try:
                self.run_cycle()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"[:200]
            self.stop_event.wait(max(5.0, self.interval - (time.time() - started)))

    # -- 一轮 --------------------------------------------------------------- #
    def run_cycle(self) -> dict[str, Any]:
        if not self._cycle_lock.acquire(blocking=False):
            return {"ok": False, "skipped": "busy"}
        try:
            source = ""
            try:
                candles, source = self.candle_provider()
            except Exception as exc:
                # 抓取失败**什么都不写**：状态机与台账一个字都不动，下一轮重来。
                self.last_error = f"日线抓取失败：{type(exc).__name__}: {exc}"[:200]
                return {"ok": False, "error": self.last_error}
            self.last_source = source or ""
            current = self.store.state()
            previous = None
            if current.get("established"):
                previous = bool(current.get("above"))
            snapshot = analyze_candles(candles, days=self.days, previous_above=previous)
            self.last_cycle_at = time.time()
            if not snapshot.get("ok"):
                self.last_error = str(snapshot.get("error") or "日线数据不足")
                # 数据不足也是一种「这一轮没判」：不碰状态机，只把原因留给人看。
                return {"ok": False, "error": self.last_error}
            self.last_error = ""
            self._last_snapshot = snapshot
            crossed = previous is False and snapshot.get("above") is True
            payload_pending = bool(current.get("pending"))
            # 注意：弹窗开关关掉时**不记 pending**。关掉的意思是「这条现在不要播」，
            # 不是「先欠着，等打开了再补一条几小时前的旧信号」——那种补发只会误导。
            wants_alert = self.alerts_enabled() and self.on_event is not None
            fired = False
            if wants_alert and (crossed or (payload_pending and snapshot.get("above") is True)):
                fired = self.maybe_alert(snapshot, retry=payload_pending and not crossed)
                # 弹窗没发出去 → 记 pending，下一轮还在均线上方就再试。
                self.store.save_state(snapshot, pending=not fired)
            else:
                self.store.save_state(snapshot, pending=False)
            return {
                "ok": True,
                "crossed": crossed,
                "alerted": fired,
                "above": bool(snapshot.get("above")),
                "price": snapshot.get("price"),
                "ma": snapshot.get("ma"),
                "ratio": snapshot.get("ratio"),
                "source": self.last_source,
            }
        finally:
            self._cycle_lock.release()

    def maybe_alert(self, snapshot: dict[str, Any], *, retry: bool = False) -> bool:
        """真的跨越才发。**先发再记账**：发失败不记账（留 pending 下轮重试）。"""
        if not self.alerts_enabled() or self.on_event is None:
            return False
        ledger = self.store.alert_state()
        last_alert_ms = int(_safe_float(ledger.get("last_alert_at")))
        if last_alert_ms and (time.time() * 1000 - last_alert_ms) < self.cooldown_seconds * 1000:
            # 冷静期内：这一波已经播报过。**返回 True** 表示「这条已经处理掉了」，
            # 让调用方把 pending 清掉 —— 否则会变成每 5 分钟空重试一次。
            return True
        event = {
            "reason": "btc-ma-cross",
            "symbol": BTC_MA_SYMBOL,
            "days": int(snapshot.get("days") or self.days),
            "price": _safe_float(snapshot.get("price")),
            "ma": _safe_float(snapshot.get("ma")),
            "ratio": _safe_float(snapshot.get("ratio")),
            "candleTs": int(_safe_float(snapshot.get("candleTs"))),
            "at": int(time.time() * 1000),
            "source": self.last_source,
            "retry": bool(retry),
        }
        try:
            self.on_event(event)
        except Exception as exc:
            self.last_error = f"弹窗通道异常：{type(exc).__name__}: {exc}"[:200]
            return False
        self.store.mark_alerted(price=event["price"], ma=event["ma"], cross_at_ms=event["at"])
        return True

    # -- 状态 --------------------------------------------------------------- #
    def status(self) -> dict[str, Any]:
        current = self.store.state()
        ledger = self.store.alert_state()
        snapshot = dict(self._last_snapshot or {})
        above_now = bool(current.get("above")) if current.get("established") else None
        price = _safe_float(snapshot.get("price")) or _safe_float(current.get("price"))
        ma = _safe_float(snapshot.get("ma")) or _safe_float(current.get("ma"))
        ratio = _safe_float(snapshot.get("ratio")) or _safe_float(current.get("ratio"))
        return {
            "ok": True,
            "symbol": BTC_MA_SYMBOL,
            "days": self.days,
            "running": self.running(),
            "alertsEnabled": self.alerts_enabled(),
            "intervalSeconds": self.interval,
            "cooldownSeconds": self.cooldown_seconds,
            "above": above_now,
            "established": bool(current.get("established")),
            "pending": bool(current.get("pending")),
            "price": price,
            "ma": ma,
            "ratio": ratio,
            "distancePct": round((ratio - 1.0) * 100.0, 2) if ratio else 0.0,
            "bars": int(snapshot.get("bars") or 0),
            "windowStart": int(snapshot.get("windowStart") or 0),
            "windowEnd": int(snapshot.get("windowEnd") or 0),
            "candleTs": int(_safe_float(snapshot.get("candleTs")) or _safe_float(current.get("candle_ts"))),
            "stateAt": int(_safe_float(current.get("at"))),
            "lastCycleAt": int(self.last_cycle_at * 1000) if self.last_cycle_at else 0,
            "lastAlertAt": int(_safe_float(ledger.get("last_alert_at"))),
            "lastCrossAt": int(_safe_float(ledger.get("last_cross_at"))),
            "lastError": self.last_error,
            "source": self.last_source,
        }


def main(argv: list[str] | None = None) -> int:
    """命令行自查：``python -m app.monitors.btc_ma_monitor --once``。"""
    import argparse

    parser = argparse.ArgumentParser(description="BTC 上穿日线 90 均线监控")
    parser.add_argument("--once", action="store_true", help="只跑一轮并打印结果")
    parser.add_argument("--status", action="store_true", help="只打印当前状态")
    args = parser.parse_args(argv)

    monitor = BtcMaMonitor()
    if args.status:
        print(json.dumps(monitor.status(), ensure_ascii=False, indent=2))
        return 0
    if args.once:
        result = monitor.run_cycle()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print(json.dumps(monitor.status(), ensure_ascii=False, indent=2))
        return 0
    monitor.start()
    try:
        while True:
            time.sleep(5)
    except KeyboardInterrupt:
        monitor.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
