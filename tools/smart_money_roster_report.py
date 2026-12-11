"""聪明钱监控名单整理：按「为什么在监控」分类导出成一页 HTML。

用户 2026-12-08：「帮我把我目前正在监控的一些聪明钱整理一下发给我」+「做好分类」。

分类不是按链分的 —— 按链分会把同一个人在 5 条链上写成 5 行，看不出谁是谁。
这里按**人（地址）**聚合，再按「这条记录到底是干什么用的」分四档：

* ``A`` 点名 KOL：有真名、阈值合理（<1 万 U）→ **会真的弹窗**。再按链族分三组
  （Elysium 专属 / EVM 多链 / Solana），因为这三套的「同车」口径不一样。
* ``B`` 高门槛/待核验：阈值 1 万 U 或名字还是「身份待核验 · 0x…」→ 基本不会响，
  属于「先挂着看」的档位，最容易攒垃圾。
* ``C`` 辅助追踪：阈值 10 亿 U（``TRACKED_KOL_AUX_WALLETS`` 那一批）→ **永远不单独弹**，
  只用来凑「同车人数」和身份判定。
* ``D`` 已停用：``enabled=0`` 的行。

数据全部读 ``smart_money_monitor.sqlite``（不读代码里的种子清单：没入库的不算「在监控」）。

同时产出两份（用户 2026-12-08 追加：「给我把地址也整理上，我要发 X」）：
* ``docs/smart-money-roster.html`` —— 分类表，**地址是完整值**，顶部有「复制纯文本」按钮；
* ``docs/smart-money-roster.txt`` —— 一行一个钱包（``名字 | 链 阈值 | 地址``），直接贴 X。

用法：
    C:/Python314/python.exe tools/smart_money_roster_report.py
    C:/Python314/python.exe tools/smart_money_roster_report.py --open
"""

from __future__ import annotations

import argparse
import html
import json
import sqlite3
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / ".runtime-cache" / "smart_money_monitor.sqlite"
OUT_PATH = ROOT / "docs" / "smart-money-roster.html"
#: 纯文本版（发 X 用）：一行一个钱包，UTF-8 + LF。
TEXT_OUT_PATH = ROOT / "docs" / "smart-money-roster.txt"
#: Markdown 表格版（贴文档 / Notion / 博客用）。
MD_OUT_PATH = ROOT / "docs" / "smart-money-roster.md"

CHAIN_LABELS = {
    "bsc": "BSC",
    "solana": "Solana",
    "ethereum": "ETH",
    "base": "Base",
    "robinhood": "Robinhood",
    "elysium": "Elysium",
}
CHAIN_ORDER = ["elysium", "bsc", "ethereum", "base", "robinhood", "solana"]

AUX_THRESHOLD = 1e8            # ≥ 1 亿 U 视为「只做辅助，不弹窗」
BIG_THRESHOLD = 1e4            # 1 万 U：默认阈值，基本不响

GROUPS = [
    ("A1", "Elysium 点名的聪明钱", "用户逐个点名要的：阈值 100U，主战场 Elysium（个别同时挂 BSC）", "#7c5cff"),
    ("A2", "EVM 多链 KOL", "一条地址同时覆盖 BSC / ETH / Base / Robinhood（含 Elysium 的会标出来）", "#0b7285"),
    ("A3", "Solana KOL", "Solana 专属地址；同车口径是「任意 3 人 + 钱闸」", "#2b8a3e"),
    ("B", "高门槛 / 待核验", "阈值 1 万 U，或名字还是「身份待核验 · 0x…」—— 基本不会响", "#c92a2a"),
    ("C", "辅助追踪（不单独弹）", "阈值 10 亿 U，只用来凑「同车人数」与身份判定", "#5f3dc4"),
    ("D", "已停用", "enabled = 0：留着记录，不再拉链上流水", "#868e96"),
]


#: Markdown 摘要表里的「会不会弹窗」一句话（GROUPS 里的 note 太长，表格会被撑宽）。
POPUP_NOTE = {
    "A1": "会弹（Elysium 族）",
    "A2": "会弹（EVM 多链）",
    "A3": "会弹（Solana）",
    "B": "基本不弹（1 万 U 门槛）",
    "C": "永不单独弹（只凑同车人数）",
    "D": "不监控（已停用）",
}


