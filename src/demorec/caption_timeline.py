"""Caption state over recorded time."""

import json
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from typing import Any

from .audio import format_srt_time
from .caption_script import Caption
from .check_results import CheckResult, Summary, summarize, wait_for_result

# Seconds between two events that would otherwise share a time
EVENT_GAP = 0.001

# The slots that a new caption ends
REPLACES = {
    "title": ("title", "step", "note", "result"),
    "step": ("step", "note", "result"),
    "note": ("note",),
    "result": ("result",),
}


@dataclass
class Span:
    """A caption and the time it is visible."""

    caption: Caption
    start: float
    end: float | None = None
    check: CheckResult | None = None  # the outcome of a result caption
    cut: float = math.inf  # the end of the segment where the caption started

    def end_by(self, at: float) -> None:
        """End an open span at the given time, or earlier if its own time runs out."""
        if self.end is None:
            expiry = self.start + (self.caption.seconds or math.inf)
            self.end = min(at, expiry)

    def hold_point(self) -> float:
        """The hold shows the segment where the caption started."""
        return min(self.end, self.cut)


@dataclass
class SpeechMark:
    """The point of a command that its speech belongs to, on the caption clock."""

    narration: Any
    recorded: float
    at: float  # the recorded time after late times move back


def _fit_inside(spans: list[Span], speech: list[SpeechMark], duration: float) -> None:
    """Move late times back in order. The video ends at its last frame, before the clock stops."""
    times = {at for span in spans for at in (span.start, span.end) if at is not None}
    times.update(mark.at for mark in speech)
    limit, moved = duration, {}
    for at in sorted(times, reverse=True):
        limit = moved[at] = min(at, limit - EVENT_GAP)
    for span in spans:
        span.start, span.end = moved[span.start], moved.get(span.end)
    for mark in speech:
        mark.at = moved[mark.at]


def _shift(holds: list[tuple[float, float]], at: float) -> float:
    """Return the output time of a recorded time."""
    return at + sum(length for held_at, length in holds if held_at <= at)


def _plan_holds(spans: list[Span], minimum: float) -> list[tuple[float, float]]:
    """Return (recorded time, length) freezes that show every span long enough."""
    holds: list[tuple[float, float]] = []
    for span in sorted(spans, key=Span.hold_point):
        missing = minimum - (_shift(holds, span.end) - _shift(holds, span.start))
        if missing > 0:
            holds.append((span.hold_point(), missing))
    return holds


@dataclass
class CaptionTimeline:
    """The closed caption spans of one recording, in output time."""

    spans: list[Span]
    duration: float
    holds: list[tuple[float, float]] = field(default_factory=list)  # in recorded time
    summary: Summary | None = None
    card_start: float | None = None  # the end card runs from here to the end
    speech: list[SpeechMark] = field(default_factory=list)

    def add_card(self, seconds: float, unread: Sequence[CheckResult] = ()) -> None:
        """Append the end card, which shows the observed checks and then the unread ones."""
        self.summary = summarize([*(s.check for s in self.spans if s.check), *unread])
        self.card_start = self.duration
        self.duration += seconds

    def states(self) -> list[tuple[float, float, dict[str, Span]]]:
        """Return (start, end, slots) for each stretch with the same captions."""
        edges = {0.0, self.duration, self.card_start or 0.0}
        edges.update(t for s in self.spans for t in (s.start, s.end) if t < self.duration)
        return [(a, b, self._visible(a)) for a, b in pairwise(sorted(edges))]

    def _visible(self, at: float) -> dict[str, Span]:
        return {s.caption.kind: s for s in self.spans if s.start <= at < s.end}

    def short_captions(self, minimum: float) -> list[tuple[Caption, float]]:
        """Return the captions shown for less than the minimum, with their time."""
        shown = [(span.caption, span.end - span.start) for span in self.spans]
        return [(caption, length) for caption, length in shown if length < minimum]

    def retime(self) -> None:
        """Move each narration as far as its command moved."""
        for mark in self.speech:
            mark.narration.start_time += _shift(self.holds, mark.at) - mark.recorded

    def cues(self) -> list[tuple[float, float, str]]:
        """Return (start, end, text) for each caption and the summary, in start order."""
        cues = [(span.start, span.end, _label(span)) for span in self.spans]
        if self.summary:
            text = f"Summary: {self.summary.outcome} ({self.summary.tally()})"
            cues.append((self.card_start, self.duration, text))
        return cues

    def write(self, output: Path) -> None:
        """Write the caption transcripts beside the video."""
        cues = [_srt_cue(i, *cue) for i, cue in enumerate(self.cues(), 1)]
        output.with_suffix(".captions.srt").write_text("".join(cues), encoding="utf-8")
        self.write_json(output.with_suffix(".captions.json"))

    def write_json(self, path: Path) -> None:
        path.write_text(json.dumps(self._document(), indent=2), encoding="utf-8")

    def _document(self) -> dict:
        captions = [_entry(span) for span in self.spans]
        return {
            "version": 1,
            "duration": round(self.duration, 3),
            "captions": captions,
            "summary": _summary_entry(self.summary) if self.summary else None,
        }


