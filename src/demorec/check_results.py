"""The trust boundary for the JSON files that external verifiers write."""

import asyncio
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

STATUSES = ("PASS", "FAIL", "BLOCKED", "SKIPPED")


@dataclass
class CheckResult:
    """What one verifier observed. UNVERIFIED means there is no valid result."""

    id: str
    status: str  # PASS, FAIL, BLOCKED, SKIPPED or UNVERIFIED
    message: str
    timestamp: str | None = None
    duration_ms: float | None = None


def _is_text(value: object) -> bool:
    """Accept a string that can be written as UTF-8, which a lone surrogate cannot."""
    return isinstance(value, str) and not re.search("[\ud800-\udfff]", value)


def _is_timestamp(value: object) -> bool:
    if not _is_text(value):
        return False
    # Python 3.10 reads only fractions of 3 or 6 digits, and rejects Z
    whole = re.sub(r"(:\d\d)[.,]\d+(?=Z|[+-]|$)", r"\1", value)
    try:
        datetime.fromisoformat(whole.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _is_duration(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


# Result field -> whether a value is acceptable
FIELDS = {
    "status": lambda value: value in STATUSES,
    "message": _is_text,
    "timestamp": _is_timestamp,
    "durationMs": _is_duration,
}


def read_result(path: Path, check_id: str) -> CheckResult:
    """Parse one result file, or raise if it is not a result for this id."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("id") != check_id:
        raise ValueError(f"id is not {check_id!r}")
    invalid = [name for name, accepts in FIELDS.items() if not accepts(data.get(name))]
    if invalid:
        raise ValueError(f"invalid {', '.join(invalid)}")
    return CheckResult(check_id, *(data[name] for name in FIELDS))


async def wait_for_result(directory: Path, check_id: str, timeout: float) -> CheckResult:
    """Poll for a result. A file that is still being written is read again."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return read_result(directory / f"{check_id}.json", check_id)
        except (OSError, ValueError, TypeError, RecursionError) as error:
            if time.monotonic() >= deadline:
                reason = f"No valid result after {timeout:g}s: {error}"
                return CheckResult(check_id, "UNVERIFIED", reason)
        await asyncio.sleep(0.1)


# The first status that any check has decides the outcome; PASS needs every check to pass
PRECEDENCE = ("FAIL", "UNVERIFIED", "BLOCKED", "SKIPPED")
WORDS = {"PASS": "passed", "FAIL": "failed", "BLOCKED": "blocked", "SKIPPED": "skipped"}


@dataclass
class Summary:
    """The outcome of all checks of one run."""

    outcome: str
    counts: dict[str, int]
    checks: list[CheckResult]

    def tally(self) -> str:
        words = {**WORDS, "UNVERIFIED": "unverified"}
        found = [f"{count} {words[name]}" for name, count in self.counts.items() if count]
        return ", ".join(found) or "No checks ran"


def summarize(checks: list[CheckResult]) -> Summary:
    """Sum up the observed results. Without a check nothing was verified."""
    counts = {name: sum(c.status == name for c in checks) for name in (*STATUSES, "UNVERIFIED")}
    passed = "PASS" if checks else "UNVERIFIED"
    outcome = next((name for name in PRECEDENCE if counts[name]), passed)
    return Summary(outcome, counts, checks)


def widest_summary(check_ids: list[str]) -> Summary:
    """Return a summary for measuring. No real summary of these checks takes more space."""
    checks = [CheckResult(check_id, "UNVERIFIED", "") for check_id in check_ids]
    counts = dict.fromkeys((*STATUSES, "UNVERIFIED"), len(check_ids))
    return Summary("UNVERIFIED", counts, checks)