def money(value: float) -> str:
    if value >= AUX_THRESHOLD:
        return "仅辅助"
    if value >= 1000:
        return f"{value:,.0f}U"
    return f"{value:g}U"


def ago(ms: int | None, now: float) -> str:
    if not ms:
        return "—"
    days = (now - ms / 1000) / 86400
    if days < 1 / 24:
        return "刚刚"
    if days < 1:
        return f"{days * 24:.1f} 小时前"
    if days < 60:
        return f"{days:.1f} 天前"
    return f"{days / 30:.1f} 个月前"


def load_people(db_path: Path) -> list[dict]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    rows = [dict(row) for row in conn.execute("SELECT * FROM wallets")]
    now = time.time()
    week_ago = now - 7 * 86400
    activity: dict[str, dict] = {}
    for row in conn.execute(
        "SELECT wallet_address AS a, COUNT(*) AS n, MAX(observed_at) AS last_at,"
        " SUM(CASE WHEN observed_at >= ? THEN 1 ELSE 0 END) AS n7"
        " FROM events GROUP BY wallet_address",
        # ⚠️ `events.observed_at` 存的是**毫秒**，拿秒去比会恒真（第一版就这么错，
        # 「近 7 天」整列等于「累计」）。这里必须乘 1000。
        (int(week_ago * 1000),),
    ):
        activity[row["a"]] = {
            "events": int(row["n"] or 0),
            "events7d": int(row["n7"] or 0),
            "lastAt": int(row["last_at"] or 0),
        }
    conn.close()

    people: dict[str, dict] = {}
    for row in rows:
        address = row["address"]
        person = people.setdefault(address, {
            "address": address,
            "nickname": "",
            "sources": set(),
            "chains": {},          # chain -> {threshold, enabled}
            "activity": activity.get(address, {"events": 0, "events7d": 0, "lastAt": 0}),
        })
        if row["nickname"] and not person["nickname"]:
            person["nickname"] = row["nickname"]
        person["sources"].add(row["source_name"] or "")
        person["chains"][row["chain"]] = {
            "threshold": float(row["alert_threshold_usd"] or 0),
            "enabled": bool(row["enabled"]),
            "source": row["source_name"] or "",
        }
    for person in people.values():
        person["sources"] = sorted(s for s in person["sources"] if s)
        person["enabledChains"] = [
            chain for chain in CHAIN_ORDER
            if chain in person["chains"] and person["chains"][chain]["enabled"]
        ]
        person["allChains"] = [
            chain for chain in CHAIN_ORDER if chain in person["chains"]
        ]
        enabled_thresholds = [
            person["chains"][chain]["threshold"] for chain in person["enabledChains"]
        ]
        person["minEnabledThreshold"] = min(enabled_thresholds) if enabled_thresholds else None
    return list(people.values())


def disambiguate(people: list[dict]) -> None:
    """同名不同地址要能分开：CryptoCharming 有 3 个地址（EVM 1 个 + Solana 大/小仓）。

    取来源里最后那个括号（「…（大仓）」）当限定语，没有就用地址尾 4 位。
    """
    seen: dict[str, int] = {}
    for person in people:
        key = person["nickname"] or "(无名)"
        seen[key] = seen.get(key, 0) + 1
    for person in people:
        nickname = person["nickname"] or "(无名)"
        if seen.get(nickname, 0) < 2:
            continue
        qualifier = ""
        for source in person["sources"]:
            if "（" in source and source.endswith("）"):
                qualifier = source[source.rindex("（") + 1:-1].strip()
        if not qualifier:
            # 没有括号注解就按链族区分：cowboy 的 EVM / Solana 两条地址、
            # CryptoCharming 的 EVM 那条都属于这种。比甩一串地址尾号好读。
            chains = set(person["enabledChains"] or person["allChains"])
            if chains == {"solana"}:
                qualifier = "Solana"
            elif chains and "solana" not in chains:
                qualifier = "EVM"
        if not qualifier:
            qualifier = person["address"][-4:]
        person["nickname"] = f"{nickname}（{qualifier}）"


