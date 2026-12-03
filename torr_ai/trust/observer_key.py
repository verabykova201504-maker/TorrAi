"""R12: независимый Ed25519-ключ наблюдателя.

Ключ создаётся и хранится локально (``trust/observer_key.key``) и **не**
выводится из ``mesh_secret``. Публичный ключ публикуется в ``/v1/node/info``
должен быть явно закреплён получателем (``observer=HEX``), иначе аттестация
отвергается. Старые аттестации на ключах из ``mesh_secret`` остаются
совместимыми только в режиме доверия ``secret``.
"""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path

try:
    from nacl.exceptions import BadSignatureError
    from nacl.signing import SigningKey, VerifyKey

    HAS_NACL = True
except ImportError:  # pragma: no cover
    HAS_NACL = False
    SigningKey = VerifyKey = None  # type: ignore
    BadSignatureError = Exception  # type: ignore

_PUBLIC_HEX_LENGTH = 64


def is_public_hex(value: object) -> bool:
    """Проверить, что значение — 64 шестнадцатеричных символа Ed25519-ключа."""
    text = str(value or "").strip().lower()
    if len(text) != _PUBLIC_HEX_LENGTH:
        return False
    try:
        bytes.fromhex(text)
    except ValueError:
        return False
    return True


def node_id_for_pubkey(public_hex: str) -> str:
    """R26: самосертифицирующийся node_id = `n-` + первые 16 hex SHA-256(pubkey)."""
    if not is_public_hex(public_hex):
        return ""
    return "n-" + hashlib.sha256(bytes.fromhex(public_hex.strip().lower())).hexdigest()[:16]


class ObserverKey:
    """Постоянный локальный Ed25519-ключ для подписи наблюдений репутации."""

    def __init__(self, key_path: str | Path) -> None:
        if not HAS_NACL:
            raise RuntimeError("PyNaCl нужен для независимых ключей наблюдателя")
        self.key_path = Path(key_path)
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        if self.key_path.exists():
            raw = bytes.fromhex(self.key_path.read_text(encoding="utf-8").strip())
            if len(raw) != 32:
                raise ValueError(f"некорректный ключ наблюдателя: {self.key_path}")
        else:
            raw = SigningKey.generate().encode()
            self.key_path.write_text(raw.hex(), encoding="utf-8")
            try:
                self.key_path.chmod(0o600)
            except OSError:
                pass
        self.signing_key = SigningKey(raw)
        self.public_hex = bytes(self.signing_key.verify_key).hex()

    def sign(self, payload: bytes) -> str:
        return base64.b64encode(self.signing_key.sign(payload).signature).decode("ascii")

    @staticmethod
    def verify(public_hex: str, payload: bytes, signature: str) -> bool:
        if not is_public_hex(public_hex):
            return False
        try:
            VerifyKey(bytes.fromhex(public_hex)).verify(
                payload, base64.b64decode(signature, validate=True)
            )
            return True
        except (BadSignatureError, ValueError, TypeError):
            return False
