"""Chromium text layout and FFmpeg composition of captions."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .audio import run_ffmpeg
from .caption_script import Caption
from .caption_timeline import CaptionTimeline, Span
from .check_results import Summary, widest_summary
from .parser import Plan
from .xterm import _load_js

RENDER_JS = _load_js("render_captions.js")

THEMES = {
    "dark": {"bg": "#24272b", "text": "#ffffff"},
    "light": {"bg": "#f6f8fa", "text": "#1f2328"},
}

STATUS_COLORS = {
    "PASS": "#2ea043",
    "FAIL": "#da3633",
    "BLOCKED": "#d29922",
    "UNVERIFIED": "#d29922",
    "SKIPPED": "#8b949e",
}


def _slot(span: Span) -> dict:
    check = asdict(span.check) if span.check else {}
    return {**asdict(span.caption), **check}


def _style(plan: Plan) -> dict:
    """Return the colors and type that the settings select."""
    settings = plan.captions
    return {
        "colors": {**THEMES[settings.theme], **STATUS_COLORS, "accent": settings.accent},
        "font": settings.font,
        "fontSize": settings.font_size or round(plan.height * 0.03),
    }


def _card(summary: Summary) -> dict:
    checks = [{"id": check.id, "status": check.status} for check in summary.checks]
    return {"outcome": summary.outcome, "tally": summary.tally(), "checks": checks}


def _visible_slots(timeline: CaptionTimeline, start: float, slots: dict[str, Span]) -> dict:
    if timeline.summary and start >= timeline.card_start:
        return {"card": _card(timeline.summary)}
    return {kind: _slot(span) for kind, span in slots.items()}


def _page_state(plan: Plan, slots: dict[str, dict]) -> dict:
    """Build the renderer input for one set of visible captions."""
    return {
        "width": plan.width,
        "height": plan.height,
        **_style(plan),
        "slots": slots,
    }


@dataclass
class Frame:
    """Where the capture sits on the output canvas."""

    canvas_height: int
    x: int
    y: int
    width: int
    height: int


def _even(value: float) -> int:
    return 2 * int(value / 2)


def _recorded_size(plan: Plan) -> Plan:
    """Return the plan at the video size. Playwright rounds odd video sizes down."""
    return replace(plan, width=_even(plan.width), height=_even(plan.height))


def frame_layout(plan: Plan, top: int, bottom: int) -> Frame:
    """Place the capture between the bars.

    `fit` scales it in proportion into the output size. `expand` grows the output.
    """
    if plan.captions.layout == "expand":
        return Frame(plan.height + top + bottom, 0, top, plan.width, plan.height)
    height = plan.height - top - bottom
    width = _even(plan.width * height / plan.height)
    return Frame(plan.height, _even((plan.width - width) / 2), top, width, height)


@asynccontextmanager
async def _caption_page(plan: Plan):
    """Open a Chromium page of the output size."""
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        yield await browser.new_page(viewport={"width": plan.width, "height": plan.height})
        await browser.close()


def _script_captions(plan: Plan) -> list[Caption]:
    """Return every caption of the script that draws something."""
    groups = [group for segment in plan.segments for group in segment.captions.values()]
    return [c for group in groups for c in group if c.kind != "clear"]


def _measured_slot(caption: Caption) -> dict:
    """Return what to measure. A result gets the widest status and three message lines."""
    if caption.kind == "result":
        return {"status": "UNVERIFIED", "id": caption.text, "message": "x\nx\nx"}
    return asdict(caption)


def _tallest(sizes: list[tuple[Caption, dict]], kind: str, edge: str) -> int:
    return max((size[edge] for caption, size in sizes if caption.kind == kind), default=0)


def _crowding_errors(plan: Plan, sizes: list[tuple[Caption, dict]]) -> list[str]:
    """In fit layout the capture must keep a third of the height."""
    bars = _tallest(sizes, "title", "top") + _tallest(sizes, "step", "top")
    bars += _tallest(sizes, "note", "bottom") + _tallest(sizes, "result", "bottom")
    if plan.captions.layout == "fit" and plan.height - bars < plan.height / 3:
        return ["Captions leave less than one third of the height for the capture"]
    return []


def result_ids(plan: Plan) -> list[str]:
    """Return the result ids of the script in order."""
    return [c.text for c in _script_captions(plan) if c.kind == "result"]


async def _card_errors(plan: Plan, page) -> list[str]:
    """Measure the end card with the script's ids and the widest outcome and tally."""
    if not plan.captions.summary_seconds:
        return []
    state = _page_state(plan, {"card": _card(widest_summary(result_ids(plan)))})
    overflow = (await page.evaluate(RENDER_JS, state))["overflow"]
    return ["The summary card does not fit in the video"] if overflow else []


def _overflow_errors(sizes: list[tuple[Caption, dict]]) -> list[str]:
    return [
        f"Line {c.line_num}: the {c.kind} does not fit in three lines"
        for c, size in sizes
        if size["overflow"]
    ]


async def _check_layout(plan: Plan) -> list[str]:
    async with _caption_page(plan) as page:
        sizes = []
        for caption in _script_captions(plan):
            state = _page_state(plan, {caption.kind: _measured_slot(caption)})
            sizes.append((caption, await page.evaluate(RENDER_JS, state)))
        errors = _overflow_errors(sizes) + await _card_errors(plan, page)
        return errors or _crowding_errors(plan, sizes)


def check_layout(plan: Plan) -> list[str]:
    """Return the reasons why the script's captions cannot be drawn."""
    return asyncio.run(_check_layout(_recorded_size(plan)))