def classify(person: dict) -> str:
    enabled = person["enabledChains"]
    nickname = person["nickname"]
    if not enabled:
        return "D"
    if person["minEnabledThreshold"] >= AUX_THRESHOLD:
        return "C"
    if not nickname or nickname.startswith("身份待核验") or "公开钱包" in nickname:
        return "B"
    if person["minEnabledThreshold"] >= BIG_THRESHOLD:
        return "B"
    # 「用户点名过 Elysium 聪明钱」优先归 A1：这几个人在用户心里就是「Elysium 那几个」，
    # 但他们大多同时挂着 BSC（antiposition 300U），按链族硬分会把 Elysium 那层身份藏掉。
    if any(
        meta["enabled"] and "Elysium 聪明钱" in meta.get("source", "")
        for meta in person["chains"].values()
    ):
        return "A1"
    chains = set(enabled)
    if chains <= {"elysium"}:
        return "A1"
    if chains <= {"solana"}:
        return "A3"
    return "A2"


def chain_badges(person: dict) -> str:
    bits = []
    for chain in person["allChains"]:
        meta = person["chains"][chain]
        label = CHAIN_LABELS.get(chain, chain)
        if not meta["enabled"]:
            bits.append(
                f'<span class="chip chip-off" title="{label} 已停用">{label} · 停用</span>'
            )
            continue
        threshold = money(meta["threshold"])
        bits.append(f'<span class="chip">{label} <b>{threshold}</b></span>')
    return "".join(bits)


def chain_text(person: dict) -> str:
    """纯文本口径的「链 + 阈值」：``Elysium 100U / BSC 300U``（停用的链不写）。

    辅助地址（阈值 ≥1 亿）不逐个链写「仅辅助」—— 十条一样的话看着像刷屏，
    收成一句 ``仅辅助（BSC/ETH/Base）``。
    """
    enabled = [chain for chain in person["allChains"] if person["chains"][chain]["enabled"]]
    if not enabled:
        return ""
    if all(person["chains"][chain]["threshold"] >= AUX_THRESHOLD for chain in enabled):
        labels = "/".join(CHAIN_LABELS.get(chain, chain) for chain in enabled)
        return f"仅辅助（{labels}）"
    return " / ".join(
        f"{CHAIN_LABELS.get(chain, chain)} {money(person['chains'][chain]['threshold'])}"
        for chain in enabled
    )


def bucket_people(people: list[dict]) -> dict[str, list[dict]]:
    buckets: dict[str, list[dict]] = {key: [] for key, *_ in GROUPS}
    for person in people:
        buckets[classify(person)].append(person)
    for items in buckets.values():
        items.sort(key=lambda p: (-p["activity"]["events7d"], -p["activity"]["events"],
                                  p["nickname"] or "~"))
    return buckets


def build_text(buckets: dict[str, list[dict]]) -> str:
    """给 X 用的纯文本：一行一个钱包，``名字 | 链 阈值 | 完整地址``。

    一行一条是为了粘贴到 X 之后还能一句一句删 —— 分三行（名字/链/地址）粘过去
    就变成一坨，改起来得一行行找。
    """
    total = sum(len(items) for items in buckets.values())
    lines = [
        f"聪明钱监控名单 · {time.strftime('%Y-%m-%d')}",
        f"{total} 个地址在监控（一行一个：名字 | 链 阈值 | 地址）",
    ]
    for key, title, note, color in GROUPS:
        items = buckets[key]
        if not items:
            continue
        lines.append("")
        lines.append(f"【{key} · {title}｜{len(items)} 个】")
        for person in items:
            lines.append(
                f"{person['nickname'] or '(无名)'} | {chain_text(person) or '已停用'}"
                f" | {person['address']}"
            )
    return "\n".join(lines)


