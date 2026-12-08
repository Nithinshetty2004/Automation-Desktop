from __future__ import annotations

import re
from dataclasses import dataclass

from .version import (
    DATA_SCHEMA_VERSION,
    DEFAULT_BUILD_NUMBER,
    DEFAULT_VERSION,
    VersionInfo,
    ensure_data_schema_compatible,
    get_update_metadata,
    load_version_info,
    read_app_version,
)

_SEMVER_RE = re.compile(
    r"^\s*v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?\s*$"
)


@dataclass(frozen=True, order=False)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: str = ""

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{self.prerelease}" if self.prerelease else base

    def _cmp_key(self) -> tuple:
        if not self.prerelease:
            # Stable release > any pre-release with same major.minor.patch
            return (self.major, self.minor, self.patch, 1, ())
        parts = []
        for token in self.prerelease.split("."):
            if token.isdigit():
                parts.append((0, int(token), ""))
            else:
                parts.append((1, 0, token))
        return (self.major, self.minor, self.patch, 0, tuple(parts))

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() < other._cmp_key()

    def __le__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() <= other._cmp_key()

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() > other._cmp_key()

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() >= other._cmp_key()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._cmp_key() == other._cmp_key()


def parse_semver(text: str) -> SemVer:
    match = _SEMVER_RE.match(str(text or ""))
    if not match:
        raise ValueError(f"Invalid semantic version: {text!r}")
    return SemVer(
        major=int(match.group(1)),
        minor=int(match.group(2)),
        patch=int(match.group(3)),
        prerelease=match.group(4) or "",
    )


def compare_versions(a: str, b: str) -> int:
    va, vb = parse_semver(a), parse_semver(b)
    if va < vb:
        return -1
    if va > vb:
        return 1
    return 0


def is_newer_version(latest: str, current: str) -> bool:
    return parse_semver(latest) > parse_semver(current)


def is_version_below(current: str, minimum_supported: str) -> bool:
    if not (minimum_supported or "").strip():
        return False
    return parse_semver(current) < parse_semver(minimum_supported)


__all__ = [
    "DATA_SCHEMA_VERSION",
    "DEFAULT_BUILD_NUMBER",
    "DEFAULT_VERSION",
    "SemVer",
    "VersionInfo",
    "compare_versions",
    "ensure_data_schema_compatible",
    "get_update_metadata",
    "is_newer_version",
    "is_version_below",
    "load_version_info",
    "parse_semver",
    "read_app_version",
]
