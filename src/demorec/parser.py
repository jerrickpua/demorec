"""Parser for .demorec script files."""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .caption_script import (
    CAPTION_DIRECTIVES,
    Caption,
    CaptionSettings,
    check_result_ids,
    number_steps,
    parse_caption,
    set_caption_setting,
    set_summary,
)
from .tokens import _Tokenizer as _Tokenizer
from .tokens import parse_string as parse_string
from .tokens import parse_time as parse_time
from .tokens import strip_comment
from .tokens import tokenize_line as tokenize_line

logger = logging.getLogger(__name__)


@dataclass
class Command:
    """A single command in the script."""

    name: str
    args: list[str] = field(default_factory=list)
    line_num: int = 0

    def __repr__(self):
        if self.args:
            return f"{self.name} {' '.join(repr(a) for a in self.args)}"
        return self.name


@dataclass
class Narration:
    """A narration directive."""

    mode: Literal["before", "during", "after"]
    text: str
    line_num: int = 0


@dataclass
class Segment:
    """A segment of commands in a single mode."""

    mode: Literal["terminal", "browser", "presentation"]
    session_name: str = "default"  # For terminal sessions (e.g., terminal:server)
    submode: str | None = None  # Tool-specific submode (e.g., "vim", "openhands")
    commands: list[Command] = field(default_factory=list)
    narrations: dict[int, Narration] = field(default_factory=dict)  # command_index -> narration
    # Command index before which the captions apply; len(commands) means after the last
    captions: dict[int, list[Caption]] = field(default_factory=dict)
    # Terminal-specific settings
    size: Literal["large", "medium", "small", "tiny"] | None = None  # Display size preset
    rows: int | None = None  # Explicit row count (overrides size preset)
    # Presentation-specific settings
    presentation_file: str | None = None  # Path or URL to .md file
    presentation_theme: str | None = None  # Path, URL, or alias to CSS theme
    # Runtime field: populated by Runner with TimedNarration objects
    # Type is dict[int, "TimedNarration"] but avoiding import to prevent circular deps
    timed_narrations: dict = field(default_factory=dict)


@dataclass
class Plan:
    """The complete execution plan for a script."""

    output: Path = field(default_factory=lambda: Path("output.mp4"))
    width: int = 1280
    height: int = 720
    framerate: int = 30
    voice: str | None = None
    segments: list[Segment] = field(default_factory=list)
    captions: CaptionSettings = field(default_factory=CaptionSettings)

    @property
    def has_captions(self) -> bool:
        summary = self.captions.summary_seconds
        return bool(summary) or any(segment.captions for segment in self.segments)

    @property
    def uses_results(self) -> bool:
        groups = [group for segment in self.segments for group in segment.captions.values()]
        return any(caption.kind == "result" for group in groups for caption in group)


@dataclass
class _ParseContext:
    """Mutable parsing state."""

    plan: Plan
    current_segment: Segment | None = None
    pending_narration: Narration | None = None
    in_settings_mode: bool = False  # True after @mode until blank line or ---
    lead_captions: list[Caption] = field(default_factory=list)  # seen before any segment


def _parse_comment(line: str, line_num: int, ctx: _ParseContext) -> bool:
    """Parse a comment line for directives. Returns True if line was handled."""
    narrate_match = re.match(r"#\s*@narrate:(before|during|after)\s+(.+)", line)
    if narrate_match:
        mode = narrate_match.group(1)
        text = parse_string(narrate_match.group(2).strip())
        ctx.pending_narration = Narration(mode=mode, text=text, line_num=line_num)
        return True

    voice_match = re.match(r"#\s*@voice\s+(\S+)", line)
    if voice_match:
        ctx.plan.voice = voice_match.group(1)
        return True

    return True  # Regular comment - skip


def _handle_set_directive(args: list[str], line_num: int, ctx: _ParseContext):
    """Handle the Set directive for plan settings."""
    if len(args) < 2:
        return
    key, val = args[0].lower(), args[1]
    if not _try_set_plan_attr(key, val, ctx.plan):
        _handle_set_theme(val, line_num, ctx)


def _try_set_plan_attr(key: str, val: str, plan: Plan) -> bool:
    """Try to set a plan attribute. Returns True if handled."""
    setters = {"width": int, "height": int, "framerate": int}
    if key in setters:
        setattr(plan, key, setters[key](val))
        return True
    return False


def _handle_set_theme(val: str, line_num: int, ctx: _ParseContext):
    """Handle Set Theme for current segment."""
    if not ctx.current_segment:
        return
    if ctx.current_segment.mode == "presentation":
        ctx.current_segment.presentation_theme = val
    else:
        ctx.current_segment.commands.append(Command("SetTheme", [val], line_num))