def build_markdown(buckets: dict[str, list[dict]], now: float | None = None) -> str:
    """Markdown 表格版：每个分组一张表，一行一个人。

    地址放**第二列**而不是最后一列 —— 贴到 Notion / 语雀里，地址那列最容易被挤到
    换行；放中间至少名字和统计还能对齐看。地址用反引号包住等宽显示。
    """
    now = now if now is not None else time.time()
    total = sum(len(items) for items in buckets.values())
    lines = [
        f"# 聪明钱监控名单 · {time.strftime('%Y-%m-%d')}",
        "",
        f"共 **{total}** 个地址（一人一行）。"
        "按「人（地址）」聚合：同一个人挂多条链只占一行，链与阈值写在同一格里。",
        "",
        "| 分组 | 数量 | 会不会弹窗 |",
        "| --- | ---: | --- |",
    ]
    for key, title, note, color in GROUPS:
        items = buckets[key]
        if not items:
            continue
        lines.append(f"| {key} · {title} | {len(items)} | {POPUP_NOTE.get(key, '')} |")
    lines.append("")

    for key, title, note, color in GROUPS:
        items = buckets[key]
        if not items:
            continue
        lines.append(f"## {key} · {title}（{len(items)}）")
        lines.append("")
        lines.append(note)
        lines.append("")
        lines.append("| 名字 | 地址 | 链 · 阈值 | 近 7 天 | 累计 | 最近动静 |")
        lines.append("| --- | --- | --- | ---: | ---: | --- |")
        for person in items:
            act = person["activity"]
            name = (person["nickname"] or "(无名)").replace("|", "\\|")
            lines.append(
                f"| {name} | `{person['address']}` | {chain_text(person) or '已停用'}"
                f" | {act['events7d'] or '—'} | {act['events'] or '—'}"
                f" | {ago(act['lastAt'], now)} |"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render(people: list[dict], buckets: dict[str, list[dict]], plain_text: str) -> str:
    now = time.time()
    enabled_rows = sum(1 for p in people for c in p["chains"].values() if c["enabled"])
    all_rows = sum(len(p["chains"]) for p in people)
    chain_counts: dict[str, int] = {}
    for person in people:
        for chain in person["enabledChains"]:
            chain_counts[chain] = chain_counts.get(chain, 0) + 1
    chain_text_summary = " · ".join(
        f"{CHAIN_LABELS.get(c, c)} {chain_counts[c]}" for c in CHAIN_ORDER if chain_counts.get(c)
    )

    sections = []
    for key, title, note, color in GROUPS:
        items = buckets[key]
        if not items:
            continue
        rows = []
        for person in items:
            act = person["activity"]
            silent = "row-silent" if not act["events"] else ""
            rows.append(
                f'<tr class="{silent}">'
                f'<td class="who"><span class="name" title="{html.escape(" / ".join(person["sources"]))}">'
                f'{html.escape(person["nickname"] or "(无名)")}</span>'
                # 地址**必须完整**（用户要发 X）：截断的地址贴出去等于废纸。
                f'<span class="addr">{html.escape(person["address"])}</span></td>'
                f'<td>{chain_badges(person)}</td>'
                f'<td class="num">{act["events7d"] or ""}</td>'
                f'<td class="num">{act["events"] or ""}</td>'
                f'<td class="when">{ago(act["lastAt"], now)}</td>'
                f"</tr>"
            )
        sections.append(f"""
  <section>
    <h2><span class="dot" style="background:{color}"></span>{html.escape(title)}
      <span class="count">{len(items)}</span></h2>
    <p class="note">{html.escape(note)}</p>
    <table>
      <thead><tr>
        <th>名字 / 地址</th><th>链 · 阈值</th><th>近 7 天</th><th>累计</th><th>最近动静</th>
      </tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
  </section>""")

    generated = time.strftime("%Y-%m-%d %H:%M")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>聪明钱监控名单 · {generated}</title>
<style>
  :root {{ --ink:#1a1a1f; --muted:#6b7280; --line:#e5e7eb; --bg:#f7f8fa; --card:#fff; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:28px 22px 60px; background:var(--bg); color:var(--ink);
    font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; }}
  .wrap {{ max-width:1180px; margin:0 auto; }}
  h1 {{ font-size:23px; margin:0 0 6px; letter-spacing:-.2px; }}
  .sub {{ color:var(--muted); font-size:13px; margin-bottom:20px; }}
  .stats {{ display:flex; gap:12px; flex-wrap:wrap; margin-bottom:18px; }}
  .stat {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
    padding:12px 18px; min-width:132px; }}
  .stat b {{ display:block; font-size:22px; line-height:1.2; }}
  .stat span {{ color:var(--muted); font-size:12px; }}
  .toolbar {{ display:flex; align-items:center; gap:12px; flex-wrap:wrap; margin:0 0 22px; }}
  .btn {{ border:1px solid #4b5563; background:#1f2937; color:#fff; border-radius:9px;
    padding:9px 16px; font-size:13.5px; cursor:pointer; }}
  .btn:hover {{ background:#111827; }}
  .btn.done {{ background:#15803d; border-color:#15803d; }}
  .tip {{ color:var(--muted); font-size:12.5px; }}
  details {{ margin-bottom:22px; background:var(--card); border:1px solid var(--line);
    border-radius:12px; padding:12px 16px; }}
  summary {{ cursor:pointer; color:#374151; font-size:13.5px; }}
  pre {{ margin:12px 0 0; padding:14px; background:#0f1115; color:#e5e7eb; border-radius:9px;
    font:12px/1.7 ui-monospace,Consolas,monospace; white-space:pre-wrap; word-break:break-all;
    max-height:420px; overflow:auto; }}
  section {{ background:var(--card); border:1px solid var(--line); border-radius:14px;
    padding:18px 20px 8px; margin-bottom:18px; }}
  h2 {{ font-size:16px; margin:0 0 4px; display:flex; align-items:center; gap:8px; }}
  .dot {{ width:9px; height:9px; border-radius:50%; display:inline-block; }}
  .count {{ margin-left:auto; font-weight:400; color:var(--muted); font-size:13px; }}
  .note {{ color:var(--muted); font-size:12.5px; margin:0 0 12px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; table-layout:fixed; }}
  th {{ text-align:left; font-weight:600; color:var(--muted); font-size:12px;
    padding:6px 8px; border-bottom:1px solid var(--line); white-space:nowrap; }}
  th:nth-child(1) {{ width:38%; }}
  th:nth-child(2) {{ width:34%; }}
  th:nth-child(3), th:nth-child(4) {{ width:7%; text-align:right; }}
  th:nth-child(5) {{ width:14%; }}
  td {{ padding:8px; border-bottom:1px solid #f1f2f4; vertical-align:top; }}
  tr:last-child td {{ border-bottom:none; }}
  .who {{ min-width:0; }}
  .name {{ font-weight:600; display:block; }}
  .addr {{ display:block; font-family:ui-monospace,Consolas,monospace; font-size:11.5px;
    color:#4b5563; line-height:1.45; word-break:break-all; user-select:all; }}
  .num {{ text-align:right; color:var(--muted); font-variant-numeric:tabular-nums; }}
  .when {{ color:var(--muted); white-space:nowrap; }}
  .chip {{ display:inline-block; background:#eef2ff; color:#3730a3; border-radius:6px;
    padding:1px 7px; font-size:11.5px; margin:1px 4px 1px 0; white-space:nowrap; }}
  .chip b {{ font-weight:700; }}
  .chip-off {{ background:#f3f4f6; color:#9ca3af; text-decoration:line-through; }}
  .row-silent .name, .row-silent .addr {{ color:#9ca3af; }}
  footer {{ color:var(--muted); font-size:12px; margin-top:26px; line-height:1.8; }}
  code {{ background:#f1f2f4; border-radius:4px; padding:1px 5px; font-size:12px; }}
</style></head>
<body><div class="wrap">
  <h1>聪明钱监控名单</h1>
  <div class="sub">生成于 {generated} · 数据源 <code>smart_money_monitor.sqlite</code>
    · 按「人（地址）」聚合，不按链拆行 · 地址均为完整值</div>

  <div class="stats">
    <div class="stat"><b>{len(people)}</b><span>独立地址</span></div>
    <div class="stat"><b>{len(buckets["A1"]) + len(buckets["A2"]) + len(buckets["A3"])}</b><span>会弹窗的 KOL</span></div>
    <div class="stat"><b>{len(buckets["C"])}</b><span>辅助追踪</span></div>
    <div class="stat"><b>{enabled_rows}/{all_rows}</b><span>链记录 启用/总计</span></div>
  </div>
  <div class="sub">启用的链：{html.escape(chain_text_summary)}</div>

  <div class="toolbar">
    <button class="btn" id="copy-btn">复制纯文本名单（可直接贴到 X）</button>
    <span class="tip" id="copy-tip">一行一个钱包：名字 | 链 阈值 | 完整地址</span>
  </div>
  <details>
    <summary>展开纯文本（共 {plain_text.count(chr(10)) + 1} 行，也可手动全选复制）</summary>
    <pre id="plain-text">{html.escape(plain_text)}</pre>
  </details>

{''.join(sections)}
  <footer>
    <b>分类口径</b>：A = 有真名且阈值 &lt; 1 万 U（会真的弹窗，分 Elysium / EVM / Solana 三族，
    因为同车口径不同）；B = 阈值 1 万 U 或名字仍是「身份待核验 · 0x…」（基本不会响）；
    C = 阈值 10 亿 U 的辅助地址，只凑同车人数，<b>永不单独弹窗</b>；D = 已停用。<br>
    <b>同车口径</b>：EVM 是「含核心钱包 ≥ 2 人」，Solana 不设核心、任意 3 人 + 钱闸。<br>
    <span style="color:#9ca3af">灰色行 = 一条成交都还没抓到过（地址可能不活跃或填错）。</span>
  </footer>
</div>
{COPY_SCRIPT}
</body></html>
"""


COPY_SCRIPT = """<script>
(function () {
  var btn = document.getElementById('copy-btn');
  var tip = document.getElementById('copy-tip');
  var pre = document.getElementById('plain-text');
  if (!btn || !pre) return;
  var reset = function (text, ok) {
    btn.textContent = text;
    btn.classList.toggle('done', !!ok);
    setTimeout(function () {
      btn.textContent = '复制纯文本名单（可直接贴到 X）';
      btn.classList.remove('done');
    }, 2200);
  };
  btn.addEventListener('click', function () {
    var text = pre.textContent || '';
    var done = function () { reset('已复制 ' + text.split('\\n').length + ' 行', true); };
    var fallback = function () {
      // file:// 下 clipboard API 可能被拒：退回到「选中 + execCommand」
      var range = document.createRange();
      range.selectNodeContents(pre);
      var sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      var ok = false;
      try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
      if (!ok && tip) tip.textContent = '自动复制被浏览器拦了：上面那段已选中，按 Ctrl/⌘+C 即可';
      reset(ok ? '已复制' : '请按 Ctrl/⌘+C', ok);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else {
      fallback();
    }
  });
})();
</script>"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="聪明钱监控名单整理（分类导出 HTML + 纯文本）")
    parser.add_argument("--open", action="store_true", help="生成后直接打开 HTML")
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--out", default=str(OUT_PATH))
    parser.add_argument("--text-out", default=str(TEXT_OUT_PATH))
    parser.add_argument("--md-out", default=str(MD_OUT_PATH))
    parser.add_argument("--no-text", action="store_true", help="不生成纯文本文件")
    parser.add_argument("--no-md", action="store_true", help="不生成 Markdown 表格")
    args = parser.parse_args(argv)

    people = load_people(Path(args.db))
    disambiguate(people)
    buckets = bucket_people(people)
    counts: dict[str, int] = {key: len(items) for key, items in buckets.items()}
    plain_text = build_text(buckets)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(people, buckets, plain_text), encoding="utf-8")

    text_path = ""
    if not args.no_text:
        text_file = Path(args.text_out)
        text_file.parent.mkdir(parents=True, exist_ok=True)
        # 纯文本一律 LF + UTF-8（Windows 记事本存成 CRLF 再粘到 X 会多出空行）
        text_file.write_bytes(plain_text.replace("\r\n", "\n").encode("utf-8"))
        text_path = str(text_file)

    md_path = ""
    if not args.no_md:
        md_file = Path(args.md_out)
        md_file.parent.mkdir(parents=True, exist_ok=True)
        markdown = build_markdown(buckets)
        md_file.write_bytes(markdown.replace("\r\n", "\n").encode("utf-8"))
        md_path = str(md_file)

    print(json.dumps({"html": str(out), "text": text_path, "md": md_path,
                      "people": len(people),
                      "counts": counts, "lines": plain_text.count("\n") + 1},
                     ensure_ascii=False, indent=2))
    if args.open:
        import os
        os.startfile(str(out))  # noqa: S606
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
