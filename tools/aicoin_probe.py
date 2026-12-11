"""AICoin 加密接口自查：这条通道为什么取不到热门榜（只读，不启动客户端）。

2026-12-11 起因：卡片显示「实时源不可用，展示 72 分钟前的缓存榜单」，但实时失败原因
只留在 `server.py` 的进程内状态里（`AICOIN_REST_FAILURE`），页面和 payload 都看不到。
这个脚本把同一套加密请求在进程外重放一遍，直接打印
**HTTP 状态 / 响应体 code 与 message / 解出来的榜单条数**。

用法：
    C:/Python314/python.exe tools/aicoin_probe.py
    C:/Python314/python.exe tools/aicoin_probe.py --token 9J5/...      # 手指定 token
    C:/Python314/python.exe tools/aicoin_probe.py --raw                # 连解密后的原文一起打

口径（与 server.py 保持一致，改那边记得同步）：
* 公钥 / 版本号 = `AICOIN_DEFAULT_PUBLIC_KEY` / `AICOIN_DEFAULT_PUBLIC_KEY_VERSION`；
* token 候选顺序 = 环境变量 → `.runtime-cache/aicoin_payload_token.txt` → 客户端
  localStorage/IndexedDB 的 leveldb → 客户端 Cookies（客户端在跑时 Cookies 通常是锁的，
  重新登录后真正能用的新 token 只在 leveldb 里，这段扫描不能省）；
* 外网走系统代理（`trust_env=True`），loopback 才用 `--noproxy`。
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD_TOKEN_PATH = ROOT / ".runtime-cache" / "aicoin_payload_token.txt"
URL = "https://vip-pcapi.aicoin.com/api/upgrade/billboard/getHotCoinHour"

PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAh9Ls/JGedqcIGK8CTWTL
eb2EKgrLBJ8UeSfAxdtBhz1Vj4taxw+C9HKk+R7lOQy1zZ5aQU/gKvh6PlxsyusF
phw1WpYZniYpLcLikxbi27qV1pFZAZQ/aKempNzsKZuI0QorMudH3gI2ejcMq80j
/lpnIOHRyHTR5sRuksaQH8j3aEQgijdVXmX+HNbTtZCU9v/H9WRNzlOrrXMB2baz
gDh6shXy9vp4o2/OHYefhtSy0xLCf92bRCNfbPil0w505KcM1XGmkRHIHqWTvWZH
N/I1TUNII7cvdjyk8OtDWX4qMzFoArFNeN6Ob11Ee6f0i2lmLkyi17yP4t6RB+4s
/wIDAQAB
-----END PUBLIC KEY-----"""
PUBLIC_KEY_VERSION = "1744770600"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) aicoin/2.16.4 Chrome/108.0.5359.215 "
    "Electron/22.3.27 Safari/537.36 AiCoin/2.16.4"
)


def app_data_dir() -> Path:
    return Path(os.environ.get("APPDATA", "")) / "AiCoin"


def cookie_tokens() -> dict[str, str]:
    """客户端 Cookies（只读复制一份再查，别锁住客户端正在写的库）。"""
    db_path = app_data_dir() / "Network" / "Cookies"
    if not db_path.exists():
        return {}
    tmp = Path(tempfile.gettempdir()) / f"aicoin_probe_{os.getpid()}.sqlite"
    values: dict[str, str] = {}
    try:
        tmp.write_bytes(db_path.read_bytes())
        conn = sqlite3.connect(str(tmp))
        try:
            for name, value, expires in conn.execute(
                "select name,value,expires_utc from cookies "
                "where name in ('aicoin_token','aicoin_session','access_token')"
            ):
                if not value:
                    continue
                stamp = (float(expires) / 1e6 - 11644473600) if expires else 0
                values[name] = value
                keep = time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp)) if stamp > 0 else "session"
                print(f"[cookie] {name:<16} len={len(value):<4} 过期 {keep}")
        finally:
            conn.close()
    except Exception as exc:  # 只读诊断：读不到就明说
        print(f"[cookie] 读失败：{type(exc).__name__}: {exc}")
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return values