def _handle_mode_switch(args: list[str], ctx: _ParseContext):
    """Handle @mode directive to switch recording modes."""
    if not args:
        return
    mode, session_name, submode = _parse_mode_spec(args[0].lower())
    segment = _create_mode_segment(mode, session_name, submode, args)
    if segment:
        ctx.current_segment = segment
        ctx.plan.segments.append(segment)
        ctx.in_settings_mode = True  # Enter settings mode after @mode


# Known segment settings (parsed after @mode, before commands)
SEGMENT_SETTINGS = {"rows", "size", "theme", "name"}


def _parse_mode_spec(mode_spec: str) -> tuple[str, str, str | None]:
    """Parse mode spec into (mode, session_name, submode).

    The colon after mode now always indicates a submode:
    - 'terminal' -> ('terminal', 'default', None)
    - 'terminal:vim' -> ('terminal', 'default', 'vim')
    - 'terminal:openhands' -> ('terminal', 'default', 'openhands')

    Session names are now specified via the 'name' setting after @mode.
    """
    if ":" not in mode_spec:
        return mode_spec, "default", None

    mode, submode = mode_spec.split(":", 1)
    return mode, "default", submode


VALID_MODES = {"terminal", "browser", "presentation"}


def _create_mode_segment(
    mode: str, session_name: str, submode: str | None, args: list[str]
) -> Segment | None:
    """Create a segment for the given mode."""
    if mode in ("terminal", "browser"):
        return Segment(mode=mode, session_name=session_name, submode=submode)
    if mode == "presentation":
        file_path = parse_string(args[1]) if len(args) > 1 else None
        return Segment(mode="presentation", presentation_file=file_path)
    if mode not in VALID_MODES:
        valid = ", ".join(sorted(VALID_MODES))
        logger.warning("Unknown mode '%s' - ignoring. Valid modes: %s", mode, valid)
    return None


def _validate_session_name(name: str) -> None:
    """Validate session name is a valid identifier."""
    if not name:
        raise ValueError("Session name cannot be empty")
    if not name.replace("_", "").replace("-", "").isalnum():
        raise ValueError(f"Invalid session name: {name!r} (use alphanumeric, dash, underscore)")


def _handle_terminal_directive(directive: str, args: list[str], ctx: _ParseContext) -> bool:
    """Handle @terminal:size and @terminal:rows directives."""
    if directive == "size" and args:
        return _handle_size_directive(args[0].lower(), ctx)
    if directive == "rows" and args:
        return _handle_rows_directive(args[0], ctx)
    return False


def _handle_size_directive(size: str, ctx: _ParseContext) -> bool:
    """Handle @terminal:size preset directive."""
    if size not in ("large", "medium", "small", "tiny"):
        return True
    _set_terminal_attr(ctx, "size", size)
    return True


def _handle_rows_directive(rows_str: str, ctx: _ParseContext) -> bool:
    """Handle @terminal:rows directive."""
    try:
        rows = int(rows_str)
        if 10 <= rows <= 100:
            _set_terminal_attr(ctx, "rows", rows)
    except ValueError:
        pass
    return True


def _set_terminal_attr(ctx: _ParseContext, attr: str, value):
    """Set attribute on current terminal segment, creating one if needed."""
    if ctx.current_segment and ctx.current_segment.mode == "terminal":
        setattr(ctx.current_segment, attr, value)
    elif ctx.current_segment is None:
        ctx.current_segment = Segment(mode="terminal", **{attr: value})
        ctx.plan.segments.append(ctx.current_segment)


def _ensure_segment(ctx: _ParseContext):
    """Ensure there's an active segment, defaulting to terminal."""
    if ctx.current_segment is None:
        ctx.current_segment = Segment(mode="terminal")
        ctx.plan.segments.append(ctx.current_segment)


def _add_command(name: str, args: list[str], line_num: int, ctx: _ParseContext):
    """Add a command to the current segment."""
    _ensure_segment(ctx)
    cmd = Command(name=name, args=args, line_num=line_num)
    cmd_index = len(ctx.current_segment.commands)
    ctx.current_segment.commands.append(cmd)

    if ctx.pending_narration:
        ctx.current_segment.narrations[cmd_index] = ctx.pending_narration
        ctx.pending_narration = None


def parse_script(path: Path) -> Plan:
    """Parse a .demorec script file into an execution plan."""
    ctx = _ParseContext(plan=Plan())

    with open(path) as f:
        for line_num, line in enumerate(f, 1):
            _parse_line(line.strip(), line_num, ctx)

    _place_lead_captions(ctx)
    captions = _ordered_captions(ctx.plan)
    number_steps(captions)
    check_result_ids(captions)
    return ctx.plan