async def _omit_long_messages(page, states: list[dict]) -> list[str]:
    """Leave a verifier message that does not fit out of the picture. Return the ids."""
    omitted = []
    for state in states:
        if "message" in (await page.evaluate(RENDER_JS, state))["overflow"]:
            result = state["slots"]["result"]
            omitted.append(result["id"])
            state["slots"]["result"] = {**result, "message": ""}
    return list(dict.fromkeys(omitted))


async def _bar_heights(page, states: list[dict]) -> dict[str, int]:
    """Return the even height of the tallest content of each bar."""
    sizes = [await page.evaluate(RENDER_JS, state) for state in states]
    return {edge: _even(max(size[edge] for size in sizes) + 1) for edge in ("top", "bottom")}


async def _render_states(
    states: list[dict], plan: Plan, folder: Path
) -> tuple[list[Path], Frame, list[str]]:
    """Render each page state to a PNG with fixed bar heights."""
    images = [folder / f"caption_{i:03d}.png" for i in range(len(states))]
    async with _caption_page(plan) as page:
        omitted = await _omit_long_messages(page, states)
        bars = await _bar_heights(page, states)
        place = frame_layout(plan, bars["top"], bars["bottom"])
        await page.set_viewport_size({"width": plan.width, "height": place.canvas_height})
        fixed = {"height": place.canvas_height, "bars": bars}
        for state, image in zip(states, images):
            await page.evaluate(RENDER_JS, {**state, **fixed})
            await page.screenshot(path=str(image))
    return images, place, omitted


def _image_chain(index: int, frames: int, rate: int) -> str:
    """Turn one PNG input into a stream of the given number of frames."""
    loop = f"loop=loop=-1:size=1:start=0,setpts=N/{rate}/TB"
    return f"[{index}:v]{loop},trim=end_frame={frames},setpts=PTS-STARTPTS[c{index}]"


def _video_chain(timeline: CaptionTimeline, rate: int, place: Frame) -> str:
    """Freeze the video at each hold, then place it on the canvas size."""
    filters = [f"fps={rate}"]
    if timeline.holds:
        shift = "+".join(f"gte(T,{at:.4f})*{length:.4f}" for at, length in timeline.holds)
        padding = sum(length for _, length in timeline.holds) + 1
        filters = [f"setpts='PTS+({shift})/TB'", f"fps={rate}"]
        filters.append(f"tpad=stop_mode=clone:stop_duration={padding:.4f}")
        filters.append(f"trim=duration={timeline.duration:.4f}")
    filters.append(f"scale={place.width}:{place.height}")
    return f"[0:v]{','.join(filters)}[video]"


def _overlay(timeline: CaptionTimeline, rate: int, place: Frame) -> str:
    """Draw the video over the captions until the end card starts."""
    overlay = f"overlay={place.x}:{place.y}:eof_action=repeat"
    if timeline.card_start is None:
        return overlay
    return f"{overlay}:enable='lt(n,{round(timeline.card_start * rate)})'"


def _filter_graph(frames: list[int], rate: int, video: str, overlay: str) -> str:
    """Join the caption pictures, draw the video on them and keep exactly the planned frames."""
    padded = [*frames[:-1], frames[-1] + 1]  # FFmpeg drops the last frame, so add a spare one
    chains = [_image_chain(i, n, rate) for i, n in enumerate(padded, 1)]
    labels = "".join(f"[c{i}]" for i in range(1, len(frames) + 1))
    # concat gives a picture of one frame no length, so number the frames again
    renumber = f"setpts=N/{rate}/TB"
    chains.append(f"{labels}concat=n={len(frames)}:v=1:a=0,{renumber}[captions]")
    chains.append(video)
    end = f"fps={rate},trim=end_frame={sum(frames)},format=yuv420p"
    chains.append(f"[captions][video]{overlay},{end}[out]")
    return ";".join(chains)


def _compose_cmd(  # length-ok: ffmpeg args
    video: Path, images: list[Path], graph: str, rate: int, output: Path
) -> list[str]:
    inputs = []
    for image in images:
        inputs += ["-f", "png_pipe", "-framerate", str(rate), "-i", str(image)]
    return [
        "ffmpeg",
        "-y",
        "-i",
        str(video),
        *inputs,
        "-filter_complex",
        graph,
        "-map",
        "[out]",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "18",
        str(output),
    ]


def _frame_states(timeline: CaptionTimeline, rate: int) -> list[tuple[int, dict]]:
    """Return (frame count, visible slots) for each state that lasts at least one frame."""
    states = [
        (round(b * rate) - round(a * rate), _visible_slots(timeline, a, slots))
        for a, b, slots in timeline.states()
    ]
    return [(frames, slots) for frames, slots in states if frames > 0]


def burn_in(video: Path, timeline: CaptionTimeline, plan: Plan, output: Path) -> list[str]:
    """Write a copy of the video with the captions drawn on it.

    Return the ids of the results whose message was too long to draw.
    """
    plan = _recorded_size(plan)
    rate = plan.framerate
    states = _frame_states(timeline, rate)
    pages = [_page_state(plan, slots) for _, slots in states]
    images, place, omitted = asyncio.run(_render_states(pages, plan, output.parent))
    chain = _video_chain(timeline, rate, place)
    overlay = _overlay(timeline, rate, place)
    graph = _filter_graph([frames for frames, _ in states], rate, chain, overlay)
    run_ffmpeg(_compose_cmd(video, images, graph, rate, output), "Caption overlay failed")
    return omitted