TOKEN_PATTERNS = (
    rb'"token"\s*:\s*"([^"\\]{20,1000})"',
    rb'token["\x00\x01:=, ]{1,16}([A-Za-z0-9+/_=\-.]{20,1000})',
)


def leveldb_tokens() -> list[str]:
    """扫客户端 localStorage / IndexedDB 的 leveldb，捡登录后写入的新 token。

    2026-12-11 的教训：探针原来不扫这里，只试「环境变量 → 旧 token 文件 →
    被锁住的 Cookies」，于是用户明明重新登录了，探针还一直报 login required，
    而服务端（``server.aicoin_token_candidates()`` 里有这段扫描）早就通了。
    诊断工具必须和服务端同一套口径，否则查出来的结论是反的。
    """
    out: list[str] = []
    data_dir = app_data_dir()
    for root in (
        data_dir / "Local Storage" / "leveldb",
        data_dir / "IndexedDB" / "file__0.indexeddb.leveldb",
    ):
        if not root.exists():
            continue
        for path in root.glob("*"):
            if path.suffix.lower() not in {".ldb", ".log"}:
                continue
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            for pattern in TOKEN_PATTERNS:
                for match in re.finditer(pattern, raw):
                    token = match.group(1).decode("utf-8", errors="ignore").strip()
                    if 20 <= len(token) <= 1000:
                        out.append(token)
    return out


def token_candidates_labelled() -> list[tuple[str, str]]:
    """按服务端的顺序收集候选，并记住每个 token 是从哪儿来的。"""
    out: list[tuple[str, str]] = []
    for name in ("AICOIN_PAYLOAD_TOKEN", "AICOIN_TOKEN", "AICOIN_AUTH_TOKEN", "AICOIN_WEB_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            out.append((value, f"环境变量 {name}"))
    try:
        cached = PAYLOAD_TOKEN_PATH.read_text(encoding="utf-8").strip()
        if 20 <= len(cached) <= 1000:
            out.append((cached, "aicoin_payload_token.txt"))
    except OSError:
        pass
    for value in leveldb_tokens():
        out.append((value, "leveldb"))
    cookies = cookie_tokens()
    for name in ("aicoin_token", "aicoin_session", "access_token"):
        if value := cookies.get(name):
            out.append((value, f"cookie {name}"))
    unique: list[tuple[str, str]] = []
    seen: set[str] = set()
    for value, origin in out:
        if value and value not in seen:
            unique.append((value, origin))
            seen.add(value)
    return unique


def token_candidates() -> list[str]:
    return [value for value, _ in token_candidates_labelled()]


def encrypt_body(body: dict) -> tuple[dict[str, str], bytes, bytes]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    key_seed = os.urandom(16)
    iv_seed = os.urandom(8)
    key_text = key_seed.hex()
    iv_text = iv_seed.hex()
    aes_key = key_text.encode("utf-8")
    aes_iv = iv_seed + b"\x00" * 8

    padder = PKCS7(128).padder()
    plain = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    padded = padder.update(plain) + padder.finalize()
    encryptor = Cipher(algorithms.AES(aes_key), modes.CBC(aes_iv)).encryptor()
    encrypted = encryptor.update(padded) + encryptor.finalize()

    public = serialization.load_pem_public_key(PUBLIC_KEY.encode("utf-8"))
    return (
        {
            "p": base64.b64encode(encrypted).decode("ascii"),
            "k": base64.b64encode(public.encrypt(key_text.encode("utf-8"), asym_padding.PKCS1v15())).decode("ascii"),
            "v": PUBLIC_KEY_VERSION,
            "iv": base64.b64encode(public.encrypt(iv_text.encode("utf-8"), asym_padding.PKCS1v15())).decode("ascii"),
        },
        aes_key,
        aes_iv,
    )


def decrypt_response(response: requests.Response, aes_key: bytes, aes_iv: bytes):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    envelope = response.json()
    data = envelope.get("data") if isinstance(envelope, dict) else None
    if not isinstance(data, str):
        return envelope
    decryptor = Cipher(algorithms.AES(aes_key), modes.CBC(aes_iv)).decryptor()
    raw = decryptor.update(base64.b64decode(data)) + decryptor.finalize()
    # 必须复用同一个 unpadder：拆成两个实例时，第一个吃掉了全部密文、
    # 第二个手里没数据，finalize() 必然抛 Invalid padding bytes。
    # 这条 bug 只在「真的拿到加密响应」时才暴露（data=null 的 login required
    # 走的是上面那条 early return），所以 2026-12-11 一直误报「token 不对」。
    unpadder = PKCS7(128).unpadder()
    raw = unpadder.update(raw) + unpadder.finalize()
    if response.headers.get("decompress"):
        try:
            raw = gzip.decompress(bytes.fromhex(raw.decode("ascii")))
        except Exception:
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"text": text}


