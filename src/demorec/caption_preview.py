"""A preview run that also times the captions."""

import tempfile
from dataclasses import dataclass
from pathlib import Path

from .caption_render import check_layout, result_ids
from .caption_timeline import CaptionTimeline, CaptionTrack
from .check_results import CheckResult
from .parser import Plan, Segment
from .preview import PreviewResult, ScriptPreviewer, TerminalPreviewer
from .ttyd import make_clean_env


@dataclass
class PreviewOptions:
    """What the preview command was asked to do."""

    rows: int
    screenshots: str
    output_dir: Path | None
    capture_frames: bool

    @property
    def directory(self) -> Path:
        return self.output_dir or Path(".demorec_preview")


@dataclass
class CaptionPreview:
    """Checkpoint results, timed captions and the file they were exported to."""

    result: PreviewResult
    timeline: CaptionTimeline
    unverified: list[str]
    export: Path
    warnings: list[str]


def _results_env(plan: Plan, script: Path, directory: Path) -> tuple[Path | None, dict | None]:
    """Create the results directory and the shell environment that names it."""
    if not plan.uses_results:
        return None, None
    prefix = f"{script.stem}.results-"
    results_dir = Path(tempfile.mkdtemp(prefix=prefix, dir=directory)).absolute()
    return results_dir, {**make_clean_env(), "DEMOREC_RESULTS_DIR": str(results_dir)}


def _previewer(kind, options: PreviewOptions, track: CaptionTrack, env: dict | None):
    previewer = kind(
        rows=options.rows,
        screenshots=options.screenshots,
        capture_frames=options.capture_frames,
    )
    previewer.captions, previewer.ttyd_env = track, env
    return previewer


def _merge(results: list[PreviewResult], options: PreviewOptions) -> PreviewResult:
    """Add up the results of the terminal segments."""
    checks = [check for result in results for check in result.results]
    frames = sum(result.frame_count for result in results)
    return PreviewResult(
        total=len(checks),
        passed=sum(result.passed for result in results),
        failed=sum(result.failed for result in results),
        results=checks,
        screenshot_dir=next((r.screenshot_dir for r in results if r.screenshot_dir), None),
        frame_count=frames,
        frames_dir=options.output_dir if frames else None,
    )


def _preview_terminals(
    script: Path, segments: list[Segment], options: PreviewOptions, track, env
) -> PreviewResult:
    """Preview each terminal segment on its own, which keeps the checkpoint checks."""
    results = []
    for number, segment in enumerate(segments, 1):
        previewer = _previewer(TerminalPreviewer, options, track, env)
        later = options.directory / f"segment_{number:02d}"
        output_dir = options.output_dir if number == 1 else later
        results.append(previewer.preview(script, segment, output_dir))
    return _merge(results, options)


def _run_segments(plan: Plan, script: Path, options: PreviewOptions, track, env):
    segments = [s for s in plan.segments if s.commands or s.captions]
    if any(segment.mode == "browser" for segment in segments):
        previewer = _previewer(ScriptPreviewer, options, track, env)
        return previewer.preview(script, segments, options.output_dir)
    terminals = [s for s in segments if s.mode == "terminal"]
    return _preview_terminals(script, terminals, options, track, env)


def _warnings(plan: Plan) -> list[str]:
    skipped = any(s.mode == "presentation" and s.captions for s in plan.segments)
    return ["Captions in presentation segments are not previewed"] if skipped else []


def _unread_results(plan: Plan, timeline: CaptionTimeline) -> list[CheckResult]:
    """Return an unverified check for each result that the preview did not reach."""
    read = {span.check.id for span in timeline.spans if span.check}
    missing = [check_id for check_id in result_ids(plan) if check_id not in read]
    return [CheckResult(i, "UNVERIFIED", "Preview did not reach this result") for i in missing]


def _finish(plan: Plan, track: CaptionTrack) -> tuple[CaptionTimeline, list[str]]:
    """Return the timeline and the ids of all unverified results."""
    timeline = track.finish(track.elapsed(), plan.captions.min_duration)
    unread = _unread_results(plan, timeline)
    if plan.captions.summary_seconds:
        timeline.add_card(plan.captions.summary_seconds, unread)
    return timeline, [*track.unverified, *(check.id for check in unread)]


def _require_layout(plan: Plan) -> None:
    errors = check_layout(plan)
    if errors:
        raise ValueError("; ".join(errors))


def preview_captions(plan: Plan, script: Path, options: PreviewOptions) -> CaptionPreview:
    """Preview the script and export its timed captions."""
    _require_layout(plan)
    options.directory.mkdir(parents=True, exist_ok=True)
    results_dir, env = _results_env(plan, script, options.directory)
    track = CaptionTrack(results_dir, plan.captions.result_timeout)
    track.start_clock()
    result = _run_segments(plan, script, options, track, env)
    timeline, unverified = _finish(plan, track)
    export = options.directory / f"{script.stem}.captions.json"
    timeline.write_json(export)
    return CaptionPreview(result, timeline, unverified, export, _warnings(plan))
