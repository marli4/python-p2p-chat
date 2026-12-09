from __future__ import annotations

import getpass
import hashlib
import hmac
import json
import os
import secrets
import sys
from pathlib import Path
from typing import BinaryIO

AUTH_FILENAME = "auth.json"
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
MIN_PASSWORD_LEN = 4
MAX_AUTH_ATTEMPTS = 3


def _restrict_permissions(path: Path, is_dir: bool = False) -> None:
    """Restrict profile files/directories to the current OS user on POSIX systems."""
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


def _derive_hash(
    password: str,
    salt: bytes,
    n: int = SCRYPT_N,
    r: int = SCRYPT_R,
    p: int = SCRYPT_P,
) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=64 * 1024 * 1024,
        dklen=SCRYPT_DKLEN,
    )


def has_profile_auth(data_dir: Path) -> bool:
    return (data_dir / AUTH_FILENAME).is_file()


def set_profile_password(data_dir: Path, password: str) -> None:
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters")

    data_dir.mkdir(parents=True, exist_ok=True)
    _restrict_permissions(data_dir, is_dir=True)

    salt = secrets.token_bytes(16)
    dk = _derive_hash(password, salt)
    record = {
        "version": 1,
        "algo": "scrypt",
        "n": SCRYPT_N,
        "r": SCRYPT_R,
        "p": SCRYPT_P,
        "salt": salt.hex(),
        "hash": dk.hex(),
    }

    auth_path = data_dir / AUTH_FILENAME
    tmp_path = data_dir / f"{AUTH_FILENAME}.tmp"
    tmp_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    _restrict_permissions(tmp_path)
    tmp_path.replace(auth_path)
    _restrict_permissions(auth_path)


def verify_profile_password(data_dir: Path, password: str) -> bool:
    auth_path = data_dir / AUTH_FILENAME
    try:
        record = json.loads(auth_path.read_text(encoding="utf-8"))
        if record.get("algo") != "scrypt":
            return False
        salt = bytes.fromhex(str(record["salt"]))
        expected_hash = bytes.fromhex(str(record["hash"]))
        n = int(record["n"])
        r = int(record["r"])
        p = int(record["p"])
    except Exception:
        return False

    actual_hash = _derive_hash(password, salt, n=n, r=r, p=p)
    return hmac.compare_digest(actual_hash, expected_hash)


def authorize_profile(data_dir: Path, profile_name: str) -> None:
    """Verify password for an existing profile, or require setting one on first use."""
    if has_profile_auth(data_dir):
        _restrict_permissions(data_dir, is_dir=True)
        for attempt in range(1, MAX_AUTH_ATTEMPTS + 1):
            password = getpass.getpass(f"Enter password for profile '{profile_name}': ")
            if verify_profile_password(data_dir, password):
                return
            remaining = MAX_AUTH_ATTEMPTS - attempt
            if remaining > 0:
                print(
                    f"Incorrect password ({remaining} attempt(s) remaining).",
                    file=sys.stderr,
                )
        raise PermissionError(f"Authorization failed for profile '{profile_name}'.")

    # New profile or legacy unprotected profile
    is_legacy = (data_dir / "chat.db").exists() or (data_dir / "keystore").exists()
    if is_legacy:
        print(f"Profile '{profile_name}' has no password yet. Set a password to protect it.")
    else:
        print(f"Creating new profile '{profile_name}'.")

    for _ in range(MAX_AUTH_ATTEMPTS):
        pw1 = getpass.getpass(f"Set password (min {MIN_PASSWORD_LEN} chars): ")
        if len(pw1) < MIN_PASSWORD_LEN:
            print(f"Password must be at least {MIN_PASSWORD_LEN} characters.", file=sys.stderr)
            continue
        pw2 = getpass.getpass("Confirm password: ")
        if not hmac.compare_digest(pw1, pw2):
            print("Passwords do not match. Try again.", file=sys.stderr)
            continue
        set_profile_password(data_dir, pw1)
        print(f"Profile '{profile_name}' password saved.")
        return

    raise PermissionError(f"Failed to initialize password for profile '{profile_name}'.")

class ProfileLock:
    """Prevents multiple sessions from using the same local profile simultaneously."""

    def __init__(self, lock_path: Path, profile_name: str) -> None:
        self._lock_path = lock_path
        self._profile_name = profile_name
        self._fp: BinaryIO | None = None

    def acquire(self) -> None:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = open(self._lock_path, "a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                fp.seek(0, os.SEEK_END)
                if fp.tell() == 0:
                    fp.write(b"\0")
                    fp.flush()
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fp.close()
            raise RuntimeError(
                f"Profile '{self._profile_name}' is already active in another session."
            ) from exc
        self._fp = fp

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fp.close()
            self._fp = None

    def __enter__(self) -> ProfileLock:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()