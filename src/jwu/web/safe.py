"""Only explicitly projected fields belong in the browser."""
import re
from urllib.parse import urlsplit

from ..core.job_summary import safe_text


_HIDDEN = "[скрыты чувствительные данные]"
_PRIVATE_KEY = re.compile(
    r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----.*?(?:-----END \1-----|\Z)", re.I | re.S
)
_FIELD = re.compile(
    r"""(?:(?:authorization|cookie|password|passwd|(?:client[_-]?)?secret|"""
    r"""(?:access[_-]?|refresh[_-]?)?token|api[_-]?key|пароль)"""
    r"""\s*["']?\s*[:=]\s*(?:(?:bearer|basic)\s+)?|\bbearer\s+)""",
    re.I,
)
_CONTINUATION = re.compile(r"(?:(?:(?<=\\)\n|\n[ \t]+)[^\n]*)*")
_INLINE = re.compile(
    r"\b(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-)[\w.-]+(?:\\(?=\n))?"
    + _CONTINUATION.pattern, re.I,
)
_VALUE = re.compile(
    r'''"(?:\\.|[^"\\])*(?:"|\Z)|'(?:\\.|[^'\\])*(?:'|\Z)|[^\n]*''',
    re.S,
)


def comment(value, limit=3000):
    """Redact before clipping so a preview cannot expose a partial credential."""
    raw = "" if value is None else str(value)
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    raw = re.sub(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", raw)
    raw = _PRIVATE_KEY.sub(_HIDDEN, raw)
    raw = re.sub(r"(?i)https?://[^\s/]+@", _HIDDEN, raw)
    parts = []
    pos = 0
    while match := _FIELD.search(raw, pos):
        parts.append(raw[pos:match.start()])
        parts.append(_HIDDEN)
        end = _VALUE.match(raw, match.end()).end()
        # A folded header or YAML block may continue on indented lines.
        pos = _CONTINUATION.match(raw, end).end()
    parts.append(raw[pos:])
    redacted = _INLINE.sub(_HIDDEN, "".join(parts))
    return text(redacted, limit)


def text(value, limit=500):
    raw = safe_text("" if value is None else str(value))
    if re.search(r"(?i)(?:authorization|cookie|password|passwd|secret|token|api[_-]?key|пароль)[\"']?\s*[:=]"
                 r"|\b(?:gh[pousr]_\w+|github_pat_\w+|sk-[\w-]+|https?://[^\s/]+@)", raw):
        return _HIDDEN
    raw = re.sub(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", raw)
    return raw if len(raw) <= limit else raw[:limit] + "…"


def url(value):
    if not isinstance(value, str) or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return ""
    try:
        parts = urlsplit(value)
        if (parts.scheme == "https" and parts.hostname and parts.username is None
                and not parts.query and not parts.fragment and parts.port != 0 and text(value, 2048) == value):
            return value
    except ValueError:
        pass
    return ""
