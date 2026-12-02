"""叙事气泡「认错容器」的回归探针（假推特监控面板 + 真桥接，不依赖 GMGN 登录态）。

背景（2026-12-02，用户两张截图「这个叙事怎么出现在了旁边的 X 监控里了」）：
GMGN 右侧的「推特监控 / TG监控」是**右侧 fixed 浮层**，里面是一条条推文。深扫认浮层
只有两个条件 ——「fixed/absolute 或 class 带 tooltip/popover」+「文字里有 AI 词」。
面板里某条推文/某个按钮带 `AI 分析` 就满足了 → 整个面板被认成叙事气泡 →
`findTextNode()` 挑中**第一张推文的正文** → `innerHTML = ''` 整块清掉，换成
`【GIGA X 叙事 · 扫链猫】…`。用户看到的就是「推文正文消失、浮层左边缘还压在 K 线上」。

修法（三道闸，见 isBlurbShaped / isNarrativeRoot）：
  ① 只读：气泡里不会有 input/textarea/[role=switch]/[role=tab]（信息流面板一定有）
  ② 不大：气泡整块文字 ≤ 1000 字（正文一段 + 页脚一句）
  ③ 有页脚 `免责声明：人工智能生成内容，投资前请自行研究。` —— 它唯一的身份特征
`findFloatingRoots()` 末尾还有**自愈**：形状已不像气泡的老 root，把原文还回去。

本探针在一个假页面上同时摆两样东西：
  · `#tweet-panel`  fixed 的信息流面板：带一个开关 + 一条推文，推文里有个
    `AI 分析这条推文内容` 的叶子（正是把它骗成浮层的那句），**没有免责声明页脚**
  · `#fake-bubble` 真气泡：正文 + GMGN 那句免责声明页脚
断言：真气泡**必须**被替换成 GIGA X 叙事；面板里那条推文**一个字都不能动**。

用法：
    C:/Python314/python.exe tools/gigax_float_scope_check.py          # 期望 PASS
    C:/Python314/python.exe tools/gigax_float_scope_check.py --old    # 必须复现（推文正文被改写）

`--old` 把三道闸和自愈全部拆掉（其余一字不改），所以：
    · 新版必须 tweet 没变 + bubble 变了
    · 旧版必须 tweet 变了 —— 否则说明这个探针没真的测到那个 bug，不能拿它当验收
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gmgn_dom_probe import Mcp, unwrap   # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USERSCRIPT = os.path.join(ROOT, "tools", "gmgn-gigax-narrative.user.js")
OUT_JS = r"C:\gmgn-probe\js\float_scope.js"

# 桥接里有叙事的币（和 gigax_flicker_check.py 用同一个，保证真能取到正文）
CA_SHOWN = "9hjBLBrc7WZW2H8UQvBAvG5WiTZotXUv2Bdcn4f4pump"

# 旧版语义：把三道闸 + 自愈拆掉，其余一字不改
OLD_PATCHES = [
    # ① hint-class 路径
    ("if (isVisible(el) && looksLikeAIFloat(el) && isNarrativeRoot(el)) roots.add(el);",
     "if (isVisible(el) && looksLikeAIFloat(el)) roots.add(el);"),
    # ② 深扫路径
    ("        if (!isNarrativeRoot(fr)) return;",
     "        // OLD: 深扫不再要求页脚免责声明"),
    # ③ 出列过滤
    ("      && !(el.closest && el.closest('#gigax-kw-panel')) && isNarrativeRoot(el));",
     "      && !(el.closest && el.closest('#gigax-kw-panel')));"),
    # ④ maskNative 写入前闸
    ("    if (!isNarrativeRoot(root)) return false;\n    const node = nodeOf(root);",
     "    const node = nodeOf(root);"),
    # ⑤ renderNarrative 写入前闸
    ("    if (!isNarrativeRoot(root)) { warn('容器不像叙事气泡，拒绝写入'); return false; }\n", ""),
    # ⑥ 自愈（否则认错的容器会被立刻还原，复现不出来）
    ("        if (isBlurbShaped(el)) return;",
     "        return;   // OLD: 不做自愈"),
]

SHIMS = r"""
  window.__reqs = [];
  try { for (const k of Object.keys(localStorage)) if (k.startsWith('gm_')) localStorage.removeItem(k); } catch (e) {}
  const __ls = window.localStorage;
  window.GM_getValue = (k, d) => { try { const v = __ls.getItem('gm_' + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } };
  window.GM_setValue = (k, v) => { try { __ls.setItem('gm_' + k, JSON.stringify(v)); } catch (e) {} };
  window.GM_registerMenuCommand = () => {};
  window.GM_xmlhttpRequest = (o) => {
    window.__reqs.push(String(o.url));
    fetch(o.url, { cache: 'no-store' }).then(r => r.text()).then(t => {
      if (o.onload) o.onload({ responseText: t, status: 200, readyState: 4 });
    }).catch(e => { if (o.onerror) o.onerror(e); });
    return { abort() {} };
  };
"""

FIXTURE = r"""
  const CA = '__CA__';
  const SECS = __SECS__;

  const wrap = document.createElement('div');
  wrap.style.cssText = 'position:fixed;inset:0;z-index:2147483000;background:#111;';
  wrap.innerHTML = `
    <!-- 指针要落在这张卡上：气泡/面板都靠它取址 -->
    <div data-trenches-token-address="${CA}" data-trenches-token-chain="sol" data-trenches-token-key="${CA}-sol"
         style="position:absolute;left:200px;top:200px;width:320px;height:140px;z-index:1;background:#1b1b22;color:#eee;font-size:14px;">
      <a href="/sol/token/${CA}" style="color:#8cf;">SHOWNCOIN</a>
      <span style="font-size:12px;">$12.3万 +4.5%</span>
    </div>

    <!-- ① 假「推特监控」面板：fixed、带开关、推文里带 AI 词、没有免责声明 -->
    <div id="tweet-panel" class="tweet-monitor-panel"
         style="position:fixed;right:0;top:0;width:380px;height:600px;z-index:60;background:#0d0d14;border-left:1px solid #333;overflow:auto;">
      <div style="display:flex;gap:8px;padding:8px;color:#aaa;font-size:12px;">
        <span>我的</span><span>精选</span><span>推荐</span>
        <span role="switch" aria-checked="false" style="margin-left:auto;">只看CA</span>
      </div>
      <div id="tweet-1" style="padding:10px;border-top:1px solid #222;">
        <div style="color:#ccc;font-size:12px;">@HyperliquidNews · 2.57万粉丝 · 17s</div>
        <div class="tweet-body" style="color:#eee;font-size:13px;line-height:1.5;">新的 HIP-3 股票代码 @tradexyz 以 539.54 HYPE（36,033 美元）的价格买入了 $WULF 股票代码，这是一条原本应该显示在推特监控里的推文正文。</div>
        <div style="color:#666;font-size:11px;margin-top:6px;">AI 分析这条推文内容</div>
      </div>
      <div id="tweet-2" style="padding:10px;border-top:1px solid #222;">
        <div style="color:#ccc;font-size:12px;">@BNBCHAIN · 390万粉丝 · 18s</div>
        <div class="tweet-body" style="color:#eee;font-size:13px;line-height:1.5;">回复 @joaopkury：第二条推文，用来把面板撑成「信息流」，别让它看起来像一个小气泡。</div>
      </div>
    </div>

    <!-- ② 真气泡：正文 + GMGN 那句免责声明页脚（唯一身份特征），盖在指针上方 -->
    <div id="fake-bubble" class="tooltip-pop"
         style="position:fixed;left:210px;top:210px;width:420px;height:300px;z-index:80;background:#101018;border:1px solid #333;padding:14px;">
      <div style="color:#eee;font-size:16px;font-weight:700;margin-bottom:8px;">SHOWNCOIN</div>
      <div class="narr-body" style="font-size:11px;line-height:1.4;color:#ccc;">这是 GMGN 原生生成的一段代币介绍占位文字，用来模拟浮层正文节点。它没有任何锚点词，长度也够长，所以脚本应该把它当成要替换的那一段。</div>
      <div class="narr-law" style="color:#666;font-size:10px;margin-top:10px;">免责声明：人工智能生成内容，投资前请自行研究。</div>
    </div>`;
  document.body.appendChild(wrap);
  document.body.style.overflow = 'hidden';

  // 指针落在卡片上（脚本的 lastPointer 只认 mousemove），并让它记住 hover 的是这张卡
  const P = { x: 220, y: 215 };
  for (const t of [document, wrap]) {
    t.dispatchEvent(new MouseEvent('mousemove', { clientX: P.x, clientY: P.y, bubbles: true }));
  }
  const card = document.querySelector('[data-trenches-token-address]');
  card.dispatchEvent(new MouseEvent('mouseover', { clientX: P.x, clientY: P.y, bubbles: true }));

  const txt = (sel) => {
    const el = document.querySelector(sel);
    return el ? (el.innerText || '').replace(/\s+/g, ' ').trim() : null;
  };
  const snap = () => ({
    tweet: txt('#tweet-1 .tweet-body'),
    tweet2: txt('#tweet-2 .tweet-body'),
    bubble: txt('#fake-bubble .narr-body'),
    panelAlive: !!document.querySelector('#tweet-panel'),
  });

  return new Promise(resolve => {
    setTimeout(() => {
      const reqs = window.__reqs || [];
      const ev = (name) => reqs.filter(u => u.includes('_diag?ev=' + name)).length;
      resolve(JSON.stringify({
        final: snap(),
        renders: ev('render'),
        nodetect: ev('nodetect'),
        narratives: reqs.filter(u => u.includes('/narrative?')).length,
        secs: SECS,
      }, null, 1));
    }, SECS * 1000);
  });
"""


def build_js(src: str, secs: int) -> str:
    body = ('() => {\n' + SHIMS + '\n' + src + '\n' + FIXTURE + '\n}\n')
    return body.replace('__CA__', CA_SHOWN).replace('__SECS__', str(secs))


def main():
    ap = argparse.ArgumentParser(description="叙事气泡认错容器的回归探针（假推特监控面板 + 真气泡）")
    ap.add_argument("--old", action="store_true", help="拆掉三道闸与自愈，复现「推文正文被改写」")
    ap.add_argument("--secs", type=int, default=14, help="观察窗口（秒）")
    ap.add_argument("--url", default="http://127.0.0.1:8765/api/gigax/_diag?ev=fixture",
                    help="必须与桥接同源；用 /api/gigax/_diag 这种「干净 404 文本页」")
    a = ap.parse_args()

    src = open(USERSCRIPT, encoding="utf-8").read()
    if a.old:
        for old, new in OLD_PATCHES:
            if old not in src:
                raise SystemExit("补丁没打上（源码变了？）：" + old[:70])
            src = src.replace(old, new, 1)

    os.makedirs(os.path.dirname(OUT_JS), exist_ok=True)
    with open(OUT_JS, "w", encoding="utf-8") as f:
        f.write(build_js(src, a.secs))
    print(f"[fixture] {'OLD(无闸)' if a.old else 'CURRENT'} → {OUT_JS}")

    m = Mcp()
    try:
        m.init()
        m.call("navigate_page", {"pageId": 1, "url": a.url, "timeout": 60000})
        time.sleep(2)
        print("[probe] 注入脚本 + 假面板/假气泡，观察", a.secs, "秒…")
        out = unwrap(m.call("evaluate_script", {
            "pageId": 1,
            "function": open(OUT_JS, encoding="utf-8").read(),
        }, timeout=a.secs + 120))
    finally:
        m.close()

    data = out if isinstance(out, dict) else json.loads(out)
    print(json.dumps(data, ensure_ascii=False, indent=1))

    final = data.get("final") or {}
    tweet = final.get("tweet") or ""
    tweet2 = final.get("tweet2") or ""
    bubble = final.get("bubble") or ""
    tweet_dirty = "GIGA X" in tweet or "GIGA X" in tweet2
    bubble_ok = "GIGA X 叙事" in bubble

    ok = True
    if not final.get("panelAlive"):
        print("!! 面板整个不见了（innerHTML 被清到根上了？）")
        ok = False
    if a.old:
        if not tweet_dirty:
            print("!! 旧语义没复现「推文正文被改写」—— 探针没测到那个 bug，别拿它当验收")
            ok = False
    else:
        if tweet_dirty:
            print("!! 推特监控面板里的推文被改写了（GIGA X 叙事写进了别人面板）")
            ok = False
        if not bubble_ok:
            print("!! 真气泡没被替换 —— 闸收得太紧了，叙事会整块不显示")
            ok = False
    print(("PASS" if ok else "FAIL")
          + f"  tweetDirty={tweet_dirty} bubble={bubble_ok} renders={data.get('renders')}")
    print("  tweet:", (tweet or "")[:50])
    print("  bubble:", (bubble or "")[:50])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
