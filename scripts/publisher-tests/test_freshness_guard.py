from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import freshness_guard as guard

UTC = timezone.utc


def iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def manifest(dataset: str, start: datetime, generated: datetime | None = None, *, end: datetime | None = None) -> bytes:
    policy = guard.POLICIES[dataset]
    window = timedelta(hours=(policy.steps - 1) * policy.cadence_hours)
    return json.dumps({
        "dataset": {"key": dataset},
        "data_start": iso(start),
        "data_end": iso(end if end is not None else start + window),
        "generated_at": iso(generated if generated is not None else start + timedelta(minutes=10)),
    }).encode()


def fetcher(a: bytes | Exception, b: bytes | Exception):
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        value = a if url.endswith("manifest-v2-a.json") else b
        if isinstance(value, Exception):
            raise value
        return value

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


class CurrentsTests(unittest.TestCase):
    NOW = datetime(2026, 12, 8, 10, 20, tzinfo=UTC)

    def test_both_slots_fresh_skips(self) -> None:
        fetch = fetcher(manifest("currents", datetime(2026, 12, 8, 8, tzinfo=UTC)),
                        manifest("currents", datetime(2026, 12, 8, 5, tzinfo=UTC)))
        decision = guard.decide("currents", "schedule", self.NOW, fetch)
        self.assertFalse(decision.due, decision.reason)

    def test_one_fresh_one_expired_skips(self) -> None:
        fetch = fetcher(manifest("currents", datetime(2026, 12, 6, 8, tzinfo=UTC)),
                        manifest("currents", datetime(2026, 12, 8, 8, tzinfo=UTC)))
        self.assertFalse(guard.decide("currents", "schedule", self.NOW, fetch).due)

    def test_both_expired_is_due(self) -> None:
        fetch = fetcher(manifest("currents", datetime(2026, 12, 7, 13, tzinfo=UTC)),
                        manifest("currents", datetime(2026, 12, 7, 8, tzinfo=UTC)))
        self.assertTrue(guard.decide("currents", "schedule", self.NOW, fetch).due)

    def test_newest_inside_lead_is_due(self) -> None:
        fetch = fetcher(manifest("currents", datetime(2026, 12, 8, 7, tzinfo=UTC)),
                        manifest("currents", datetime(2026, 12, 8, 4, tzinfo=UTC)))
        self.assertTrue(guard.decide("currents", "schedule", self.NOW, fetch).due)

    def test_data_end_exactly_at_threshold_is_due(self) -> None:
        start = datetime(2026, 12, 8, 8, tzinfo=UTC)
        fetch = fetcher(manifest("currents", start), manifest("currents", start - timedelta(hours=3)))
        at = start + timedelta(hours=3)  # data_end - now == 9 h exactly
        self.assertTrue(guard.decide("currents", "schedule", at, fetch).due)
        self.assertFalse(guard.decide("currents", "schedule", at - timedelta(seconds=1), fetch).due)

    def test_unreadable_slot_is_due(self) -> None:
        fresh = manifest("currents", datetime(2026, 12, 8, 9, tzinfo=UTC))
        for broken in (b"<html>not json</html>", b"[]", guard.SlotError("HTTP 404"), OSError("timeout")):
            with self.subTest(broken=broken):
                decision = guard.decide("currents", "schedule", self.NOW, fetcher(fresh, broken))
                self.assertTrue(decision.due, decision.reason)

    def test_nonsense_times_are_due(self) -> None:
        start = datetime(2026, 12, 8, 9, tzinfo=UTC)
        fresh = manifest("currents", start)
        bad = [
            manifest("currents", start, end=start + timedelta(hours=40)),  # wrong window
            manifest("currents", start, end=start - timedelta(hours=12)),  # ends before it starts
            manifest("currents", start + timedelta(days=3)),  # in the future
            manifest("currents", start, generated=start - timedelta(days=30)),  # generated long before
            manifest("waves", start),  # another dataset's manifest
            json.dumps({"dataset": {"key": "currents"}, "data_start": "yesterday",
                        "data_end": "2026-12-08T21:00:00Z", "generated_at": "2026-12-08T09:10:00Z"}).encode(),
            json.dumps({"dataset": {"key": "currents"}, "data_start": "2026-12-08T09:00:00+10:00",
                        "data_end": "2026-12-08T21:00:00Z", "generated_at": "2026-12-08T09:10:00Z"}).encode(),
        ]
        for slot in bad:
            with self.subTest(slot=slot):
                self.assertTrue(guard.decide("currents", "schedule", self.NOW, fetcher(slot, fresh)).due)

    def test_day_boundary(self) -> None:
        start = datetime(2026, 12, 7, 22, tzinfo=UTC)  # data_end 2026-12-08T10:00Z
        fetch = fetcher(manifest("currents", start), manifest("currents", start - timedelta(hours=3)))
        self.assertFalse(guard.decide("currents", "schedule", datetime(2026, 12, 8, 0, 50, tzinfo=UTC), fetch).due)
        self.assertTrue(guard.decide("currents", "schedule", datetime(2026, 12, 8, 1, 20, tzinfo=UTC), fetch).due)

    def test_year_boundary(self) -> None:
        start = datetime(2026, 12, 31, 23, tzinfo=UTC)
        fetch = fetcher(manifest("currents", start), manifest("currents", start - timedelta(hours=3)))
        self.assertFalse(guard.decide("currents", "schedule", datetime(2027, 1, 1, 0, 20, tzinfo=UTC), fetch).due)
        self.assertTrue(guard.decide("currents", "schedule", datetime(2027, 1, 1, 2, 20, tzinfo=UTC), fetch).due)


