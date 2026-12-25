"""AES-GCM encryption of secrets at rest, keyed by a passphrase that is not stored with the data."""

import base64
import hashlib

from Cryptodome.Cipher import AES
from Cryptodome.Random import get_random_bytes

PREFIX = "enc:v1:"
MIN_PASSPHRASE = 16


class SecretBox:
    def __init__(self, passphrase: str, salt: bytes) -> None:
        self._key = hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)

    def seal(self, value: str, label: str) -> str:
        """``label`` binds the value to its column, so encrypted fields cannot be swapped around."""
        nonce = get_random_bytes(12)
        cipher = AES.new(self._key, AES.MODE_GCM, nonce=nonce)
        cipher.update(label.encode("utf-8"))
        data, tag = cipher.encrypt_and_digest(value.encode("utf-8"))
        return PREFIX + base64.b64encode(nonce + tag + data).decode("ascii")

    def open(self, value: str, label: str) -> str:
        """Raises ValueError for another key or damaged data."""
        raw = base64.b64decode(value[len(PREFIX):], validate=True)
        cipher = AES.new(self._key, AES.MODE_GCM, nonce=raw[:12])
        cipher.update(label.encode("utf-8"))
        return cipher.decrypt_and_verify(raw[28:], raw[12:28]).decode("utf-8")
