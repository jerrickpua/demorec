"""Syntax of caption directives in .demorec scripts."""

import math
import re
from dataclasses import dataclass
from typing import Literal

from .tokens import parse_string, parse_time


@dataclass
class CaptionSettings:
    """Values of the Set Caption* lines."""

    theme: str = "dark"
    font: str = "sans-serif"
    font_size: int | None = None  # None is 3% of the video height
    accent: str = "#3b82f6"
    layout: str = "fit"
    result_timeout: float = 30.0
    min_duration: float | None = None
    summary_seconds: float | None = None  # set by @summary


# Setting name in lower case -> (field, parser of the value)
SETTINGS = {
    "captiontheme": ("theme", lambda value: _choice(value, ("dark", "light"))),
    "captionfont": ("font", str),
    "captionfontsize": ("font_size", lambda value: _positive_integer(value)),
    "captionaccent": ("accent", lambda value: _color(value)),
    "captionlayout": ("layout", lambda value: _choice(value, ("fit", "expand"))),
    "captionminduration": ("min_duration", lambda value: _positive_time(value)),
    "captionresulttimeout": ("result_timeout", lambda value: _positive_time(value)),
}


def _positive_integer(value: str) -> int:
    if not (value.isdecimal() and int(value) > 0):
        raise ValueError(f"expected a positive integer, got {value!r}")
    return int(value)


def _color(value: str) -> str:
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        raise ValueError(f"expected a color such as #3b82f6, got {value!r}")
    return value


def _positive_time(value: str) -> float:
    try:
        seconds = parse_time(value)
    except ValueError:
        seconds = math.nan
    if not (math.isfinite(seconds) and seconds > 0):
        raise ValueError(f"expected a time such as 5s, got {value!r}")
    return seconds


def _choice(value: str, allowed: tuple[str, ...]) -> str:
    if value.lower() not in allowed:
        raise ValueError(f"expected {' or '.join(allowed)}, got {value!r}")
    return value.lower()


def set_caption_setting(
    settings: CaptionSettings, name: str, values: list[str], line_num: int
) -> None:
    """Apply one Set Caption* line."""
    if name.lower() not in SETTINGS:
        raise ValueError(f"Line {line_num}: unknown setting {name}")
    if len(values) != 1 or not values[0]:
        raise ValueError(f"Line {line_num}: {name}: expected one non-empty value")
    field, parse = SETTINGS[name.lower()]
    try:
        setattr(settings, field, parse(values[0]))
    except ValueError as error:
        raise ValueError(f"Line {line_num}: {name}: {error}") from error


@dataclass
class Caption:
    """One caption directive."""

    kind: Literal["title", "step", "note", "result", "clear"]
    text: str = ""
    line_num: int = 0
    seconds: float | None = None  # timed note only
    number: int | None = None  # step only
    total: int | None = None  # step only
    clears: tuple[str, ...] = ()  # slots to clear when kind == "clear"


def _text(args: list[str], line_num: int) -> str:
    text = parse_string(args[0]) if len(args) == 1 else ""
    if not text:
        raise ValueError(f"Line {line_num}: expected one non-empty quoted text")
    return text


def _parse_title(args: list[str], line_num: int) -> Caption:
    return Caption("title", _text(args, line_num), line_num)


def _parse_fraction(token: str, line_num: int) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+)/(\d+)", token)
    number, total = (int(part) for part in match.groups()) if match else (0, 0)
    if not 1 <= number <= total:
        raise ValueError(f"Line {line_num}: expected n/total with 1 <= n <= total, got {token!r}")
    return number, total


def _parse_step(args: list[str], line_num: int) -> Caption:
    fraction, rest = (args[0], args[1:]) if len(args) == 2 else (None, args)
    step = Caption("step", _text(rest, line_num), line_num)
    if fraction:
        step.number, step.total = _parse_fraction(fraction, line_num)
    return step


def _seconds(token: str, line_num: int) -> float:
    try:
        return _positive_time(token)
    except ValueError as error:
        raise ValueError(f"Line {line_num}: {error}") from error


def _parse_note(args: list[str], line_num: int) -> Caption:
    if args == ["clear"]:
        return Caption("clear", line_num=line_num, clears=("note",))
    time_token, rest = (args[0], args[1:]) if len(args) == 2 else (None, args)
    note = Caption("note", _text(rest, line_num), line_num)
    if time_token:
        note.seconds = _seconds(time_token, line_num)
    return note


def _parse_clear(args: list[str], line_num: int) -> Caption:
    if args != ["all"]:
        raise ValueError(f"Line {line_num}: expected @clear all")
    return Caption("clear", line_num=line_num, clears=("title", "step", "note", "result"))


def _parse_result(args: list[str], line_num: int) -> Caption:
    if args == ["clear"]:
        return Caption("clear", line_num=line_num, clears=("result",))
    check_id = _text(args, line_num)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", check_id):
        raise ValueError(f"Line {line_num}: invalid result id {check_id!r}")
    return Caption("result", check_id, line_num)


CAPTION_DIRECTIVES = {
    "@result": _parse_result,
    "@title": _parse_title,
    "@step": _parse_step,
    "@caption": _parse_note,
    "@clear": _parse_clear,
}


def set_summary(settings: CaptionSettings, args: list[str], line_num: int) -> None:
    """Parse @summary [time], which adds an end card."""
    if settings.summary_seconds or len(args) > 1:
        raise ValueError(f"Line {line_num}: expected one @summary with an optional time")
    settings.summary_seconds = _seconds(args[0], line_num) if args else 5.0


def parse_caption(name: str, args: list[str], line_num: int) -> Caption:
    """Parse a caption directive from its raw tokens."""
    return CAPTION_DIRECTIVES[name](args, line_num)


def _steps_by_title(captions: list[Caption]) -> list[list[Caption]]:
    groups: list[list[Caption]] = [[]]
    for caption in captions:
        if caption.kind == "title":
            groups.append([])
        elif caption.kind == "step":
            groups[-1].append(caption)
    return groups


def check_result_ids(captions: list[Caption]) -> None:
    """Reject a second use of a result id, which names one file."""
    seen: set[str] = set()
    for caption in (c for c in captions if c.kind == "result"):
        if caption.text in seen:
            raise ValueError(f"Line {caption.line_num}: result id {caption.text!r} used twice")
        seen.add(caption.text)


def number_steps(captions: list[Caption]) -> None:
    """Give each step without n/total its position under the current title."""
    for steps in _steps_by_title(captions):
        for position, step in enumerate(steps, 1):
            if step.total is None:
                step.number, step.total = position, len(steps)
