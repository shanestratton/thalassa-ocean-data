#!/usr/bin/env python3
"""Decide whether a scheduled CMEMS run needs to publish.

GitHub starts scheduled workflows late, and sometimes not at all. The
workflows therefore ask to start far more often than a publish is needed, and
this guard runs first. It reads the two public discovery slots
(manifest-v2-a.json and manifest-v2-b.json) and says whether a publish is due.
When it is not, the run ends early and nothing is fetched from Copernicus.

Rules:
  * A manual start (anything but a scheduled start) is always due. The slots
    are not read.
  * If either slot cannot be fetched or parsed, or its times make no sense,
    the run is due. Publishing overwrites the inactive slot, so a broken slot
    repairs itself, and an outage of this guard can only cause extra
    publishes, never missing ones.
  * Otherwise the newest slot decides. A client accepts a slot until
    min(data_end, data_start + max source age). The run is due once that
    expiry is no more than LEAD hours away, or (for the daily sets) once the
    newest slot was generated at least REFRESH hours ago.

Standard library only. The script never exits non-zero on a data problem: any
doubt resolves to "due".
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

REPOSITORY = "shanestratton/thalassa-ocean-data"
SLOTS = ("manifest-v2-a.json", "manifest-v2-b.json")
FUTURE_SKEW = timedelta(minutes=15)


@dataclass(frozen=True)
class Policy:
    release_tag: str
    steps: int
    cadence_hours: int
    # The client's source-age limit (marineManifestContract maxSourceAgeHours).
    max_source_age_hours: int
    # Due once the newest slot expires within this many hours.
    lead_hours: int
    # Daily sets only: also due once the newest slot is this many hours old.
    refresh_hours: int | None = None


POLICIES: dict[str, Policy] = {
    # Expires at data_end (start + 12 h). Due 3 h after its start hour, which
    # is today's intended three-hour cadence, with 9 h left for dropped starts.
    "currents": Policy("cmems-currents-latest", 13, 1, 12, lead_hours=9),
    # Expires at start + 15 h (age limit; data_end is 48 h out). Start is the
    # run hour rounded down to 3 h, so a 6 h lead gives a publish about every
    # 9 h with 6 h left for dropped starts.
    "waves": Policy("cmems-waves-latest", 17, 3, 15, lead_hours=6),
    # Daily sets: start is UTC midnight of the run day, expiry start + 48 h.
    # A 24 h lead makes the first start of each UTC day publish, leaving a
    # whole day of margin.
    # sst and chl were designed to publish twice a day; refresh_hours keeps that.
    "sst": Policy("cmems-sst-latest", 6, 24, 48, lead_hours=24, refresh_hours=12),
    "chl": Policy("cmems-chl-latest", 6, 24, 48, lead_hours=24, refresh_hours=12),
    # mld and seaice were designed to publish once a day.
    "mld": Policy("cmems-mld-latest", 6, 24, 48, lead_hours=24),
    "seaice": Policy("cmems-seaice-latest", 6, 24, 48, lead_hours=24),
}


@dataclass(frozen=True)
class Decision:
    due: bool
    reason: str


class SlotError(ValueError):
    pass


def slot_url(policy: Policy, slot: str) -> str:
    return f"https://github.com/{REPOSITORY}/releases/download/{policy.release_tag}/{slot}"


def fetch_slot(url: str, timeout: float = 20.0) -> bytes:
    last: Exception | None = None
    for _ in range(2):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "thalassa-freshness-guard"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read(2 * 1024 * 1024)
        except Exception as exc:  # any network failure resolves to "due"
            last = exc
    raise SlotError(f"fetch failed: {last}")


def parse_utc(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise SlotError(f"{field} is not a UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise SlotError(f"{field} is not a UTC timestamp") from exc
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class Slot:
    data_start: datetime
    data_end: datetime
    generated_at: datetime


def read_slot(raw: bytes, dataset: str, policy: Policy, now: datetime) -> Slot:
    try:
        manifest = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise SlotError("not JSON") from exc
    if not isinstance(manifest, Mapping):
        raise SlotError("not a JSON object")
    key = manifest.get("dataset", {}).get("key") if isinstance(manifest.get("dataset"), Mapping) else None
    if key != dataset:
        raise SlotError(f"dataset key is {key!r}, expected {dataset!r}")
    start = parse_utc(manifest.get("data_start"), "data_start")
    end = parse_utc(manifest.get("data_end"), "data_end")
    generated = parse_utc(manifest.get("generated_at"), "generated_at")
    window = timedelta(hours=(policy.steps - 1) * policy.cadence_hours)
    if end - start != window:
        raise SlotError(f"window is {end - start}, contract says {window}")
    if start > now + FUTURE_SKEW or generated > now + FUTURE_SKEW:
        raise SlotError("times are in the future")
    if generated < start - timedelta(days=1):
        raise SlotError("generated long before its own data start")
    return Slot(start, end, generated)


def decide(
    dataset: str,
    event: str,
    now: datetime,
    fetch: Callable[[str], bytes] = fetch_slot,
) -> Decision:
    if event != "schedule":
        return Decision(True, f"{event or 'unknown'} start: always publish")
    policy = POLICIES[dataset]
    now = now.astimezone(timezone.utc)
    slots: list[Slot] = []
    for name in SLOTS:
        try:
            slots.append(read_slot(fetch(slot_url(policy, name)), dataset, policy, now))
        except Exception as exc:
            return Decision(True, f"{name} unusable ({exc}): publish")
    newest = max(slots, key=lambda s: (s.data_start, s.generated_at))
    expiry = min(newest.data_end, newest.data_start + timedelta(hours=policy.max_source_age_hours))
    left = expiry - now
    hours_left = left.total_seconds() / 3600
    if left <= timedelta(hours=policy.lead_hours):
        return Decision(True, f"newest slot expires {expiry:%Y-%m-%dT%H:%MZ}, {hours_left:.1f} h away "
                              f"(due at {policy.lead_hours} h): publish")
    age = now - newest.generated_at
    if policy.refresh_hours is not None and age >= timedelta(hours=policy.refresh_hours):
        return Decision(True, f"newest slot generated {age.total_seconds() / 3600:.1f} h ago "
                              f"(refresh at {policy.refresh_hours} h): publish")
    return Decision(False, f"newest slot expires {expiry:%Y-%m-%dT%H:%MZ}, {hours_left:.1f} h away "
                           f"(due at {policy.lead_hours} h): skip")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dataset", required=True, choices=sorted(POLICIES))
    parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    args = parser.parse_args(argv)
    try:
        decision = decide(args.dataset, args.event, datetime.now(timezone.utc))
    except Exception as exc:  # fail towards publishing
        decision = Decision(True, f"guard error ({exc}): publish")
    print(f"{args.dataset}: {'DUE' if decision.due else 'NOT DUE'} - {decision.reason}")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"due={'true' if decision.due else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
