"""The footer's public release check stays bounded and reports only evidence."""

import unittest
from unittest.mock import AsyncMock, patch

import httpx

from taskonaut.release_monitor import ReleaseMonitor, release_core, release_url, stable_version


class StableVersionTests(unittest.TestCase):
    def test_only_stable_public_tags_compare(self):
        self.assertEqual(str(stable_version("v0.0.2")), "0.0.2")
        self.assertEqual(str(stable_version(" 0.0.2 ")), "0.0.2")
        for value in ("", "dev", "4a50153f1", "v0.0.2-rc.1", "v0.0.2+build.7", "release-0.0.2"):
            self.assertIsNone(stable_version(value), value)

    def test_release_candidates_compare_by_their_public_core(self):
        self.assertEqual(str(release_core("v0.0.3-rc.30586")), "0.0.3")
        self.assertEqual(str(release_core("0.0.2+build.7")), "0.0.2")
        for value in ("", "dev", "4a50153f1", "1234567"):
            self.assertIsNone(release_core(value), value)

    def test_release_url_names_the_public_tag(self):
        version = stable_version("v0.0.2")
        self.assertIsNotNone(version)
        self.assertEqual(
            release_url(version),
            "https://github.com/mlimarenko/taskonaut/releases/tag/v0.0.2",
        )


class ReleaseMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_newer_public_tag_is_an_update_and_the_snapshot_is_reused(self):
        monitor = ReleaseMonitor()
        fetch = AsyncMock(return_value=[
            {"name": "v0.0.1"},
            {"name": "release-notes"},
            {"name": "v0.0.3"},
            {"name": "v0.0.4-rc.1"},
            {"sha": "missing-name"},
        ])
        with patch.object(monitor, "_fetch_tags", fetch):
            first = await monitor.snapshot("0.0.2")
            second = await monitor.snapshot("0.0.2")
        self.assertEqual(first.status, "update_available")
        self.assertEqual(first.latest_version, "0.0.3")
        self.assertEqual(
            first.release_url, "https://github.com/mlimarenko/taskonaut/releases/tag/v0.0.3",
        )
        self.assertIs(second, first)
        self.assertEqual(fetch.await_count, 1)

    async def test_current_release_is_up_to_date_without_a_second_request(self):
        monitor = ReleaseMonitor()
        fetch = AsyncMock(return_value=[{"name": "v0.0.3"}])
        with patch.object(monitor, "_fetch_tags", fetch):
            snapshot = await monitor.snapshot("0.0.3")
        self.assertEqual(snapshot.status, "up_to_date")
        self.assertEqual(snapshot.latest_version, "0.0.3")

    async def test_tag_with_epoch_does_not_displace_a_stable_release(self):
        for tag in ("v1!0.0.1", "v0!0.0.4"):
            with self.subTest(tag=tag):
                monitor = ReleaseMonitor()
                fetch = AsyncMock(return_value=[{"name": "v0.0.3"}, {"name": tag}])
                with patch.object(monitor, "_fetch_tags", fetch):
                    snapshot = await monitor.snapshot("0.0.3-rc.1")
                self.assertEqual(snapshot.status, "up_to_date")
                self.assertEqual(snapshot.latest_version, "0.0.3")
                self.assertEqual(snapshot.release_url, "https://github.com/mlimarenko/taskonaut/releases/tag/v0.0.3")

    async def test_release_candidate_follows_the_next_public_release(self):
        monitor = ReleaseMonitor()
        fetch = AsyncMock(return_value=[{"name": "v0.0.3"}])
        with patch.object(monitor, "_fetch_tags", fetch):
            snapshot = await monitor.snapshot("0.0.2-rc.30586")
        self.assertEqual(snapshot.status, "update_available")
        self.assertEqual(snapshot.latest_version, "0.0.3")

    async def test_release_candidate_after_the_latest_release_is_up_to_date(self):
        monitor = ReleaseMonitor()
        fetch = AsyncMock(return_value=[{"name": "v0.0.2"}])
        with patch.object(monitor, "_fetch_tags", fetch):
            snapshot = await monitor.snapshot("0.0.3-rc.30586")
        self.assertEqual(snapshot.status, "up_to_date")

    async def test_internal_builds_do_not_claim_a_release_state(self):
        monitor = ReleaseMonitor()
        fetch = AsyncMock()
        with patch.object(monitor, "_fetch_tags", fetch):
            snapshot = await monitor.snapshot("4a50153f1")
        self.assertEqual(snapshot.status, "unknown")
        self.assertIsNone(snapshot.latest_version)
        self.assertIsNone(snapshot.release_url)
        fetch.assert_not_awaited()

    async def test_failed_or_unreadable_release_feed_is_unknown_and_cached(self):
        for failure in (
            httpx.ConnectError("offline"),
            ValueError("not tags"),
        ):
            with self.subTest(failure=type(failure).__name__):
                monitor = ReleaseMonitor()
                fetch = AsyncMock(side_effect=failure)
                with patch.object(monitor, "_fetch_tags", fetch):
                    first = await monitor.snapshot("0.0.2")
                    second = await monitor.snapshot("0.0.2")
                self.assertEqual(first.status, "unknown")
                self.assertEqual(second.status, "unknown")
                self.assertEqual(fetch.await_count, 1)

    async def test_a_tag_list_without_stable_versions_is_unknown(self):
        monitor = ReleaseMonitor()
        fetch = AsyncMock(return_value=[{"name": "main"}, {"name": "v0.1.0-rc.1"}, "malformed"])
        with patch.object(monitor, "_fetch_tags", fetch):
            snapshot = await monitor.snapshot("0.0.2")
        self.assertEqual(snapshot.status, "unknown")
        self.assertIsNone(snapshot.latest_version)
