"""Tokens, strings and times of the .demorec script language."""


def parse_time(s: str) -> float:
    """Parse a time string like '2s' or '500ms' to seconds."""
    s = s.strip().lower()
    if s.endswith("ms"):
        return float(s[:-2]) / 1000
    elif s.endswith("s"):
        return float(s[:-1])
    elif s.endswith("m"):
        return float(s[:-1]) * 60
    else:
        return float(s)


def parse_string(s: str) -> str:
    """Parse a quoted string, handling escapes."""
    if not s:
        return s
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        s = s[1:-1]
    # Handle escape sequences
    s = s.replace("\\n", "\n")
    s = s.replace("\\t", "\t")
    s = s.replace('\\"', '"')
    s = s.replace("\\'", "'")
    s = s.replace("\\\\", "\\")
    return s


class _Tokenizer:
    """Stateful tokenizer for parsing lines with quoted strings."""

    def __init__(self, line: str):
        self.line = line
        self.tokens: list[str] = []
        self.current = ""
        self.in_quotes = False
        self.quote_char: str | None = None
        self.i = 0

    def _handle_escape(self) -> bool:
        """Handle escape sequence. Returns True if processed."""
        if self.line[self.i] == "\\" and self.i + 1 < len(self.line):
            self.current += self.line[self.i : self.i + 2]
            self.i += 2
            return True
        return False

    def _close_quote(self):
        """Close current quoted string."""
        self.current += self.line[self.i]
        self.tokens.append(self.current)
        self.current = ""
        self.in_quotes = False

    def _open_quote(self, char: str):
        """Start a new quoted string."""
        if self.current:
            self.tokens.append(self.current)
        self.current = char
        self.in_quotes = True
        self.quote_char = char

    def _flush_token(self):
        """Flush current token if non-empty."""
        if self.current:
            self.tokens.append(self.current)
            self.current = ""

    def tokenize(self) -> list[str]:
        """Tokenize the line and return list of tokens."""
        while self.i < len(self.line):
            self._process_char(self.line[self.i])
            self.i += 1
        self._flush_token()
        return self.tokens

    def _process_char(self, c: str):
        """Process a single character."""
        if self.in_quotes:
            self._process_quoted_char(c)
        elif c in ('"', "'"):
            self._open_quote(c)
        elif c.isspace():
            self._flush_token()
        else:
            self.current += c

    def _process_quoted_char(self, c: str):
        """Process a character inside quotes."""
        if self._handle_escape():
            self.i -= 1  # Will be incremented by caller
        elif c == self.quote_char:
            self._close_quote()
        else:
            self.current += c


def tokenize_line(line: str) -> list[str]:
    """Split a line into tokens, respecting quoted strings."""
    return _Tokenizer(line).tokenize()


def strip_comment(tokens: list[str]) -> list[str]:
    """Return the raw tokens before a `#` that stands alone."""
    return tokens[: tokens.index("#")] if "#" in tokens else tokens