class ManualStartTests(unittest.TestCase):
    def test_manual_start_publishes_without_reading_slots(self) -> None:
        for dataset in guard.POLICIES:
            fetch = fetcher(OSError("must not be called"), OSError("must not be called"))
            decision = guard.decide(dataset, "workflow_dispatch", datetime(2026, 12, 8, tzinfo=UTC), fetch)
            self.assertTrue(decision.due)
            self.assertEqual(fetch.calls, [])  # type: ignore[attr-defined]

    def test_main_writes_output_and_never_fails(self) -> None:
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "out"
            old = os.environ.get("GITHUB_OUTPUT")
            os.environ["GITHUB_OUTPUT"] = str(out)
            try:
                self.assertEqual(guard.main(["--dataset", "currents", "--event", "workflow_dispatch"]), 0)
            finally:
                if old is None:
                    del os.environ["GITHUB_OUTPUT"]
                else:
                    os.environ["GITHUB_OUTPUT"] = old
            self.assertEqual(out.read_text(), "due=true\n")


class WavesTests(unittest.TestCase):
    def test_age_limit_not_data_end_decides(self) -> None:
        start = datetime(2026, 12, 7, 18, tzinfo=UTC)  # expiry 2026-12-08T09:00Z, data_end two days out
        fetch = fetcher(manifest("waves", start), manifest("waves", start - timedelta(hours=9)))
        self.assertFalse(guard.decide("waves", "schedule", datetime(2026, 12, 8, 2, 59, tzinfo=UTC), fetch).due)
        self.assertTrue(guard.decide("waves", "schedule", datetime(2026, 12, 8, 3, 0, tzinfo=UTC), fetch).due)


class DailyTests(unittest.TestCase):
    def test_new_utc_day_is_due(self) -> None:
        start = datetime(2026, 12, 7, tzinfo=UTC)
        for dataset in ("mld", "seaice"):
            fetch = fetcher(manifest(dataset, start, start + timedelta(hours=23, minutes=50)),
                            manifest(dataset, start - timedelta(days=1)))
            with self.subTest(dataset=dataset):
                self.assertFalse(guard.decide(dataset, "schedule", datetime(2026, 12, 7, 23, 59, 59, tzinfo=UTC), fetch).due)
                self.assertTrue(guard.decide(dataset, "schedule", datetime(2026, 12, 8, 0, 0, tzinfo=UTC), fetch).due)

    def test_twice_daily_refresh(self) -> None:
        start = datetime(2026, 12, 8, tzinfo=UTC)
        generated = datetime(2026, 12, 8, 0, 30, tzinfo=UTC)
        for dataset in ("sst", "chl"):
            fetch = fetcher(manifest(dataset, start, generated), manifest(dataset, start - timedelta(days=1)))
            with self.subTest(dataset=dataset):
                self.assertFalse(guard.decide(dataset, "schedule", generated + timedelta(hours=11, minutes=59), fetch).due)
                self.assertTrue(guard.decide(dataset, "schedule", generated + timedelta(hours=12), fetch).due)


class ContractAgreementTests(unittest.TestCase):
    def test_policies_match_publisher_contract(self) -> None:
        import publisher_contract

        for dataset, policy in guard.POLICIES.items():
            spec = publisher_contract.DATASETS[dataset]
            with self.subTest(dataset=dataset):
                self.assertEqual(policy.release_tag, spec["release_tag"])
                self.assertEqual(policy.steps, spec["steps"])
                self.assertEqual(policy.cadence_hours, spec["cadence_hours"])

    def test_lead_leaves_margin_for_dropped_starts(self) -> None:
        for dataset, policy in guard.POLICIES.items():
            with self.subTest(dataset=dataset):
                self.assertGreaterEqual(policy.lead_hours, 6)
                self.assertLess(policy.lead_hours, policy.max_source_age_hours)


if __name__ == "__main__":
    unittest.main()
