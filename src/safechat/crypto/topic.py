"""Group topic key derivation (SPEC F4 / PLAN T5).

Topic key = HKDF-SHA256(IKM = password, salt = topic name,
info = TOPIC_KDF_INFO) -> 32 bytes, used as the AES-256-GCM key for
gossipsub topic payloads (T8).

Documented limitation (SPEC §4): a shared topic key means no forward
secrecy and no key rotation in v1; the password is shared out of band.
"""

from __future__ import annotations

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from safechat.config import TOPIC_KDF_INFO

TOPIC_KEY_LEN = 32


def derive_topic_key(topic: str, password: str) -> bytes:
    """Derive the 32-byte topic key from topic name + password."""
    if not topic:
        raise ValueError("topic must be non-empty")
    if not password:
        raise ValueError("password must be non-empty")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=TOPIC_KEY_LEN,
        salt=topic.encode("utf-8"),
        info=TOPIC_KDF_INFO,
    ).derive(password.encode("utf-8"))
