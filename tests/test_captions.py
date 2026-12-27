"""Caption behavior tests through the `demorec record` and `demorec preview` commands.

They drive real Chromium and FFmpeg and read the produced files back.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from itertools import chain, groupby, repeat
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from demorec.cli import main

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.slow,
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed"),
    pytest.mark.skipif(shutil.which("ffprobe") is None, reason="ffprobe not installed"),
]

needs_marp = pytest.mark.skipif(shutil.which("marp") is None, reason="marp not installed")

WHITE = (255, 255, 255)
AMBER = (0xD2, 0x99, 0x22)
RED = (0xDA, 0x36, 0x33)
ACCENT = (0x3B, 0x82, 0xF6)
BLUE = (0, 0, 255)
GREEN = (0, 255, 0)
DARK = (0x24, 0x27, 0x2B)


def page_url(tmp_path: Path, script: str = "") -> str:
    """A local page with a solid green background."""
    page = tmp_path / "page.html"
    page.write_text(f"<body style='margin:0;background:#00ff00'><script>{script}</script></body>")
    return page.as_uri()


def browser_segment(url: str, *lines: str) -> str:
    return "\n".join(["@mode browser", f'Navigate "{url}"', *lines, ""])


def record(tmp_path: Path, body: str, name: str = "demo"):
    """Record a script into tmp_path/out and return the CLI result and the video path."""
    script = tmp_path / f"{name}.demorec"
    script.write_text(body)
    video = tmp_path / "out" / f"{name}.mp4"
    video.parent.mkdir(exist_ok=True)
    result = CliRunner().invoke(main, ["record", str(script), "-o", str(video)])
    return result, video


def flat(output: str) -> str:
    """Collapse the line wrapping that Rich adds to CLI output."""
    return " ".join(output.split())


def probe(video: Path) -> tuple[int, int, float]:
    """Return width, height and duration of a video."""
    command = ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format"]
    data = json.loads(subprocess.check_output([*command, str(video)]))
    stream = data["streams"][0]
    return stream["width"], stream["height"], float(data["format"]["duration"])


class Frame:
    """One decoded RGB video frame."""

    def __init__(self, video: Path, at: float):
        self.width, self.height, _ = probe(video)
        command = ["ffmpeg", "-v", "quiet", "-ss", f"{at:.3f}", "-i", str(video)]
        command += ["-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        self.data = subprocess.check_output(command)

    def pixel(self, x: int, y: int) -> tuple[int, ...]:
        start = (y * self.width + x) * 3
        return tuple(self.data[start : start + 3])

    def is_color(self, x: int, y: int, rgb: tuple[int, ...]) -> bool:
        return all(abs(a - b) <= 20 for a, b in zip(self.pixel(x, y), rgb))

    def has_color(self, rgb: tuple[int, ...], rows: range) -> bool:
        return any(self.is_color(x, y, rgb) for y in rows for x in range(self.width))

    def rows_with(self, rgb: tuple[int, ...]) -> list[int]:
        return [y for y in range(self.height) if self.has_color(rgb, range(y, y + 1))]


def test_without_captions_output_is_unchanged(tmp_path):
    result, video = record(tmp_path, browser_segment(page_url(tmp_path), "Sleep 1s"))

    assert result.exit_code == 0, result.output
    assert [p.name for p in video.parent.iterdir()] == ["demo.mp4"]
    width, height, duration = probe(video)
    assert (width, height) == (1280, 720)
    frame = Frame(video, duration - 0.3)
    for point in [(5, 5), (1274, 5), (5, 714), (1274, 714)]:
        assert frame.is_color(*point, GREEN), frame.pixel(*point)


def test_title_before_mode(tmp_path):
    body = '@title "Create order"\n\n' + browser_segment(page_url(tmp_path), "Sleep 1s")

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    transcript = video.with_suffix(".captions.srt")
    assert transcript.exists(), "caption transcript is missing"
    assert "Create order" in transcript.read_text()
    width, height, duration = probe(video)
    assert (width, height) == (1280, 720)
    frame = Frame(video, duration - 0.3)
    assert frame.is_color(5, 5, DARK), f"no title bar: {frame.pixel(5, 5)}"
    assert frame.is_color(640, 500, GREEN), f"page hidden: {frame.pixel(640, 500)}"


def transcript_data(video: Path) -> dict:
    path = video.with_suffix(".captions.json")
    return json.loads(path.read_text()) if path.exists() else {"captions": []}


def entries(video: Path, kind: str) -> list[dict]:
    return [c for c in transcript_data(video)["captions"] if c["kind"] == kind]


def test_steps_across_modes(tmp_path):
    url = page_url(tmp_path)
    body = '@title "Create order"\n' + browser_segment(url, '@step "Open"', "Sleep 1s")
    body += browser_segment(
        url, '@step "Submit"', "Sleep 1s", '@title "Verify"', '@step 2/5 "Check"', "Sleep 1s"
    )

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    steps = entries(video, "step")
    found = [(s["text"], s.get("number"), s.get("total")) for s in steps]
    assert found == [("Open", 1, 2), ("Submit", 2, 2), ("Check", 2, 5)], f"wrong steps: {found}"
    title = entries(video, "title")[0]
    assert title["start"] <= steps[0]["start"] < 1 < steps[1]["start"] < title["end"]
    assert steps[0]["end"] == steps[1]["start"]
    assert "Step 1/2: Open" in video.with_suffix(".captions.srt").read_text()


def test_slots_replace_and_clear(tmp_path):
    body = browser_segment(
        page_url(tmp_path),
        *['@title "T1"', '@step "S1"', '@caption "N1"', "Sleep 0.5s"],
        *['@step "S2"', "Sleep 0.5s", '@caption "clear"', "Sleep 0.5s"],
        *["@caption clear", "Sleep 0.5s", '@caption "N3"', "Sleep 0.5s"],
        *['@title "T2"', "Sleep 0.5s", '@step "S3"', '@caption "N4"', "Sleep 0.5s"],
        *["@clear all", "Sleep 0.5s"],
    )

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    spans = {c["text"]: c for c in transcript_data(video)["captions"]}
    expected = ["N1", "N3", "N4", "S1", "S2", "S3", "T1", "T2", "clear"]
    assert sorted(spans) == expected, f"missing captions: {sorted(spans)}"

    def ends_at(text: str, event: str):
        gap = spans[event]["start"] - spans[text]["end"]
        assert abs(gap) <= 0.01, f"{text} does not end at {event}: {gap}"

    ends_at("N1", "S2")
    ends_at("S1", "S2")
    for text in ["T1", "S2", "N3"]:
        ends_at(text, "T2")
    word = spans["clear"]
    assert 0.4 < word["end"] - word["start"] < 0.8, f"clear did not end the note: {word}"
    assert spans["S2"]["end"] > word["end"], "clearing the note also cleared the step"
    for text in ["T2", "S3", "N4"]:
        assert spans[text]["end"] < probe(video)[2] - 0.3, f"{text} survived @clear all"


def test_timed_caption(tmp_path):
    body = browser_segment(page_url(tmp_path), '@caption 1s "Wait"', "Sleep 3s")

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, f"timed caption rejected: {flat(result.output)}"
    note = entries(video, "note")[0]
    length = note["end"] - note["start"]
    assert abs(length - 1.0) <= 0.05, f"note lasted {length}"
    assert probe(video)[2] >= 3


def green_box(frame: Frame) -> tuple[int, int, int, int]:
    """Return left, top, right and bottom of the captured green page."""
    points = [
        (x, y)
        for y in range(0, frame.height, 2)
        for x in range(0, frame.width, 2)
        if frame.is_color(x, y, GREEN)
    ]
    assert points, "no green page in the frame"
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs) + 2, max(ys) + 2


VIEWPORT_PROBE = (
    "if (innerWidth !== 1280 || innerHeight !== 720) document.body.style.background = '#ff0000';"
)


@pytest.mark.parametrize("captions", [['@caption "Note"'], ['@title "T"', '@caption "Note"']])
def test_fit_layout(tmp_path, captions):
    url = page_url(tmp_path, VIEWPORT_PROBE)

    result, video = record(tmp_path, browser_segment(url, *captions, "Sleep 1s"))

    assert result.exit_code == 0, result.output
    width, height, duration = probe(video)
    assert (width, height) == (1280, 720)
    left, top, right, bottom = green_box(Frame(video, duration - 0.3))
    ratio = (right - left) / (bottom - top)
    assert abs(ratio / (16 / 9) - 1) <= 0.01, (
        f"green box is not 16:9: {right - left}x{bottom - top}"
    )
    assert abs(left - (width - right)) <= 4, f"not centered: {left}, {width - right}"
    has_title = len(captions) == 2
    assert (top > 20) == has_title, f"top bar height {top}"
    assert height - bottom > 20


def test_expand_layout(tmp_path):
    url = page_url(tmp_path, VIEWPORT_PROBE)
    body = "Set CaptionLayout expand\n\n" + browser_segment(url, '@title "T"', "Sleep 1s")

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    width, height, duration = probe(video)
    assert width == 1280
    assert height > 720, f"output was not expanded: {height}"
    left, top, right, bottom = green_box(Frame(video, duration - 0.3))
    assert abs(left) <= 2 and abs(right - 1280) <= 2, (left, right)
    assert abs((bottom - top) - 720) <= 4 and top > 20, (top, bottom)


STATUS_COLORS = {
    "PASS": (0x2E, 0xA0, 0x43),
    "FAIL": (0xDA, 0x36, 0x33),
    "BLOCKED": (0xD2, 0x99, 0x22),
    "SKIPPED": (0x8B, 0x94, 0x9E),
    "UNVERIFIED": (0xD2, 0x99, 0x22),
}


def result_json(check_id: str, status: str, message: str = "observed", **changes) -> str:
    data = {"id": check_id, "status": status, "message": message}
    data.update({"timestamp": "2026-12-26T10:00:00Z", "durationMs": 12}, **changes)
    return json.dumps(data)


@contextmanager
def verifier(tmp_path: Path, *steps, after: Path | None = None):
    """Act as the external verifier.

    Wait for the run's results directory, and for the `after` file if one is named. Then
    write each (file name, text, delay) step.
    """
    stop = threading.Event()
    before = set(tmp_path.glob("out/*.results-*"))

    def run():
        found = set()
        while not found and not stop.wait(0.05):
            found = set(tmp_path.glob("out/*.results-*")) - before
        while after and not after.exists() and not stop.wait(0.05):
            pass
        for name, text, delay in steps:
            if found and not stop.wait(delay):
                staged = next(iter(found)) / f".{name}"
                staged.write_text(text)
                staged.replace(staged.with_name(name))

    thread = threading.Thread(target=run)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def results_directories(video: Path) -> list[Path]:
    return sorted(video.parent.glob("*.results-*"))


@pytest.mark.parametrize("status", ["PASS", "FAIL", "BLOCKED", "SKIPPED"])
def test_result_status(tmp_path, status):
    body = browser_segment(page_url(tmp_path), '@result "create-order"', "Sleep 1s")
    step = ("create-order.json", result_json("create-order", status, "1 order found"), 0)

    with verifier(tmp_path, step):
        result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    found = entries(video, "result")
    assert found, "no result entry"
    observed = [found[0][key] for key in ("id", "status", "message", "durationMs")]
    assert observed == ["create-order", status, "1 order found", 12]
    srt = video.with_suffix(".captions.srt").read_text()
    assert f"{status} create-order: 1 order found" in srt
    frame = Frame(video, probe(video)[2] - 0.3)
    rows = range(600, 720)
    assert frame.has_color(STATUS_COLORS[status], rows), f"bar lacks the {status} color"
    assert len(results_directories(video)) == 1


INVALID_RESULTS = {
    "missing": None,
    "broken": "{not json",
    "wrong_id": result_json("other", "PASS"),
    "unknown_status": result_json("create-order", "OK"),
    "no_duration": json.dumps(
        {
            "id": "create-order",
            "status": "PASS",
            "message": "m",
            "timestamp": "2026-12-26T10:00:00Z",
        }
    ),
    "broken_then_valid": "{not json",
}


@pytest.mark.parametrize("case", INVALID_RESULTS)
def test_unverified_result(tmp_path, case):
    lines = ['@result "create-order"', "Sleep 1s"]
    body = "Set CaptionResultTimeout 1s\n\n" + browser_segment(page_url(tmp_path), *lines)
    payload = INVALID_RESULTS[case]
    steps = [("create-order.json", payload, 0)] if payload else []
    if case == "broken_then_valid":
        steps.append(("create-order.json", result_json("create-order", "PASS"), 0.4))

    with verifier(tmp_path, *steps):
        result, video = record(tmp_path, body)

    recovers = case == "broken_then_valid"
    assert result.exit_code == (0 if recovers else 1), (
        f"unverified result must fail the run: exit {result.exit_code}"
    )
    assert video.exists()
    assert video.with_suffix(".captions.srt").exists()
    assert entries(video, "result")[0]["status"] == ("PASS" if recovers else "UNVERIFIED")
    if not recovers:
        assert "Unverified results: create-order" in flat(result.output)


def tmux(*args: str) -> int:
    return subprocess.run(["tmux", *args], capture_output=True).returncode


@pytest.fixture
def stale_session(tmp_path):
    """A demorec-default tmux session that an earlier run left with another results path."""
    old = f"DEMOREC_RESULTS_DIR={tmp_path}"
    command = ["new-session", "-d", "-s", "demorec-default", "env", old, "bash", "--norc"]
    created = tmux(*command) == 0
    yield "demorec-default"
    if created:
        tmux("kill-session", "-t", "=demorec-default")


def test_verifier_environment(tmp_path, stale_session):
    writer = tmp_path / "write.sh"
    payload = result_json("%s", "PASS")
    writer.write_text(f'printf \'{payload}\' "$1" > "$DEMOREC_RESULTS_DIR/$1.json"\n')
    body = "Set CaptionResultTimeout 5s\n\n"
    body += f'@mode terminal\nType "sh {writer} one"\nEnter\n@result "one"\nSleep 1s\n\n'
    body += f'@mode terminal\nname server\n\nType "sh {writer} two"\nEnter\n@result "two"\n'

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, f"results are unverified: {flat(result.output)}"
    assert [r["status"] for r in entries(video, "result")] == ["PASS", "PASS"]
    (directory,) = results_directories(video)
    assert sorted(p.name for p in directory.iterdir()) == ["one.json", "two.json"]
    assert tmux("has-session", "-t", f"={stale_session}") == 0, "the older session was removed"


@pytest.fixture
def private_tmux(monkeypatch):
    """A tmux server of its own. The folder name is short because socket paths have a limit."""
    with tempfile.TemporaryDirectory(prefix="demorec-") as folder:
        monkeypatch.setenv("TMUX_TMPDIR", folder)
        monkeypatch.delenv("TMUX", raising=False)
        yield
        tmux("kill-server")


@pytest.mark.parametrize("ending", ["", 'Type "exit"\nEnter\nSleep 1s\n'], ids=["open", "exited"])
def test_run_uses_only_its_own_shell(tmp_path, private_tmux, ending):
    other = "demorec-default-0a1b2c3d"
    shell = ["env", "DEMOREC_RESULTS_DIR=other", "bash", "--norc"]
    assert tmux("new-session", "-d", "-s", other, *shell) == 0
    seen = tmp_path / "seen.txt"
    typed = f"echo [$DEMOREC_RESULTS_DIR] $(tmux show-options -v status) > {seen}"

    result, _ = record(tmp_path, f'@mode terminal\nType "{typed}"\nEnter\nSleep 1s\n{ending}')

    assert result.exit_code == 0, result.output
    text = seen.read_text().strip() if seen.exists() else None
    assert text == "[] off", f"the run did not use a shell of its own: {text}"
    assert tmux("has-session", "-t", f"={other}") == 0, "the run closed another shell"
    assert tmux("has-session", "-t", "=demorec-default") != 0, "the run left its own shell"


def test_fresh_results_directory(tmp_path):
    lines = ['@result "create-order"', "Sleep 1s"]
    body = "Set CaptionResultTimeout 1s\n\n" + browser_segment(page_url(tmp_path), *lines)

    with verifier(tmp_path, ("create-order.json", result_json("create-order", "PASS"), 0)):
        first, video = record(tmp_path, body)
    (old,) = results_directories(video)
    before = {p.name: p.read_text() for p in old.iterdir()}
    second, _ = record(tmp_path, body)

    assert first.exit_code == 0, first.output
    assert second.exit_code == 1, f"an old result was reused: exit {second.exit_code}"
    assert len(results_directories(video)) == 2
    assert {p.name: p.read_text() for p in old.iterdir()} == before
    assert entries(video, "result")[0]["status"] == "UNVERIFIED"


def test_short_display_warning(tmp_path):
    lines = ['@caption "First"', "Sleep 1s", '@caption "Second"', "Sleep 4s"]

    result, _ = record(tmp_path, browser_segment(page_url(tmp_path), *lines))

    assert result.exit_code == 0, result.output
    output = flat(result.output)
    assert "short caption on line 3" in output, f"no short display warning: {output}"
    assert output.count("short caption") == 1, output
    assert "First" in output and "Second" not in output


def test_minimum_duration(tmp_path):
    shots = [tmp_path / f"shot{i}.png" for i in range(3)]
    lines = []
    for note, shot in zip(["One", "Two", "Three"], shots):
        lines += [f'@caption "{note}"', "Sleep 0.5s", f'Screenshot "{shot}"']
    body = "Set CaptionMinDuration 3s\n\n" + browser_segment(page_url(tmp_path), *lines)

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, f"minimum duration rejected: {flat(result.output)}"
    lengths = [n["end"] - n["start"] for n in entries(video, "note")]
    assert len(lengths) == 3 and min(lengths) >= 2.999, f"caption shown too briefly: {lengths}"
    duration = probe(video)[2]
    exported = transcript_data(video)["duration"]
    assert abs(duration - exported) <= 0.1, f"video lasts {duration}, not {exported}"
    green_box(Frame(video, duration - 1.0))
    times = [shot.stat().st_mtime for shot in shots]
    assert max(b - a for a, b in zip(times, times[1:])) < 1.5, "the live run waited"
    assert "short caption" not in result.output


class ToneEngine:
    """Stand in for text-to-speech with a 0.5 second tone."""

    def synthesize(self, text: str, output: Path):
        source = "sine=frequency=440:duration=0.5"
        command = ["ffmpeg", "-v", "quiet", "-y", "-f", "lavfi", "-i", source, str(output)]
        subprocess.run(command, check=True)


def tone_starts(video: Path, rate: int = 8000) -> list[float]:
    """Return the times at which sound starts after at least 0.3 seconds of silence."""
    command = ["ffmpeg", "-v", "quiet", "-i", str(video), "-f", "s16le", "-ac", "1"]
    data = subprocess.check_output([*command, "-ar", str(rate), "-"])
    starts, last_loud = [], -rate
    for index, sample in enumerate(memoryview(data).cast("h")):
        if abs(sample) > 500:
            if index - last_loud > 0.3 * rate:
                starts.append(index / rate)
            last_loud = index
    return starts


def cue_starts(srt: str) -> list[float]:
    stamps = re.findall(r"^(\d+):(\d+):(\d+),(\d+) -->", srt, re.MULTILINE)
    return [int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000 for h, m, s, ms in stamps]


def test_narration_stays_in_sync(tmp_path, monkeypatch):
    monkeypatch.setattr("demorec.runner.get_tts_engine", lambda voice: ToneEngine())
    lines = ['# @narrate:during "first words"', "Sleep 1s", '@caption "Hidden"', "Sleep 0.5s"]
    lines += ["@caption clear", "Sleep 1s", '# @narrate:during "second words"', "Sleep 1s"]
    body = "# @voice edge:jenny\n" + browser_segment(page_url(tmp_path), *lines)

    plain, plain_video = record(tmp_path, body, "plain")
    held, held_video = record(tmp_path, "Set CaptionMinDuration 3s\n\n" + body, "held")

    assert plain.exit_code == held.exit_code == 0, plain.output + held.output
    plain_srt = plain_video.with_suffix(".srt").read_text()
    held_srt = held_video.with_suffix(".srt").read_text()
    for srt in (plain_srt, held_srt):
        assert "first words" in srt and "second words" in srt and "Hidden" not in srt
    first, second = cue_starts(plain_srt)
    assert abs(second - first - 2.5) <= 0.2, (first, second)
    note = entries(plain_video, "note")[0]
    hold = 3 - (note["end"] - note["start"])
    held_first, held_second = cue_starts(held_srt)
    moved = (held_second - held_first) - (second - first)
    assert abs(moved - hold) <= 0.1, f"the second cue did not move: {moved:.2f}, not {hold:.2f}"
    plain_tones, held_tones = tone_starts(plain_video), tone_starts(held_video)
    tone_moved = (held_tones[1] - held_tones[0]) - (plain_tones[1] - plain_tones[0])
    assert abs(tone_moved - hold) <= 0.1, f"the second tone moved {tone_moved:.2f}"


LIGHT = (0xF6, 0xF8, 0xFA)
DRACULA = (0x28, 0x2A, 0x36)
INVALID_SETTINGS = [
    "Set CaptionTheme blue",
    "Set CaptionAccent red",
    "Set CaptionFontSize 0",
    "Set CaptionFontSize big",
    "Set CaptionLayout stretch",
    "Set CaptionMinDuration -1s",
    "Set CaptionColour #ffffff",
    "Set CaptionResultTimeout 0s",
    "Set CaptionMinDuration 0s",
]


def capture_top(frame: Frame) -> int:
    """Return the first row of the terminal capture, which is the height of the top bar."""
    return next(y for y in range(frame.height) if frame.is_color(640, y, DRACULA))


def test_caption_style(tmp_path):
    captions = '@mode terminal\n{}\n@title "T"\n@step "S"\nSleep 1s\n'
    style = ["Set CaptionTheme light", "Set CaptionAccent #ff00ff"]
    style += ["Set CaptionFontSize 40", "Set CaptionFont monospace"]

    default, default_video = record(tmp_path, captions.format(style[0]), "default")
    styled, video = record(tmp_path, captions.format("\n".join(style)), "styled")

    assert styled.exit_code == 0, f"caption style rejected: {flat(styled.output)}"
    assert default.exit_code == 0, default.output
    frame = Frame(video, probe(video)[2] - 0.3)
    assert frame.is_color(2, 2, LIGHT), f"bar is not light: {frame.pixel(2, 2)}"
    height = capture_top(frame)
    smaller = capture_top(Frame(default_video, probe(default_video)[2] - 0.3))
    assert height > smaller > 0, (height, smaller)
    assert frame.has_color((255, 0, 255), range(height)), "progress is not magenta"
    assert frame.is_color(640, 600, DRACULA), f"terminal theme changed: {frame.pixel(640, 600)}"
    for line in INVALID_SETTINGS:
        invalid, _ = record(tmp_path, line + "\n" + captions.format(""), "invalid")
        assert invalid.exit_code == 1 and "Line 1" in invalid.output, (line, invalid.output)


# Each word is wider than half a bar at 1280x720, so each takes its own line
WIDE_WORD = "M" * 40


def test_overflow_rejected(tmp_path):
    url = page_url(tmp_path)

    def note(name: str, text: str):
        return record(tmp_path, browser_segment(url, f'@caption "{text}"', "Sleep 1s"), name)

    three, video = note("three", " ".join([WIDE_WORD] * 3))
    assert three.exit_code == 0 and video.exists(), three.output
    four, video = note("four", " ".join([WIDE_WORD] * 4))
    assert four.exit_code == 1, f"four-line note was accepted: exit {four.exit_code}"
    assert "Line 3" in four.output and not video.exists(), four.output
    link, video = note("link", "https://example.com/" + "a" * 200)
    assert link.exit_code == 1 and "Line 3" in link.output and not video.exists(), link.output

    message = " ".join([WIDE_WORD] * 4)
    body = browser_segment(url, '@result "create-order"', "Sleep 1s")
    with verifier(tmp_path, ("create-order.json", result_json("create-order", "PASS", message), 0)):
        result, video = record(tmp_path, body, "message")

    assert result.exit_code == 0, result.output
    assert "create-order message does not fit" in flat(result.output)
    assert entries(video, "result")[0]["message"] == message
    assert message in video.with_suffix(".captions.srt").read_text()


SUMMARY_CASES = {
    "one_failed": ({"a": "PASS", "b": "FAIL"}, "FAIL", "1 passed, 1 failed"),
    "one_skipped": ({"a": "PASS", "b": "SKIPPED"}, "SKIPPED", "1 passed, 1 skipped"),
    "one_missing": ({"a": None}, "UNVERIFIED", "1 unverified"),
    "no_checks": ({}, "UNVERIFIED", "No checks ran"),
}


@pytest.mark.parametrize("case", SUMMARY_CASES)
def test_summary_card(tmp_path, case):
    checks, outcome, tally = SUMMARY_CASES[case]
    lines = ['@title "T"', *[f'@result "{name}"' for name in checks], "Sleep 1s", "@summary 2s"]
    body = "Set CaptionResultTimeout 1s\n\n" + browser_segment(page_url(tmp_path), *lines)
    steps = [(f"{n}.json", result_json(n, status), 0) for n, status in checks.items() if status]

    with verifier(tmp_path, *steps):
        result, video = record(tmp_path, body)

    summary = transcript_data(video).get("summary")
    assert summary, f"summary is missing: {flat(result.output)}"
    assert result.exit_code == (1 if None in checks.values() else 0), result.output
    assert summary["outcome"] == outcome
    assert [c["id"] for c in summary["checks"]] == list(checks)
    statuses = [status or "UNVERIFIED" for status in checks.values()]
    assert summary["counts"] == {name: statuses.count(name) for name in STATUS_COLORS}
    assert f"Summary: {outcome} ({tally})" in video.with_suffix(".captions.srt").read_text()
    duration = probe(video)[2]
    assert abs(duration - entries(video, "title")[0]["end"] - 2) <= 0.1
    assert not Frame(video, duration - 1.0).has_color(GREEN, range(0, 720, 4))


def preview(tmp_path: Path, body: str, name: str):
    """Preview a script and return the CLI result and the exported caption file."""
    script = tmp_path / f"{name}.demorec"
    script.write_text(body)
    output = tmp_path / name
    result = CliRunner().invoke(main, ["preview", str(script), "-o", str(output)])
    return result, output / f"{name}.captions.json"


def preview_texts(export: Path) -> list[str]:
    return [c["text"] for c in json.loads(export.read_text())["captions"]]


def test_preview_browser(tmp_path):
    url = page_url(tmp_path)
    body = '@title "Browser"\n' + browser_segment(url, '@step "Open"', "Sleep 0.5s")
    body += browser_segment(url, '@step "Submit"', "Sleep 0.5s")
    missing = "Set CaptionResultTimeout 1s\n\n" + browser_segment(url, '@result "gone"')
    source = tmp_path / "code.txt"
    source.write_text("".join(f"line {n}\n" for n in range(1, 11)))
    keys = [f"vim -u NONE -N {source}", "Enter", ":set number", "Enter", "3G", "V", "5G"]
    typed = [key if key == "Enter" else f'Type "{key}"' for key in keys]
    terminal = ["@mode terminal", '@caption "Vim"', *typed, "Sleep 1s", "Escape"]
    terminal += ['Type ":q!"', "Enter", "@mode terminal", '@caption "Shell"', 'Type "true"']

    result, export = preview(tmp_path, body, "browser")
    vim, vim_export = preview(tmp_path, "\n".join(terminal) + "\n", "vim")
    gone, _ = preview(tmp_path, missing, "missing")

    assert result.exit_code == 0, result.output
    assert export.exists(), "preview wrote no caption file"
    assert preview_texts(export) == ["Browser", "Open", "Submit"]
    printed = flat(result.output)
    assert re.search(r"\d+\.\d\ds - +\d+\.\d\ds +Step 2/2: Submit", printed), printed
    assert vim.exit_code == 0, vim.output
    assert preview_texts(vim_export) == ["Vim", "Shell"]
    assert "Checkpoint 1" in vim.output and "1/1 passed" in vim.output, vim.output
    assert gone.exit_code == 1 and "Unverified results: gone" in flat(gone.output), gone.output
    assert not list(tmp_path.rglob("*.mp4"))


def steady_clock(monkeypatch):
    """Stand in for the system clock of captions. It moves in steps of half a second."""
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() // 0.5 * 0.5)
    monkeypatch.setattr("demorec.caption_timeline.time", clock)


def fast_clock(monkeypatch):
    """Stand in for the caption and command clocks. Both run ahead of the video.

    Events on a last line therefore always come after the last picture.
    """
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() * 1.5)
    monkeypatch.setattr("demorec.caption_timeline.time", clock)
    commands = SimpleNamespace(time=lambda: time.time() * 1.5)
    monkeypatch.setattr("demorec.modes.time", commands)


def pass_files(*ids: str) -> list[tuple[str, str, float]]:
    return [(f"{name}.json", result_json(name, "PASS"), 0) for name in ids]


def test_result_ends(tmp_path):
    events = ['@title "T1"', '@step "S1"', '@result "a"', '@step "S2"', '@result "b"']
    events += ['@title "T2"', '@result "c"', "@result clear", '@result "d"', "@clear all"]
    lines = [line for event in events for line in (event, "Sleep 0.5s")]
    body = browser_segment(page_url(tmp_path), *lines)

    with verifier(tmp_path, *pass_files("a", "b", "c", "d")):
        result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    spans = {c["text"]: c for c in transcript_data(video)["captions"]}
    assert abs(spans["a"]["end"] - spans["S2"]["start"]) <= 0.01, "a survived the new step"
    assert abs(spans["b"]["end"] - spans["T2"]["start"]) <= 0.01, "b survived the new title"
    length = spans["c"]["end"] - spans["c"]["start"]
    assert 0.4 <= length <= 0.8, f"@result clear did not end c: {length}"
    assert spans["T2"]["end"] > spans["c"]["end"]
    assert spans["d"]["end"] <= probe(video)[2] - 0.3, "d survived @clear all"


@needs_marp
def test_presentation_captions(tmp_path):
    slides = tmp_path / "slides.md"
    slides.write_text("---\nmarp: true\n---\n\n# One\n\n---\n\n# Two\n")
    body = f'@mode presentation "{slides}"\n@caption "Before"\nSlide 1\nSleep 2s\n'
    body += '@caption "After"\n'

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    notes = entries(video, "note")
    assert [n["text"] for n in notes] == ["Before", "After"]
    before, after = notes
    assert probe(video)[2] - before["start"] > 1, f"Before starts too late: {before}"
    assert after["start"] - before["start"] >= 1.9, (before, after)


def test_result_field_rules(tmp_path):
    cases = {
        "numeric_time": {"timestamp": 123},
        "word_time": {"timestamp": "yesterday"},
        "bool_duration": {"durationMs": True},
        "negative_duration": {"durationMs": -1},
        "zero_duration": {"durationMs": 0},
    }
    lines = [*[f'@result "{name}"' for name in cases], "Sleep 1s"]
    body = "Set CaptionResultTimeout 300ms\n\n" + browser_segment(page_url(tmp_path), *lines)
    steps = [(f"{n}.json", result_json(n, "PASS", **change), 0) for n, change in cases.items()]

    with verifier(tmp_path, *steps):
        result, video = record(tmp_path, body)

    assert result.exit_code == 1, result.output
    found = {r["id"]: r for r in entries(video, "result")}
    for name, change in list(cases.items())[:4]:
        (field,) = change
        assert found[name]["status"] == "UNVERIFIED", f"{name} was accepted"
        assert field in found[name]["message"], found[name]
    assert found["zero_duration"]["status"] == "PASS", found["zero_duration"]


def test_late_result(tmp_path):
    shot = tmp_path / "shot.png"
    lines = [f'Screenshot "{shot}"', '@result "late"', "Sleep 1s"]
    body = "Set CaptionResultTimeout 10s\n\n" + browser_segment(page_url(tmp_path), *lines)

    with verifier(tmp_path, ("late.json", result_json("late", "PASS"), 1.0), after=shot):
        result, video = record(tmp_path, body)

    assert result.exit_code == 0, flat(result.output)
    assert entries(video, "result")[0]["status"] == "PASS"


@pytest.mark.parametrize("directive", ['@result "a"', "@summary 2s"])
def test_repeated_directives_rejected(tmp_path, directive):
    lines = [directive, directive]
    body = "Set CaptionResultTimeout 100ms\n\n" + browser_segment(page_url(tmp_path), *lines)

    result, video = record(tmp_path, body)

    assert result.exit_code == 1, f"repeated {directive} accepted: exit {result.exit_code}"
    assert "Line 6" in result.output, result.output
    assert not video.exists()


def test_summary_card_content(tmp_path):
    body = browser_segment(page_url(tmp_path), "Sleep 1s", "@summary 2s")
    body = '@title "T"\n' + body

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    card_start = entries(video, "title")[0]["end"]
    assert Frame(video, card_start - 0.3).is_color(640, 400, GREEN), "page hidden before card"
    frame = Frame(video, probe(video)[2] - 1.0)
    band = frame.rows_with(AMBER)
    assert band, "no amber outcome band"
    assert frame.has_color(WHITE, range(max(band) + 1, frame.height)), "no tally below outcome"


def test_large_summary_card_rejected(tmp_path):
    lines = [*[f'@result "check-{n:02d}"' for n in range(1, 31)], "@summary 2s"]
    body = "Set CaptionResultTimeout 100ms\n\n" + browser_segment(page_url(tmp_path), *lines)

    result, video = record(tmp_path, body)

    assert result.exit_code == 1, f"card of 30 checks accepted: exit {result.exit_code}"
    assert "The summary card does not fit" in flat(result.output), result.output
    assert not video.exists() and not results_directories(video)


def test_explicit_steps(tmp_path):
    lines = ['@step 1/3 "A"', "Sleep 1s", '@step 2/4 "B"', "Sleep 1s", '@step 3/3 "C"']
    body = browser_segment(page_url(tmp_path), *lines, "Sleep 1s")

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    steps = entries(video, "step")
    assert [(s["number"], s["total"]) for s in steps] == [(1, 3), (2, 4), (3, 3)]
    frame = Frame(video, (steps[1]["start"] + steps[1]["end"]) / 2)
    assert any(frame.is_color(600, y, ACCENT) for y in range(40, 52)), "progress is too short"
    assert not any(frame.is_color(680, y, ACCENT) for y in range(40, 52)), "progress is too long"


def test_short_caption_later_in_video(tmp_path, monkeypatch):
    steady_clock(monkeypatch)
    lines = ['@caption 3s "Exact"', "Sleep 4s", '@caption "Late"', "Sleep 1s"]

    result, _ = record(tmp_path, browser_segment(page_url(tmp_path), *lines))

    assert result.exit_code == 0, result.output
    output = flat(result.output)
    assert output.count("short caption") == 1, output
    assert "short caption on line 5" in output, output


def test_picture_follows_captions(tmp_path):
    lines = ["Sleep 1s", '@caption "MMMM"', "Sleep 1s", "@caption clear", "Sleep 1s"]

    result, video = record(tmp_path, browser_segment(page_url(tmp_path), *lines))

    assert result.exit_code == 0, result.output
    (note,) = entries(video, "note")
    bar = range(678, 720)

    def shown(at: float) -> bool:
        return Frame(video, at).has_color(WHITE, bar)

    assert shown((note["start"] + note["end"]) / 2), "note is not drawn"
    assert not shown(note["start"] - 0.4), "note is drawn before it starts"
    assert not shown(note["end"] + 0.4), "note is drawn after it is cleared"


def test_adjacent_captions(tmp_path, monkeypatch):
    steady_clock(monkeypatch)
    lines = ['@title "T"', '@step "S"', '@caption "a\\nb\\nc"', '@caption "short"', "Sleep 2s"]

    result, video = record(tmp_path, browser_segment(page_url(tmp_path), *lines))

    assert result.exit_code == 0, result.output
    title, step = entries(video, "title")[0], entries(video, "step")[0]
    assert step["start"] - title["start"] >= 0.0009, (title["start"], step["start"])
    bottom = green_box(Frame(video, probe(video)[2] - 0.3))[3]
    assert abs(bottom - 620) <= 2, (
        f"the replaced three-line note does not set the bar height: capture ends at {bottom}"
    )


RESULT_RUN = {"a": "PASS", "b": "FAIL", "c": "BLOCKED"}


def bar_status(frame: bytes) -> str | None:
    """Return the status whose color is in one decoded bottom bar."""
    pixels = set(zip(frame[::3], frame[1::3], frame[2::3]))

    def shown(rgb: tuple[int, ...]) -> bool:
        return any(all(abs(a - b) <= 20 for a, b in zip(pixel, rgb)) for pixel in pixels)

    return next((s for s in RESULT_RUN.values() if shown(STATUS_COLORS[s])), None)


def shown_statuses(video: Path) -> list[str]:
    """Return the statuses in the bottom bar in frame order, without repeats in a row."""
    command = ["ffmpeg", "-v", "quiet", "-i", str(video), "-vf"]
    command += ["crop=1280:80:0:640,scale=320:20:flags=neighbor", "-fps_mode", "passthrough"]
    data = subprocess.check_output([*command, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
    size = 320 * 20 * 3
    found = [bar_status(data[i : i + size]) for i in range(0, len(data), size)]
    return [status for status, _ in groupby(filter(None, found))]


@pytest.mark.parametrize("case", ["last_line", "next_block", "narrated"])
def test_every_caption_is_on_a_frame(tmp_path, monkeypatch, case):
    fast_clock(monkeypatch)
    monkeypatch.setattr("demorec.runner.get_tts_engine", lambda voice: ToneEngine())
    url = page_url(tmp_path)
    speech = ['# @narrate:during "words"'] if case == "narrated" else []
    lines = [*speech, "Sleep 1s", *[f'@result "{name}"' for name in RESULT_RUN]]
    body = "# @voice edge:jenny\n" + browser_segment(url, *lines)
    if case == "next_block":
        body += f'@mode browser\n@step "Next"\nNavigate "{url}"\nSleep 4s\n'
    steps = [(f"{n}.json", result_json(n, status), 0) for n, status in RESULT_RUN.items()]

    with verifier(tmp_path, *steps):
        result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    assert [r["status"] for r in entries(video, "result")] == list(RESULT_RUN.values())
    assert set(shown_statuses(video)) == set(RESULT_RUN.values()), "a caption is on no frame"
    assert flat(result.output).count("short caption") == 3, result.output


def test_adjacent_captions_at_60_fps(tmp_path, monkeypatch):
    # The clock stands still, so the captions start exactly 1 ms apart on every run
    clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr("demorec.caption_timeline.time", clock)
    statuses = [*RESULT_RUN.values()] * 6
    steps = [(f"r{i}.json", result_json(f"r{i}", s), 0) for i, s in enumerate(statuses)]
    lines = [f'@result "r{i}"' for i in range(len(statuses))]
    body = "Set Framerate 60\n" + browser_segment(page_url(tmp_path), *lines, "Sleep 1s")

    with verifier(tmp_path, *steps):
        result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    assert [r["status"] for r in entries(video, "result")] == statuses
    assert shown_statuses(video) == statuses, "a caption is on no frame"


def test_hold_position(tmp_path):
    turn_blue = "document.addEventListener('keydown', () => document.body.style.background = "
    url = page_url(tmp_path, turn_blue + "'#0000ff');")
    lines = ["Sleep 0.5s", '@caption 1s "Wait"', "Sleep 1.3s", 'Press "b"', "Sleep 1.5s"]
    body = "Set CaptionMinDuration 3s\n\n" + browser_segment(url, *lines)

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    (note,) = entries(video, "note")
    assert abs(note["end"] - note["start"] - 3) <= 0.01, note
    held = Frame(video, note["end"] - 0.2)
    assert held.is_color(640, 300, GREEN), f"page moved during the hold: {held.pixel(640, 300)}"
    last = Frame(video, probe(video)[2] - 0.3)
    assert last.is_color(640, 300, BLUE), last.pixel(640, 300)


def test_hold_under_one_second(tmp_path):
    lines = ['@caption 2.5s "x"', "Sleep 4s"]
    body = "Set CaptionMinDuration 3s\n\n" + browser_segment(page_url(tmp_path), *lines)

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, flat(result.output)
    (note,) = entries(video, "note")
    assert abs(note["end"] - note["start"] - 3) <= 0.01, note
    assert abs(probe(video)[2] - transcript_data(video)["duration"]) <= 0.1


def test_before_narration_across_hold(tmp_path, monkeypatch):
    monkeypatch.setattr("demorec.runner.get_tts_engine", lambda voice: ToneEngine())
    lines = ['@caption 0.7s "x"', "Sleep 0.5s", '# @narrate:before "words"', "Sleep 1s"]
    body = "# @voice edge:jenny\nSet CaptionMinDuration 3s\n\n"

    result, video = record(tmp_path, body + browser_segment(page_url(tmp_path), *lines))

    assert result.exit_code == 0, result.output
    (note,) = entries(video, "note")
    (cue,) = cue_starts(video.with_suffix(".srt").read_text())
    assert abs(cue - (note["end"] - 0.2)) <= 0.1, (cue, note)


def test_speech_on_last_command_stays_in_sync(tmp_path, monkeypatch):
    fast_clock(monkeypatch)
    monkeypatch.setattr("demorec.runner.get_tts_engine", lambda voice: ToneEngine())
    url = page_url(tmp_path)
    body = "# @voice edge:jenny\nSet CaptionMinDuration 3s\n\n"
    lines = ["Sleep 1s", '# @narrate:during "words"', 'Press "a"', '@caption "Done"']
    body += browser_segment(url, *lines)
    body += f'@mode browser\n@step "Next"\nNavigate "{url}"\nSleep 4s\n'

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    (note,) = entries(video, "note")
    (cue,) = cue_starts(video.with_suffix(".srt").read_text())
    assert abs(cue - note["start"]) <= 0.1, (cue, note)


def record_speech(tmp_path, monkeypatch, body):
    """Record captioned speech with a tone and return the video and its only cue start."""
    monkeypatch.setattr("demorec.runner.get_tts_engine", lambda voice: ToneEngine())
    head = "# @voice edge:jenny\nSet CaptionMinDuration 3s\n\n"

    result, video = record(tmp_path, head + body)

    assert result.exit_code == 0, result.output
    (cue,) = cue_starts(video.with_suffix(".srt").read_text())
    return video, cue


def test_before_speech_on_last_command_stays_in_sync(tmp_path, monkeypatch):
    fast_clock(monkeypatch)
    url = page_url(tmp_path)
    lines = ["Sleep 1s", '# @narrate:before "words"', 'Press "a"', '@caption "Done"']
    body = browser_segment(url, *lines)
    body += f'@mode browser\n@step "Next"\nNavigate "{url}"\nSleep 4s\n'

    video, cue = record_speech(tmp_path, monkeypatch, body)

    (note,) = entries(video, "note")
    assert abs(cue - (note["start"] - 0.5)) <= 0.1, (cue, note)


def test_after_narration_across_hold(tmp_path, monkeypatch):
    lines = ['@caption 0.2s "x"', "Sleep 0.5s", '@caption 0.7s "y"']
    lines += ['# @narrate:after "words"', "Sleep 1s"]

    video, cue = record_speech(tmp_path, monkeypatch, browser_segment(page_url(tmp_path), *lines))

    note = entries(video, "note")[1]
    assert abs(cue - (note["end"] + 0.3)) <= 0.1, (cue, note)


def test_narration_without_captions(tmp_path, monkeypatch):
    monkeypatch.setattr("demorec.runner.get_tts_engine", lambda voice: ToneEngine())
    lines = ['# @narrate:during "words"', "Sleep 1s"]
    body = "# @voice edge:jenny\n" + browser_segment(page_url(tmp_path), *lines)

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    assert len(cue_starts(video.with_suffix(".srt").read_text())) == 1
    assert sorted(p.name for p in video.parent.iterdir()) == ["demo.mp4", "demo.srt"]


@pytest.mark.parametrize("case", ["browser", pytest.param("presentation", marks=needs_marp)])
def test_speech_after_replaced_captions(tmp_path, monkeypatch, case):
    slides = tmp_path / "slides.md"
    slides.write_text("---\nmarp: true\n---\n\n# One\n\n---\n\n# Two\n")
    speech = '# @narrate:during "words"'
    stacked = ["Sleep 1s", '@caption "One"', '@caption "Two"', '@caption "Three"', speech]
    talk = [f'@mode presentation "{slides}"', '@caption "One"', "Sleep 0.5s", '@caption "Two"']
    talk += [speech, "Slide 1", "Sleep 2s", ""]
    scripts = {
        "browser": (browser_segment(page_url(tmp_path), *stacked, "Sleep 1s"), "Three", 0.1),
        "presentation": ("\n".join(talk), "Two", 1.5),
    }
    body, text, limit = scripts[case]

    video, cue = record_speech(tmp_path, monkeypatch, body)

    starts = {note["text"]: note["start"] for note in entries(video, "note")}
    assert abs(cue - starts[text]) < limit, f"{case} speech is out of place: {cue}, {starts}"


DURING, BEFORE = '# @narrate:during "words"', '# @narrate:before "words"'
LATE_SPEECH = {
    "between": (['@caption "One"', DURING, 'Press "a"', '@caption "Two"'], 0.0),
    "during": ([DURING, 'Press "a"', '@caption "One"', '@caption "Two"'], 0.0),
    "before": ([BEFORE, 'Press "a"', '@caption "One"', '@caption "Two"'], 0.5),
}


@pytest.mark.parametrize("case", LATE_SPEECH)
def test_late_speech_keeps_its_place(tmp_path, monkeypatch, case):
    fast_clock(monkeypatch)
    lines, lead = LATE_SPEECH[case]
    url = page_url(tmp_path)
    body = browser_segment(url, "Sleep 1s", *lines)
    body += f'@mode browser\n@step "Next"\nNavigate "{url}"\nSleep 4s\n'

    video, cue = record_speech(tmp_path, monkeypatch, body)

    starts = {note["text"]: note["start"] for note in entries(video, "note")}
    expected = starts["One"] - lead
    assert abs(cue - expected) < 0.1, f"{case} speech is out of place: {cue}, {starts}"


def test_caption_lines_are_not_commands(tmp_path):
    script = tmp_path / "count.demorec"
    script.write_text('@title "T"\n@mode browser\nNavigate "about:blank"\n@step "S"\nSleep 1s\n')

    result = CliRunner().invoke(main, ["validate", str(script)])

    assert result.exit_code == 0, result.output
    output = flat(result.output)
    assert "Segments: 1" in output and "Total commands: 2" in output, output


def test_hold_stays_on_its_own_segment(tmp_path, monkeypatch):
    fast_clock(monkeypatch)
    blue = tmp_path / "blue.html"
    blue.write_text("<body style='margin:0;background:#0000ff'>")
    body = 'Set CaptionMinDuration 3s\n\n@title "T"\n'
    body += browser_segment(page_url(tmp_path), "Sleep 1s", '@result "a"')
    body += f'@mode browser\n@step "Next"\nNavigate "{blue.as_uri()}"\nSleep 4s\n'

    with verifier(tmp_path, *pass_files("a")):
        result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    (held,) = entries(video, "result")
    length = held["end"] - held["start"]
    frames = [Frame(video, held["start"] + length * part) for part in (0.1, 0.5, 0.9)]
    pixels = [frame.pixel(640, 300) for frame in frames]
    assert all(frame.is_color(640, 300, GREEN) for frame in frames), f"not green: {pixels}"
    assert frames[1].has_color(STATUS_COLORS["PASS"], range(600, 720)), "no PASS result"
    (title,), (step,) = entries(video, "title"), entries(video, "step")
    assert length >= 2.999 and abs(held["end"] - step["start"]) <= 0.01, (held, step)
    assert abs(title["end"] - transcript_data(video)["duration"]) <= 0.01, title
    last = Frame(video, probe(video)[2] - 0.3)
    assert last.is_color(640, 300, BLUE), last.pixel(640, 300)
    assert not last.has_color(STATUS_COLORS["PASS"], range(600, 720)), "result stayed"


def test_expand_with_both_bars(tmp_path):
    lines = ['@title "T"', '@caption "N"', "Sleep 1s"]
    body = "Set CaptionLayout expand\n\n" + browser_segment(page_url(tmp_path), *lines)

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, result.output
    width, height, duration = probe(video)
    assert (width, height) == (1280, 804)
    _, top, _, bottom = green_box(Frame(video, duration - 0.3))
    assert abs(top - 42) <= 2 and abs(bottom - 762) <= 2, (top, bottom)


TALL_BARS = {
    "title_and_note": (200, ['@title "T"', '@caption "N"']),
    "title_and_step": (150, ['@title "T"', '@step "S"']),
    "result": (100, ['@result "a"']),
}


@pytest.mark.parametrize("case", [*TALL_BARS, "exactly_one_third"])
def test_capture_keeps_one_third(tmp_path, case):
    size, lines = TALL_BARS.get(case, (200, ['@title "T"']))
    settings = f"Set CaptionFontSize {size}\nSet CaptionResultTimeout 100ms\n"
    accepted = case == "exactly_one_third"
    if accepted:
        settings += "Set Height 570\n"

    body = settings + "\n" + browser_segment(page_url(tmp_path), *lines, "Sleep 1s")
    result, video = record(tmp_path, body)

    if accepted:
        assert result.exit_code == 0, result.output
        assert probe(video)[:2] == (1280, 570)
        return
    assert result.exit_code == 1, f"capture was crowded out: exit {result.exit_code}"
    assert "less than one third of the height" in flat(result.output), result.output
    assert not video.exists()


def test_three_lines_at_small_font(tmp_path):
    lines = ['@caption "a\\nb\\nc"', "Sleep 1s"]
    body = "Set CaptionFontSize 5\n\n" + browser_segment(page_url(tmp_path), *lines)

    result, video = record(tmp_path, body)

    assert result.exit_code == 0, flat(result.output)


def test_preview_later_segment(tmp_path):
    source = tmp_path / "code.txt"
    source.write_text("".join(f"line {n}\n" for n in range(1, 201)))
    keys = [f"vim -u NONE -N {source}", "Enter", ":set number", "Enter", "150G", "V", "1G"]
    typed = [key if key == "Enter" else f'Type "{key}"' for key in keys]
    body = ["@mode terminal", '@caption "First"', 'Type "true"', "Enter"]
    body += ["@mode terminal", *typed, "Sleep 1s", "Escape"]

    result, export = preview(tmp_path, "\n".join(body) + "\n", "later")

    assert result.exit_code == 1, result.output
    printed = flat(result.output)
    assert "Checkpoint 1" in printed and "Frames captured:" in printed, printed
    assert "Screenshots saved to:" in printed, printed
    second = export.parent / "segment_02"
    assert list(export.parent.glob("frame_*.txt")), "no frames of the first segment"
    assert list(second.glob("frame_*.txt")), "no frames of the second segment"
    assert list(second.glob("checkpoint_1_*.png")), "no checkpoint picture"


@needs_marp
def test_preview_summary_and_times(tmp_path):
    lines = ['@caption "N"', "Sleep 1s", "@summary"]
    body = '@title "T"\n' + browser_segment(page_url(tmp_path), *lines)
    slides = tmp_path / "slides.md"
    slides.write_text("---\nmarp: true\n---\n\n# One\n")
    mixed = browser_segment(page_url(tmp_path), "Sleep 0.5s")
    mixed += f'@mode presentation "{slides}"\n@caption "Slide"\nSleep 0.5s\n'

    started = time.monotonic()
    result, export = preview(tmp_path, body, "summary")
    elapsed = time.monotonic() - started
    skipped, _ = preview(tmp_path, mixed, "mixed")

    assert result.exit_code == 0, result.output
    data = json.loads(export.read_text())
    assert data["summary"] and data["summary"]["outcome"] == "UNVERIFIED", data
    printed = flat(result.output)
    assert "Summary: UNVERIFIED (No checks ran)" in printed, printed
    title = next(c for c in data["captions"] if c["kind"] == "title")
    assert abs(data["duration"] - title["end"] - 5) <= 0.01, data
    assert data["duration"] - 5 <= elapsed, (data["duration"], elapsed)
    assert "Captions in presentation segments" not in printed, printed
    assert skipped.exit_code == 0, skipped.output
    assert "Captions in presentation segments are not previewed" in flat(skipped.output)


@pytest.mark.parametrize("case", ["with_summary", "alone"])
def test_preview_counts_unread_results(tmp_path, case):
    unread = '@mode presentation "deck.md"\nSlide 1\n@result "b"\n'
    read = browser_segment(page_url(tmp_path), '@result "a"', "Sleep 0.5s")
    body = unread if case == "alone" else read + unread + "@summary 2s\n"

    with verifier(tmp_path, *pass_files("a")):
        result, export = preview(tmp_path, body, "out")

    summary = json.loads(export.read_text())["summary"]
    assert result.exit_code == 1, f"unread result was accepted: {flat(result.output)}"
    assert "Unverified results: b" in flat(result.output), result.output
    if case == "alone":
        assert summary is None
        return
    assert summary["outcome"] == "UNVERIFIED", summary
    found = [(check["id"], check["status"]) for check in summary["checks"]]
    assert found == [("a", "PASS"), ("b", "UNVERIFIED")], found


def test_preview_overflow_rejected(tmp_path):
    note = " ".join([WIDE_WORD] * 4)
    body = browser_segment(page_url(tmp_path), f'@caption "{note}"', "Sleep 1s")

    result, export = preview(tmp_path, body, "four")

    assert result.exit_code == 1, f"four-line note was previewed: exit {result.exit_code}"
    assert "Line 3" in flat(result.output), result.output
    assert not export.exists()


def test_preview_captions_end_with_the_preview(tmp_path, monkeypatch):
    # The captions and the end of the preview share one clock reading
    readings = chain([0.0], repeat(10.0))
    clock = SimpleNamespace(monotonic=lambda: next(readings))
    monkeypatch.setattr("demorec.caption_timeline.time", clock)
    body = browser_segment(page_url(tmp_path), '@caption "First"', '@caption "Second"')

    result, export = preview(tmp_path, body, "trailing")

    assert result.exit_code == 0, result.output
    data = json.loads(export.read_text())
    assert [c["text"] for c in data["captions"]] == ["First", "Second"], data
    assert data["duration"] == 10, data
    for caption in data["captions"]:
        assert 0 <= caption["start"] < caption["end"] <= data["duration"], data


def readme_caption_example() -> str:
    readme = (Path(__file__).parents[1] / "README.md").read_text()
    return readme.split("## Captions", 1)[1].split("```tape\n", 1)[1].split("```", 1)[0]


def test_trailing_comments(tmp_path):
    example = tmp_path / "readme.demorec"
    example.write_text(readme_caption_example())
    lines = ['@title "Fix #12" # shown as written', "Sleep 1s"]
    body = "Set CaptionAccent #ff00ff # magenta\n\n" + browser_segment(page_url(tmp_path), *lines)

    checked = CliRunner().invoke(main, ["validate", str(example)])
    assert checked.exit_code == 0, flat(checked.output)
    result, video = record(tmp_path, body)

    assert "Valid script" in checked.output, checked.output
    assert result.exit_code == 0, flat(result.output)
    assert [t["text"] for t in entries(video, "title")] == ["Fix #12"]


def test_caption_setting_needs_one_value(tmp_path):
    def dry_run(line: str):
        script = tmp_path / "setting.demorec"
        script.write_text(f'{line}\n\n@mode terminal\nType "a"\n')
        return CliRunner().invoke(main, ["record", str(script), "--dry-run"])

    values = ["DejaVu Sans, sans-serif", '""']
    rejected = ["Set CaptionMinDuration", *[f"Set CaptionFont {value}" for value in values]]
    for line in [*rejected, "Set CaptionTheme light dark"]:
        result = dry_run(line)
        assert result.exit_code == 1, f"{line}: exit {result.exit_code}"
        assert "Line 1" in result.output, (line, result.output)
    for line in ['Set CaptionFont "DejaVu Sans, sans-serif"', "Set Width 1280 extra"]:
        result = dry_run(line)
        assert result.exit_code == 0, (line, result.output)


def test_long_result_id_rejected(tmp_path):
    def run(check_id: str, name: str):
        body = "Set Width 360\nSet Height 640\n\n"
        body += browser_segment(page_url(tmp_path), f'@result "{check_id}"', "Sleep 1s")
        with verifier(tmp_path, *pass_files(check_id)):
            return record(tmp_path, body, name)

    long_ids = ["create_order_with_discount_and_free_shipping_applied", "-".join(["verify"] * 20)]
    for number, check_id in enumerate(long_ids):
        result, video = run(check_id, f"long{number}")
        assert result.exit_code == 1, f"{check_id}: exit {result.exit_code}"
        assert "Line 6" in flat(result.output), result.output
        assert not video.exists() and not results_directories(video)
    result, video = run("order", "short")

    assert result.exit_code == 0, result.output
    frame = Frame(video, probe(video)[2] - 0.3)
    bar_top = green_box(frame)[3]
    cut = [(x, y) for x in range(352, 360) for y in range(bar_top, 640)]
    assert not any(frame.is_color(x, y, WHITE) for x, y in cut), "text reaches the edge"


def red_bands(frame: Frame) -> list[list[int]]:
    """Return the runs of adjacent rows that have red pixels."""
    bands: list[list[int]] = []
    for row in frame.rows_with(RED):
        if not bands or row > bands[-1][-1] + 1:
            bands.append([])
        bands[-1].append(row)
    return bands


def test_summary_card_fits_or_is_rejected(tmp_path):
    def run(name: str, settings: str, count: int, failed: int = 0):
        ids = [f"check-{n:02d}" for n in range(1, count + 1)]
        statuses = {c: "FAIL" if n == failed else "PASS" for n, c in enumerate(ids, 1)}
        lines = [*[f'@result "{c}"' for c in ids], "Sleep 1s", "@summary 2s"]
        body = settings + "\n" + browser_segment(page_url(tmp_path), *lines)
        steps = [(f"{c}.json", result_json(c, status), 0) for c, status in statuses.items()]
        with verifier(tmp_path, *steps):
            return record(tmp_path, body, name)

    narrow = "Set Width 360\nSet Height 640\n"
    large = "Set Width 640\nSet Height 1280\nSet CaptionFontSize 110\n"
    rejected = {"1280x720": ("", 14), "360x640": (narrow, 14), "640x1280": (large, 0)}
    for name, (settings, count) in rejected.items():
        result, video = run(name, settings, count)
        assert result.exit_code == 1, f"{name}: exit {result.exit_code}"
        assert "The summary card does not fit" in flat(result.output), result.output
        assert not video.exists()
    result, video = run("fits", "", 13, failed=13)

    assert result.exit_code == 0, result.output
    frame = Frame(video, probe(video)[2] - 1.0)
    bands = red_bands(frame)
    assert len(bands) == 2, f"expected the outcome and check-13 in red: {len(bands)}"
    assert bands[0][-1] < frame.height / 4 and bands[1][0] > frame.height * 3 / 4, bands


def test_trailing_captions_are_shown(tmp_path):
    def run(name: str, *last: str):
        body = "Set CaptionMinDuration 3s\n\n"
        body += browser_segment(page_url(tmp_path), "Sleep 1s", *last)
        with verifier(tmp_path, *pass_files("a")):
            return record(tmp_path, body, name)

    result, video = run("notes", '@caption "First"', '@caption "Second"')
    checked, checked_video = run("check", '@result "a"')

    assert result.exit_code == checked.exit_code == 0, result.output + checked.output
    spans = [*entries(video, "note"), *entries(checked_video, "result")]
    lengths = [s["end"] - s["start"] for s in spans]
    assert len(lengths) == 3 and min(lengths) >= 2.999, f"span lengths: {lengths}"
    first, second = entries(video, "note")
    exported = transcript_data(video)["duration"]
    assert second["start"] > first["start"], (first, second)
    assert exported - first["start"] >= 5.99, (first, exported)
    duration = probe(video)[2]
    assert abs(duration - exported) <= 0.1, f"video lasts {duration}, not {exported}"
    frame = Frame(video, duration - 1.0)
    assert frame.has_color(WHITE, range(678, 720)), "the last caption is not drawn"
    green_box(frame)


def test_unsaveable_result_keeps_recording(tmp_path):
    half = "\ud83d"  # half of an emoji, written as an escape in the JSON text
    files = {
        "message": result_json("message", "PASS", f"half {half}"),
        "time": result_json("time", "PASS", timestamp=f"2026-12-26{half}10:00:00Z"),
        "deep": "[" * 200_000,
    }
    lines = [*[f'@result "{name}"' for name in files], "Sleep 1s"]
    body = "Set CaptionResultTimeout 500ms\n\n" + browser_segment(page_url(tmp_path), *lines)

    with verifier(tmp_path, *[(f"{n}.json", text, 0) for n, text in files.items()]):
        result, video = record(tmp_path, body)

    assert video.exists(), f"recording lost: {result.exception!r}"
    assert result.exit_code == 1, result.output
    assert video.with_suffix(".captions.srt").exists()
    found = entries(video, "result")
    assert [r["status"] for r in found] == ["UNVERIFIED"] * 3, found
    assert "invalid message" in found[0]["message"], found[0]
    assert "invalid timestamp" in found[1]["message"], found[1]


READ_ONLY = pytest.param(
    "demo.mp4", marks=pytest.mark.skipif(os.geteuid() == 0, reason="root can write to it")
)


@pytest.mark.parametrize("blocked", [READ_ONLY, "demo.srt"])
def test_failed_save_keeps_the_old_files(tmp_path, monkeypatch, blocked):
    monkeypatch.setattr("demorec.runner.get_tts_engine", lambda voice: ToneEngine())
    out = tmp_path / "out"
    out.mkdir()
    for name in ("demo.mp4", "demo.captions.srt"):
        (out / name).write_text(f"old {name}")
    if blocked == "demo.srt":
        (out / blocked).mkdir()  # the last file cannot be saved
    else:
        (out / blocked).chmod(0o444)

    def saved() -> dict:
        return {p.name: p.read_bytes() if p.is_file() else None for p in out.iterdir()}

    before = saved()
    lines = ['# @narrate:during "words"', "Sleep 1s", '@caption "New"', "Sleep 1s"]
    body = "# @voice edge:jenny\n" + browser_segment(page_url(tmp_path), *lines)
    result, _ = record(tmp_path, body)

    after = saved()
    assert result.exit_code == 1, result.output
    changed = [n for n in sorted({*before, *after}) if (n, before.get(n)) != (n, after.get(n))]
    assert not changed and before.keys() == after.keys(), f"changed: {changed}"


def test_saving_follows_a_link(tmp_path):
    store = tmp_path / "store.mp4"
    store.write_text("old")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "demo.mp4").symlink_to(store)

    result, video = record(tmp_path, browser_segment(page_url(tmp_path), '@title "T"', "Sleep 1s"))

    assert result.exit_code == 0, result.output
    assert video.is_symlink() and probe(store)[2] > 0


def test_odd_video_size(tmp_path):
    size = "Set Width 1281\nSet Height 721\n\n"
    url = page_url(tmp_path)

    plain, plain_video = record(tmp_path, size + browser_segment(url, "Sleep 1s"), "plain")
    body = size + browser_segment(url, '@title "T"', "Sleep 1s")
    titled, video = record(tmp_path, body, "titled")

    assert plain.exit_code == 0, plain.output
    assert titled.exit_code == 0, flat(titled.output)
    assert probe(plain_video)[:2] == probe(video)[:2] == (1280, 720)
    _, top, _, bottom = green_box(Frame(video, probe(video)[2] - 0.3))
    assert abs(top - 42) <= 2 and abs(bottom - 720) <= 2, (top, bottom)


def test_long_timestamp_fraction(tmp_path):
    stamps = {"nano": "2026-12-26T10:00:00.123456789Z", "tenth": "2026-12-26T10:00:00.1+02:00"}
    lines = [*[f'@result "{name}"' for name in stamps], "Sleep 1s"]
    body = "Set CaptionResultTimeout 500ms\n\n" + browser_segment(page_url(tmp_path), *lines)
    steps = [(f"{n}.json", result_json(n, "PASS", timestamp=t), 0) for n, t in stamps.items()]

    with verifier(tmp_path, *steps):
        result, video = record(tmp_path, body)

    assert result.exit_code == 0, flat(result.output)
    found = entries(video, "result")
    assert [(r["status"], r["timestamp"]) for r in found] == [("PASS", t) for t in stamps.values()]


def test_each_caption_is_one_srt_cue(tmp_path):
    messages = {"unix": "expected 2\n\nactual 3", "windows": "expected 2\r\n\r\nactual 3"}
    lines = [line for name in messages for line in (f'@result "{name}"', "Sleep 0.5s")]
    steps = [(f"{n}.json", result_json(n, "FAIL", text), 0) for n, text in messages.items()]

    with verifier(tmp_path, *steps):
        result, video = record(tmp_path, browser_segment(page_url(tmp_path), *lines))

    assert result.exit_code == 0, result.output
    srt = video.with_suffix(".captions.srt").read_text()
    blocks = [block.splitlines() for block in re.split(r"\n\s*\n", srt) if block.strip()]
    assert len(blocks) == 2, f"{len(blocks)} cues: {srt!r}"
    for number, block in enumerate(blocks, 1):
        assert block[0] == str(number) and " --> " in block[1], block
        assert "expected 2" in " ".join(block) and "actual 3" in " ".join(block), block
    assert [r["message"] for r in entries(video, "result")] == list(messages.values())