def _ordered_captions(plan: Plan) -> list[Caption]:
    """Return all captions in the order the recording reaches them."""
    return [
        c for seg in plan.segments for index in sorted(seg.captions) for c in seg.captions[index]
    ]


def _add_caption(caption: Caption, ctx: _ParseContext):
    """Attach a caption before the next command of the current segment."""
    segment = ctx.current_segment
    if segment is None:
        ctx.lead_captions.append(caption)
        return
    segment.captions.setdefault(len(segment.commands), []).append(caption)


def _place_lead_captions(ctx: _ParseContext):
    """Put captions written before the first segment at its start."""
    if not ctx.lead_captions:
        return
    if not ctx.plan.segments:
        raise ValueError("Captions need at least one segment")
    captions = ctx.plan.segments[0].captions
    captions[0] = ctx.lead_captions + captions.get(0, [])


def _parse_line(line: str, line_num: int, ctx: _ParseContext):  # length-ok
    """Parse a single line from the script."""
    # Handle blank lines and --- delimiter
    if not line:
        if ctx.in_settings_mode:
            ctx.in_settings_mode = False
        return
    if line == "---":
        ctx.in_settings_mode = False
        return
    if line.startswith("#"):
        _parse_comment(line, line_num, ctx)
        return
    tokens = tokenize_line(line)
    if tokens:
        _dispatch_command(tokens, line_num, ctx)


def _dispatch_caption(tokens: list[str], line_num: int, ctx: _ParseContext) -> bool:
    """Handle a caption directive or setting. Return whether the line was one."""
    name, *args = strip_comment(tokens)
    if name == "@summary":
        set_summary(ctx.plan.captions, args, line_num)
    elif name in CAPTION_DIRECTIVES:
        _add_caption(parse_caption(name, args, line_num), ctx)
    elif name == "Set" and args and args[0].lower().startswith("caption"):
        setting, *values = [parse_string(arg) for arg in args]
        set_caption_setting(ctx.plan.captions, setting, values, line_num)
    else:
        return False
    return True


def _dispatch_command(tokens: list[str], line_num: int, ctx: _ParseContext):  # length-ok
    """Dispatch a parsed command to the appropriate handler."""
    if _dispatch_caption(tokens, line_num, ctx):
        return
    cmd_name, cmd_args = tokens[0], [parse_string(t) for t in tokens[1:]]

    # Global directives
    if cmd_name == "Output" and cmd_args:
        ctx.plan.output = Path(cmd_args[0])
        return
    if cmd_name == "Set":
        _handle_set_directive(cmd_args, line_num, ctx)
        return
    if cmd_name == "@mode":
        _handle_mode_switch(cmd_args, ctx)
        return
    # Settings mode: handle segment settings after @mode
    if ctx.in_settings_mode:
        name_lower = cmd_name.lower()
        if name_lower in SEGMENT_SETTINGS and ctx.current_segment:
            _apply_segment_setting(name_lower, cmd_args, line_num, ctx)
            return
        ctx.in_settings_mode = False  # Not a setting - exit settings mode

    # Warn about misplaced settings
    _warn_if_misplaced_setting(cmd_name, line_num, ctx)

    # Legacy @terminal: directives
    if cmd_name.startswith("@terminal:"):
        directive = cmd_name.split(":", 1)[1].lower()
        _handle_terminal_directive(directive, cmd_args, ctx)
        return

    _add_command(cmd_name, cmd_args, line_num, ctx)


def _apply_segment_setting(  # length-ok
    name: str, args: list[str], line_num: int, ctx: _ParseContext
):
    """Apply a segment setting to the current segment."""
    if not args or not ctx.current_segment:
        return
    seg = ctx.current_segment
    if name == "rows":
        try:
            rows = int(args[0])
            if 10 <= rows <= 100:
                seg.rows = rows
        except ValueError:
            pass
    elif name == "size":
        size = args[0].lower()
        if size in ("large", "medium", "small", "tiny"):
            seg.size = size
    elif name == "theme":
        seg.commands.append(Command("SetTheme", args, line_num))
    elif name == "name":
        seg.session_name = args[0]


def _warn_if_misplaced_setting(cmd_name: str, line_num: int, ctx: _ParseContext):
    """Warn if a setting name appears after commands have started."""
    if cmd_name.lower() not in SEGMENT_SETTINGS:
        return
    if not ctx.current_segment:
        return
    if not ctx.current_segment.commands:
        return  # No commands yet, might still be valid

    logger.warning(
        "Line %d: '%s' looks like a setting but appears after commands. "
        "Settings must come immediately after @mode, before the first blank line or ---.",
        line_num,
        cmd_name,
    )
