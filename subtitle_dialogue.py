"""Clean one subtitle text line for dialogue counts, source quotes and model context."""

import re
from html import unescape


_MARKUP = re.compile(r"<[^>]+>|\{\\[^{}]*\}")
_BRACKETED_CUE = re.compile(r"\[[^\]]*\]")
# Subtitlers put sound and speaker directions before speech in either case,
# and sometimes insert uppercase directions after the spoken words.
_LEADING_DIRECTION = re.compile(r"^(?:\s*[-–—]?\s*\([^()]*\)\s*)+")
_UPPERCASE_DIRECTION = re.compile(r"\([^a-z()]*[A-Z][^a-z()]*\)")
_SPEAKER_LABEL = re.compile(r"^\s*[-–—]?\s*[A-Z][A-Z0-9.'’\-]*(?: +[A-Z0-9][A-Z0-9.'’\-]*){0,3}:\s*")
_WRAPPED_DIRECTION = re.compile(r"\([^()\n]*\n[^()]*\)|\[[^\[\]\n]*\n[^\[\]]*\]")
_CREDIT = re.compile(
    r"^[\s\-–—]*(?:(?:original\s+)?subtitles?\s+(?:by|from)\b|"
    r"sync(?:ed)?(?:\s+(?:and|&)\s+correct(?:ions|ed))?\s+by\b|"
    r"(?:downloaded\s+from|shared\s+by)\s+\S*(?:www\.|https?://|\.com\b|\.org\b)|"
    r"(?:https?://|www\.))",
    re.IGNORECASE,
)


def clean_dialogue_line(text: str) -> str:
    """Remove caption markup, credits and speaker directions, preserving the utterance."""
    line = _MARKUP.sub("", unescape(text)).strip()
    if _CREDIT.match(line):
        return ""
    line = _BRACKETED_CUE.sub(" ", line)
    line = _SPEAKER_LABEL.sub("", line)
    line = _LEADING_DIRECTION.sub("", line)
    line = _UPPERCASE_DIRECTION.sub(" ", line)
    line = " ".join(line.split())
    return "" if line in {"-", "–", "—"} else line


def clean_dialogue_cue(text: str) -> str:
    """Clean the text lines of one cue, including wrapped sound directions."""
    text = _WRAPPED_DIRECTION.sub(lambda match: match.group().replace("\n", " "), text)
    return " ".join(filter(None, (clean_dialogue_line(line) for line in text.splitlines())))
