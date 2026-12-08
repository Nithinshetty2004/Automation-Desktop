import hashlib
import hmac
import time
from enum import Enum

KDF = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}


class Level(str, Enum):
    ADMIN = "admin"      # change SYSTEM_ID
    SYSTEM = "system"    # delete in the downloads folder (one key per system id)
    MASTER = "master"    # all protected application operations and workspace folders


def normalize(code):
    return "".join(str(code).split()).replace("-", "").upper()


def hash_code(code, salt=None):
    import os

    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(normalize(code).encode(), salt=salt, **KDF)
    return {"salt": salt.hex(), "hash": digest.hex()}


def _matches(code, record):
    if not code or not record:
        return False
    digest = hashlib.scrypt(normalize(code).encode(), salt=bytes.fromhex(record["salt"]), **KDF)
    return hmac.compare_digest(digest.hex(), record["hash"])


class LocalBackend:
    """Checks codes against hashes compiled into the app. A Mongo backend can replace this later."""

    def __init__(self, data=None):
        if data is None:
            from . import access_data

            data = access_data.DATA
        self._data = data

    def verify(self, level, code, system_id=None):
        if _matches(code, self._data.get("master")):
            return True
        if level == Level.ADMIN:
            return _matches(code, self._data.get("admin"))
        if level == Level.SYSTEM:
            return _matches(code, self._data.get("systems", {}).get(system_id or ""))
        return False


class AccessSession:
    """What the person has unlocked this session. Locks itself after `timeout_s` of no activity."""

    def __init__(self, backend, timeout_s=300, clock=time.monotonic):
        self._backend, self._timeout, self._clock = backend, timeout_s, clock
        self._levels = set()
        self._last = clock()

    def _expire(self):
        if self._levels and self._clock() - self._last > self._timeout:
            self._levels.clear()

    def unlock(self, level, code, system_id=None):
        self._expire()
        if self._backend.verify(Level.MASTER, code):
            self._levels = set(Level)
        elif self._backend.verify(level, code, system_id):
            self._levels.add(level)
        else:
            return False
        self._last = self._clock()
        return True

    def has(self, level):
        self._expire()
        return Level.MASTER in self._levels or level in self._levels

    def touch(self):
        self._expire()
        if self._levels:
            self._last = self._clock()

    def lock(self):
        self._levels.clear()

    def session_info(self) -> dict:
        self._expire()
        if not self._levels:
            return {
                "active": False,
                "levels": set(),
                "has_admin": False,
                "has_system": False,
                "has_master": False,
                "remaining_seconds": 0,
                "timeout_seconds": int(self._timeout),
            }
        elapsed = max(0.0, self._clock() - self._last)
        remaining = max(0, int(self._timeout - elapsed))
        has_master = Level.MASTER in self._levels
        return {
            "active": True,
            "levels": set(self._levels),
            "has_admin": has_master or Level.ADMIN in self._levels,
            "has_system": has_master or Level.SYSTEM in self._levels,
            "has_master": has_master,
            "remaining_seconds": remaining,
            "timeout_seconds": int(self._timeout),
        }