def _entry(span: Span) -> dict:
    caption = span.caption
    entry = {"kind": caption.kind, "text": caption.text}
    entry.update(start=round(span.start, 3), end=round(span.end, 3))
    if caption.kind == "step":
        entry.update(number=caption.number, total=caption.total)
    if span.check:
        entry.update(_check_entry(span.check))
    return entry


def _check_entry(check: CheckResult) -> dict:
    return {
        "id": check.id,
        "status": check.status,
        "message": check.message,
        "timestamp": check.timestamp,
        "durationMs": check.duration_ms,
    }


def _summary_entry(summary: Summary) -> dict:
    return {
        "outcome": summary.outcome,
        "counts": summary.counts,
        "checks": [_check_entry(check) for check in summary.checks],
    }


def _label(span: Span) -> str:
    caption = span.caption
    if span.check:
        return f"{span.check.status} {span.check.id}: {span.check.message}"
    if caption.kind == "step":
        return f"Step {caption.number}/{caption.total}: {caption.text}"
    return caption.text


def _srt_cue(index: int, start: float, end: float, text: str) -> str:
    # A blank line ends a cue
    text = "\n".join(line for line in text.splitlines() if line.strip())
    return f"{index}\n{format_srt_time(start)} --> {format_srt_time(end)}\n{text}\n\n"


async def captioned_commands(captions, segment):
    """Yield each command after reaching the captions before it, then reach the trailing ones."""
    for index, command in enumerate(segment.commands):
        await _reach(captions, segment, index)
        yield index, command
    await _reach(captions, segment, len(segment.commands))


async def _reach(captions, segment, index: int) -> None:
    if captions:
        await captions.reach(segment.captions.get(index, []))


class CaptionTrack:
    """Collects captions while the segments record."""

    def __init__(self, results_dir: Path | None = None, result_timeout: float = 30.0):
        self._results_dir = results_dir
        self._result_timeout = result_timeout
        self.unverified: list[str] = []  # result ids, in script order
        self._spans: list[Span] = []
        self._speech: list[SpeechMark] = []
        self._offset = self._clock = self._last = 0.0

    def start_segment(self, offset: float) -> None:
        self._offset = self._last = offset

    def end_segment(self, duration: float) -> None:
        """Move late times back before the cut to the next segment."""
        cut = self._offset + duration - EVENT_GAP
        _fit_inside(self._spans, self._speech, cut)
        for span in self._spans:
            span.cut = min(span.cut, cut)

    def mark_speech(self, narration) -> None:
        """Record that the recording has reached the point the speech belongs to."""
        at = self._now()
        self._speech.append(SpeechMark(narration, at, at))

    def start_clock(self) -> None:
        """Mark the video time zero of the current segment."""
        self._clock = time.monotonic()

    def elapsed(self) -> float:
        """Return the recorded time now."""
        return self._offset + time.monotonic() - self._clock

    def _now(self) -> float:
        self._last = max(self.elapsed(), self._last + EVENT_GAP)
        return self._last

    async def reach(self, captions: Sequence[Caption]) -> None:
        """Apply the captions that the recording has just reached."""
        for caption in captions:
            check = await self._await_check(caption)
            self._apply(caption, self._now(), check)

    async def _await_check(self, caption: Caption) -> CheckResult | None:
        if caption.kind != "result":
            return None
        check = await wait_for_result(self._results_dir, caption.text, self._result_timeout)
        if check.status == "UNVERIFIED":
            self.unverified.append(check.id)
        return check

    def _apply(self, caption: Caption, at: float, check: CheckResult | None) -> None:
        """End what the caption replaces or clears, then show it."""
        if caption.kind == "clear":
            self._close(at, caption.clears)
            return
        self._close(at, REPLACES[caption.kind])
        self._spans.append(Span(caption, at, check=check))

    def _close(self, at: float, kinds: tuple[str, ...]) -> None:
        for span in self._spans:
            if span.caption.kind in kinds:
                span.end_by(at)

    def finish(self, duration: float, minimum: float | None = None) -> CaptionTimeline:
        """Close the spans and move them past the holds that the minimum needs."""
        _fit_inside(self._spans, self._speech, duration)
        for span in self._spans:
            span.end_by(duration)
        holds = _plan_holds(self._spans, minimum) if minimum else []
        spans = [
            replace(s, start=_shift(holds, s.start), end=_shift(holds, s.end)) for s in self._spans
        ]
        return CaptionTimeline(spans, _shift(holds, duration), holds, speech=self._speech)
