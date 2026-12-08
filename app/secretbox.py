"""密钥的静态加密 + API 侧打码。

目的不是防住已经拿到数据目录的人（key 文件一起拿走就解密了），而是：
`/data/pipeline.db` 被拷走、被备份到别处、或误发给别人时，里面不再是一串
可以直接用的 DeepL / OpenAI key；同时给 API 层一个统一的打码工具，让
「AI 用 token 读配置」永远拿到 `********` 而不是明文。

实现只用标准库：HMAC-SHA256 派生两支密钥，SHA256-CTR 流加密，再做
encrypt-then-MAC。容器里不多装一个包。

存储格式：``enc1:`` + base64(nonce16 || tag16 || ciphertext)。
老数据（没有前缀）当明文读，下次保存自动加密。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
from pathlib import Path

from .config import DATA_DIR

PREFIX = "enc1:"
MASK = "********"
_KEY_LOCK = threading.Lock()
_key_cache: dict[str, bytes] = {}


def _key_path() -> Path:
    return Path(os.getenv("SECRET_KEY_FILE", str(DATA_DIR / "secret.key")))


def _load_key() -> bytes:
    path = _key_path()
    cached = _key_cache.get(str(path))
    if cached:
        return cached
    with _KEY_LOCK:
        cached = _key_cache.get(str(path))
        if cached:
            return cached
        try:
            raw = path.read_bytes()
        except OSError:
            raw = b""
        if len(raw) != 32:
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = secrets.token_bytes(32)
            path.write_bytes(raw)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        _key_cache[str(path)] = raw
        return raw


def _derive(master: bytes, purpose: bytes) -> bytes:
    return hmac.new(master, purpose, hashlib.sha256).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha256(key + nonce + counter.to_bytes(8, "big")).digest())
        counter += 1
    return bytes(out[:length])


def encrypt(text: str) -> str:
    """明文 -> ``enc1:...``。空串和已加密的串原样返回。"""
    if not text or text.startswith(PREFIX):
        return text
    master = _load_key()
    nonce = secrets.token_bytes(16)
    raw = text.encode("utf-8")
    body = bytes(a ^ b for a, b in zip(raw, _keystream(_derive(master, b"enc"), nonce, len(raw))))
    tag = hmac.new(_derive(master, b"mac"), nonce + body, hashlib.sha256).digest()[:16]
    return PREFIX + base64.b64encode(nonce + tag + body).decode("ascii")


def decrypt(text: str) -> str:
    """解不开返回空串：坏数据不能让整个设置页打不开。"""
    if not text or not text.startswith(PREFIX):
        return text
    try:
        blob = base64.b64decode(text[len(PREFIX):])
        nonce, tag, body = blob[:16], blob[16:32], blob[32:]
        master = _load_key()
        expected = hmac.new(_derive(master, b"mac"), nonce + body, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, expected):
            return ""
        plain = bytes(a ^ b for a, b in zip(body, _keystream(_derive(master, b"enc"), nonce, len(body))))
        return plain.decode("utf-8")
    except Exception:  # noqa: BLE001 - 任何解码异常都当作「没有这个密钥」
        return ""


def is_encrypted(value: str) -> bool:
    return bool(value) and value.startswith(PREFIX)


def mask(value: str) -> str:
    """API 返回用的占位符：有值就是一串星号，没值就是空串。"""
    return MASK if value else ""