def hot_rows(root) -> tuple[int, str]:
    """同 server.aicoin_hot_items_from_root + aicoin_response_message 的口径。"""
    items: list = []
    if isinstance(root, list):
        items = root
    elif isinstance(root, dict):
        if isinstance(root.get("list"), list):
            items = root["list"]
        else:
            data = root.get("data")
            if isinstance(data, list):
                items = data
            elif isinstance(data, dict):
                for key in ("list", "items", "records", "hot"):
                    if isinstance(data.get(key), list):
                        items = data[key]
                        break
    message = ""
    if isinstance(root, dict):
        for key in ("message", "msg", "status", "code"):
            if root.get(key) not in (None, ""):
                message = str(root.get(key))[:160]
                break
        else:
            message = ",".join(list(root.keys())[:8])
    return len(items), message


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AICoin 加密热门榜接口自查（只读）")
    parser.add_argument("--token", default="", help="指定一个 token（默认自动收集）")
    parser.add_argument("--size", type=int, default=10)
    parser.add_argument("--raw", action="store_true", help="打印解密后的原文（截断 1200 字）")
    args = parser.parse_args(argv)

    if args.token:
        tokens = [(args.token, "命令行 --token")]
    else:
        tokens = token_candidates_labelled()
    print(f"[token] 候选 {len(tokens)} 个")
    for index, (_, origin) in enumerate(tokens, 1):
        print(f"    {index}. 来源 {origin}")
    if not tokens:
        print("没有任何 token：客户端没登录过、也没有 aicoin_payload_token.txt / leveldb 登录态")
        return 2

    body_base = {
        "size": args.size,
        "page": 1,
        "currency": os.environ.get("AICOIN_CURRENCY", "usd").lower(),
        "keyWord": "",
        "customGroupIds": [],
        "lan": os.environ.get("AICOIN_LANGUAGE", "cn"),
        "pc_client": os.environ.get("AICOIN_PC_CLIENT", "Windows x64"),
        "pc_client_version": os.environ.get("AICOIN_PC_CLIENT_VERSION", "2.16.4"),
    }
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "User-Agent": USER_AGENT,
        "compress": "1",
        "Referer": "",
    }
    session = requests.Session()
    session.trust_env = True  # 外网必须吃系统代理

    for index, (token, origin) in enumerate(tokens[:8], 1):
        body = {**body_base, "token": token}
        payload, aes_key, aes_iv = encrypt_body(body)
        started = time.time()
        try:
            response = session.post(URL, json=payload, headers=headers, timeout=10)
        except Exception as exc:
            print(f"[{index}] 请求异常 {type(exc).__name__}: {str(exc)[:200]}（来源 {origin}）")
            continue
        elapsed = time.time() - started
        print(f"[{index}] HTTP {response.status_code} · {elapsed:.2f}s · token …{token[-8:]}（来源 {origin}）")
        if response.status_code != 200:
            print(f"    body {response.text[:200]}")
            continue
        try:
            root = decrypt_response(response, aes_key, aes_iv)
        except Exception as exc:
            print(f"    解密失败 {type(exc).__name__}: {str(exc)[:200]}")
            continue
        count, message = hot_rows(root)
        print(f"    rows={count} message={message}")
        if args.raw:
            print("    raw " + json.dumps(root, ensure_ascii=False)[:1200])
        if count:
            print("    ✅ 这条通道是通的；页面还显示「实时源不可用」就说明是缓存/兜底那边的问题")
            return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
