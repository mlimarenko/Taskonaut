"""Compare the running build with the latest public Taskonaut release.

The footer asks one authenticated endpoint. A process-wide snapshot is reused
for six hours, so only the first request checks GitHub and a failed lookup does
not turn every page view into another timeout.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Literal

import httpx
from packaging.version import InvalidVersion, Version

PUBLIC_REPOSITORY = "mlimarenko/taskonaut"
PUBLIC_REPOSITORY_URL = f"https://github.com/{PUBLIC_REPOSITORY}"
RELEASE_CHECK_INTERVAL_SECONDS = 6 * 60 * 60
RELEASE_CHECK_TIMEOUT_SECONDS = 5.0

ReleaseStatus = Literal["up_to_date", "update_available", "unknown"]


@dataclass(frozen=True)
class ReleaseSnapshot:
    status: ReleaseStatus
    current_version: str
    latest_version: str | None
    release_url: str | None


def stable_version(value: str) -> Version | None:
    """Parse a stable public release tag; internal builds keep their raw label."""
    try:
        tag = value.strip().removeprefix("v")
        if "!" in tag:
            return None
        version = Version(tag)
    except InvalidVersion:
        return None
    if version.pre or version.post or version.dev or version.local:
        return None
    return version


def release_core(value: str) -> Version | None:
    """Compare a release candidate by the public version it is built from."""
    normalized = value.strip()
    # A lone numeric component parses as a version, but a short numeric git
    # label is not one.
    if "." not in normalized:
        return None
    try:
        version = Version(normalized.removeprefix("v"))
    except InvalidVersion:
        return None
    return Version(".".join(str(part) for part in version.release))


def release_url(version: Version) -> str:
    return f"{PUBLIC_REPOSITORY_URL}/releases/tag/v{version}"


class ReleaseMonitor:
    def __init__(self, repository: str = PUBLIC_REPOSITORY) -> None:
        self._repository = repository
        self._lock = asyncio.Lock()
        self._cached: tuple[float, ReleaseSnapshot] | None = None

    async def snapshot(self, current_version: str) -> ReleaseSnapshot:
        cached = self._fresh_snapshot(current_version)
        if cached is not None:
            return cached
        async with self._lock:
            cached = self._fresh_snapshot(current_version)
            if cached is not None:
                return cached
            snapshot = await self._fetch_snapshot(current_version)
            self._cached = (time.monotonic(), snapshot)
            return snapshot

    def _fresh_snapshot(self, current_version: str) -> ReleaseSnapshot | None:
        if self._cached is None:
            return None
        checked_at, snapshot = self._cached
        if snapshot.current_version != current_version:
            return None
        if time.monotonic() - checked_at >= RELEASE_CHECK_INTERVAL_SECONDS:
            return None
        return snapshot

    async def _fetch_snapshot(self, current_version: str) -> ReleaseSnapshot:
        current = release_core(current_version)
        if current is None:
            return ReleaseSnapshot("unknown", current_version, None, None)
        try:
            payload = await self._fetch_tags(current_version)
        except (httpx.HTTPError, ValueError, TypeError, RecursionError):
            return ReleaseSnapshot("unknown", current_version, None, None)
        versions = [
            version for item in payload
            if isinstance(item, dict)
            and isinstance(name := item.get("name"), str)
            and (version := stable_version(name)) is not None
        ]
        if not versions:
            return ReleaseSnapshot("unknown", current_version, None, None)
        latest = max(versions)
        return ReleaseSnapshot(
            "update_available" if latest > current else "up_to_date",
            current_version,
            str(latest),
            release_url(latest),
        )

    async def _fetch_tags(self, current_version: str) -> list[object]:
        async with httpx.AsyncClient(
            timeout=RELEASE_CHECK_TIMEOUT_SECONDS, follow_redirects=False,
        ) as client:
            response = await client.get(
                f"https://api.github.com/repos/{self._repository}/tags?per_page=100",
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": f"Taskonaut/{current_version}",
                },
            )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            raise TypeError("The public release feed is not a tag list.")
        return payload
