# Modified 2026-12-10 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Added C-level UTF-16 scanning fast paths and delayed cursor compaction to
# StreamingFrameParser while preserving exact UTF-16 code unit frame boundaries.
import contextlib
import difflib
import re
import reprlib
import sys
from typing import Any

import orjson as json

from .logger import logger

_LENGTH_MARKER_PATTERN = re.compile(r"(\d+)\n")
_FLICKER_ESC_RE = re.compile(r"\\+[`*_~].*$")
_NON_BMP_RE = re.compile(r"[\U00010000-\U0010FFFF]")
_COMPACT_THRESHOLD = 65536
# Detect CPython PEP 393 compact Unicode representation for O(1) zero-allocation BMP check.
_PEP393_BMP_CHECK = (
    sys.getsizeof("中" * 64) < 76 + 3 * 64
    and sys.getsizeof("🚀" + "a" * 63) >= 76 + 4 * 64
)


def get_clean_text(s: str) -> str:
    """Clean Gemini text by removing trailing code block artifacts and temporary escapes of Markdown markers."""
    if not s:
        return ""

    s = s.removesuffix("\n```")

    return _FLICKER_ESC_RE.sub("", s)


def get_delta_by_fp_len(new_raw: str, last_sent_clean: str, is_final: bool) -> tuple[str, str]:
    """Calculate text delta by aligning stable content and matching volatile symbols.
    Handles temporary flicker at ends and permanent escaping drift during code block transitions.
    Uses SequenceMatcher to robustly handle middle-string modifications.
    """
    new_c = new_raw if is_final else get_clean_text(new_raw)

    if new_c.startswith(last_sent_clean):
        return new_c[len(last_sent_clean) :], new_c

    # Find the matching suffix to handle differences gracefully
    search_len = min(3000, max(1000, len(last_sent_clean)))
    search_len = min(search_len, len(last_sent_clean), len(new_c))

    if search_len == 0:
        return new_c, new_c

    tail_last = last_sent_clean[-search_len:]
    tail_new = new_c[-search_len:]

    sm = difflib.SequenceMatcher(None, tail_last, tail_new)
    if blocks := [b for b in sm.get_matching_blocks() if b.size > 0]:
        last_match = blocks[-1]
        match_end = last_match.b + last_match.size
        return tail_new[match_end:], new_c

    # Fallback to full string if tail didn't match at all
    sm = difflib.SequenceMatcher(None, last_sent_clean, new_c)
    if blocks := [b for b in sm.get_matching_blocks() if b.size > 0]:
        last_match = blocks[-1]
        match_end = last_match.b + last_match.size
        return new_c[match_end:], new_c

    return new_c, new_c


def get_nested_value(
    data: Any, path: list[int | str], default: Any = None, verbose: bool = False
) -> Any:
    """Safely navigate through a nested structure (list or dict) using a sequence of keys/indices.

    Parameters
    ----------
    data: `Any`
        The nested structure to traverse.
    path: `list[int | str]`
        A list of indices or keys representing the path.
    default: `Any`
        Value to return if the path is invalid.
    verbose: `bool`
        If True, log debug information when the path cannot be fully traversed.

    """
    current = data

    for i, key in enumerate(path):
        match current, key:
            case list(), int() if -len(current) <= key < len(current):
                current = current[key]
            case dict(), str() if key in current:
                current = current[key]
            case _:
                if verbose:
                    logger.debug(
                        f"Safe navigation: path {path} ended at index {i} (key '{key}'), "
                        f"returning default. Context: {reprlib.repr(current)}"
                    )
                return default

    return current if current is not None else default


def get_sparse_bundle(container: Any) -> dict | None:
    """The dict of sparse fields a JSPB array carries in its final slot.

    Low field numbers occupy their positional index, while sparse high-numbered fields are
    collected into a dict keyed by the 1-based field number, so positional 86 appears as
    key "87". That dict is always the array's last element, so its index moves with the
    array's length - index 0 of a one-element block on a music turn, index 8 of a
    nine-element block on a finished research turn - and cannot be anchored to.
    """
    if isinstance(container, list) and container and isinstance(container[-1], dict):
        return container[-1]
    return None


def get_field(container: Any, index: int, default: Any = None) -> Any:
    """Read field `index` of a JSPB array from whichever form carries it.

    Checks the positional slot first, then the sparse bundle described in
    :func:`get_sparse_bundle`. Only one of the two ever holds a given field.
    """
    if not isinstance(container, list) or not container:
        return default

    value = container[index] if 0 <= index < len(container) else None
    # A dict in that slot is the sparse bundle itself, not the field's value
    if value in (None, [], {}) or isinstance(value, dict):
        bundle = get_sparse_bundle(container)
        value = bundle.get(str(index + 1)) if bundle else None

    return default if value in (None, [], {}) else value


def get_rich_content_field(candidate_data: Any, index: int, default: Any = None) -> Any:
    """Read field `index` of a candidate's `[12]` rich content block."""
    return get_field(get_nested_value(candidate_data, [12]), index, default)


class StreamingFrameParser:
    """Incrementally parse Google's length-prefixed streaming frames without
    rescanning unfinished frame payloads after every network chunk.

    The parser keeps the incomplete frame state internally. Complete frames are
    decoded and returned from :meth:`feed`, while partial frames remain buffered
    until enough text arrives. The length marker is interpreted as UTF-16 code
    units to match JavaScript string length semantics used by Google.
    """

    def __init__(self) -> None:
        """Initialize an empty streaming parser state."""
        self._buf = ""
        self._pos = 0
        self.expected_units: int | None = None
        self.payload_start = 0
        self.scanned_chars = 0
        self.scanned_units = 0
        self.prefix_checked = False
        self._ready_chunk: str | None = None

    @property
    def buffer(self) -> str:
        """Return unconsumed buffered text (backward-compatible view)."""
        return self._buf[self._pos :] if self._pos else self._buf

    @buffer.setter
    def buffer(self, value: str) -> None:
        self._buf = value
        self._pos = 0

    def peek_remaining(self, max_chars: int = 512) -> str:
        """Return up to `max_chars` of unconsumed text without copying the entire buffer."""
        if self._pos >= len(self._buf):
            return ""
        return self._buf[self._pos : self._pos + max_chars]

    def reset(self) -> None:
        """Clear buffered text and any in-progress frame state."""
        self._buf = ""
        self._pos = 0
        self._reset_frame_state()
        self.prefix_checked = False

    def _maybe_compact(self) -> None:
        """Drop consumed prefix lazily to keep feed/slice amortized O(L)."""
        n = len(self._buf)
        if self._pos >= n:
            if n:
                self._buf = ""
            self._pos = 0
        elif (
            self.expected_units is None
            and self._pos >= _COMPACT_THRESHOLD
            and self._pos * 2 >= n
        ):
            self._buf = self._buf[self._pos :]
            self._pos = 0

    def feed(self, content: str) -> list[Any]:
        """Add decoded stream text and return all complete JSON frames.

        Parameters
        ----------
        content: `str`
            Newly decoded stream text from the HTTP response.

        Returns
        -------
        `list[Any]`
            Parsed JSON envelopes completed by this feed call.

        """
        if not isinstance(content, str):
            raise TypeError(
                f"Input content is expected to be a string, got {type(content).__name__} instead."
            )

        if content:
            if self._pos >= len(self._buf):
                self._buf = content
                self._pos = 0
            else:
                self._maybe_compact()
                self._buf += content

        self._strip_prefix_once()

        parsed_frames = []
        while (
            self.expected_units is not None or self._read_length_marker()
        ) and self.expected_units is not None:
            self._scan_available_payload()
            if self.scanned_units < self.expected_units:
                break

            end_pos = self.payload_start + self.scanned_chars
            if self._ready_chunk is not None:
                chunk = self._ready_chunk
            else:
                chunk = self._buf[self.payload_start : end_pos]
            self._pos = end_pos
            self._reset_frame_state()
            self._maybe_compact()

            if not chunk or chunk.isspace():
                continue

            try:
                parsed = json.loads(chunk)
            except json.JSONDecodeError:
                logger.debug(
                    f"Failed to parse streaming frame with length {len(chunk)}. "
                    f"Frame content: {reprlib.repr(chunk)}"
                )
                continue

            if isinstance(parsed, list):
                parsed_frames.extend(parsed)
            else:
                parsed_frames.append(parsed)

        return parsed_frames

    def flush(self) -> list[Any]:
        """Parse any complete frame left after the decoder has emitted final text."""
        return self.feed("")

    def _reset_frame_state(self) -> None:
        """Clear only the currently tracked frame metadata."""
        self.expected_units = None
        self.payload_start = 0
        self.scanned_chars = 0
        self.scanned_units = 0
        self._ready_chunk = None

    def _skip_whitespace(self) -> None:
        buf = self._buf
        pos = self._pos
        total = len(buf)
        while pos < total and buf[pos].isspace():
            pos += 1
        self._pos = pos

    def _strip_prefix_once(self) -> None:
        """Remove Google's anti-XSSI prefix once enough leading text is available."""
        if self.prefix_checked:
            return

        prefix = ")]}'"
        avail = len(self._buf) - self._pos
        if avail < len(prefix) and prefix.startswith(self._buf[self._pos :]):
            return

        if self._buf.startswith(prefix, self._pos):
            self._pos += len(prefix)
            self._skip_whitespace()
            self._maybe_compact()

        self.prefix_checked = True

    def _read_length_marker(self) -> bool:
        """Read the next frame length marker when the marker is fully buffered."""
        self._skip_whitespace()
        if self._pos >= len(self._buf):
            self._buf = ""
            self._pos = 0
            return False

        match = _LENGTH_MARKER_PATTERN.match(self._buf, self._pos)
        if not match:
            return False
        length_val = match.group(1)
        self.expected_units = int(length_val)
        self.payload_start = match.end(1)
        self.scanned_chars = 0
        self.scanned_units = 0
        return True

    def _scan_available_payload(self) -> None:
        """Advance UTF-16 unit accounting over only the newly buffered payload text."""
        if self.expected_units is None:
            return

        remaining = self.expected_units - self.scanned_units
        if remaining <= 0:
            return

        idx = self.payload_start + self.scanned_chars
        limit = len(self._buf)
        if idx >= limit:
            return

        take = min(remaining, limit - idx)
        whole_frame = self.scanned_chars == 0

        # Fast path 0: entire buffer is pure ASCII or compact BMP (O(1), zero copy/scan).
        buf = self._buf
        if buf.isascii() or (
            _PEP393_BMP_CHECK and limit >= 64 and sys.getsizeof(buf) < 76 + 3 * limit
        ):
            self.scanned_chars += take
            self.scanned_units += take
            return

        seg = buf[idx : idx + take]

        # Fast path 1: slice is pure ASCII or compact BMP -> every char is 1 UTF-16 code unit.
        if seg.isascii() or (
            _PEP393_BMP_CHECK and take >= 64 and sys.getsizeof(seg) < 76 + 3 * take
        ):
            self.scanned_chars += take
            self.scanned_units += take
            if whole_frame and self.scanned_units == self.expected_units:
                self._ready_chunk = seg
            return

        # Fast path 2: fallback BMP check for small slices (<64 chars) or non-PEP393 runtimes.
        if len(seg.encode("utf-16-le", "surrogatepass")) == take * 2:
            self.scanned_chars += take
            self.scanned_units += take
            if whole_frame and self.scanned_units == self.expected_units:
                self._ready_chunk = seg
            return

        # Fast path 3: contains non-BMP code points (e.g. 4-byte emoji = 2 UTF-16 code units).
        # Scan only non-BMP positions in C via regex instead of Python-level ord() over every char.
        units = 0
        prev = 0
        for m in _NON_BMP_RE.finditer(seg):
            pos = m.start()
            bmp_len = pos - prev
            if units + bmp_len >= remaining:
                advance = remaining - units
                self.scanned_chars += prev + advance
                self.scanned_units += remaining
                return
            units += bmp_len
            if units + 2 > remaining:
                # Only 1 UTF-16 unit remains; a 2-unit supplementary char cannot fit.
                self.scanned_chars += pos
                self.scanned_units += units
                return
            units += 2
            prev = pos + 1
            if units == remaining:
                self.scanned_chars += prev
                self.scanned_units += remaining
                return

        tail_len = take - prev
        advance = min(tail_len, remaining - units)
        self.scanned_chars += prev + advance
        self.scanned_units += units + advance


def extract_json_from_response(text: str) -> list:
    """Extract and normalize JSON content from a Google API response.

    Length-prefixed responses are parsed through the same incremental frame
    parser used by streaming code so frame parsing behavior stays centralized.
    """
    if not isinstance(text, str):
        raise TypeError(
            f"Input text is expected to be a string, got {type(text).__name__} instead."
        )

    content = text
    content = content.removeprefix(")]}'")
    content = content.lstrip()

    frame_parser = StreamingFrameParser()
    result = frame_parser.feed(content)
    result.extend(frame_parser.flush())
    if result:
        return result

    # Extract the entire content if parsing by frames failed
    content_stripped = content.strip()
    with contextlib.suppress(json.JSONDecodeError):
        parsed = json.loads(content_stripped)
        return parsed if isinstance(parsed, list) else [parsed]
    # Extract with NDJSON
    collected_lines = []
    for line in content_stripped.splitlines():
        line = line.strip()
        if not line:
            continue

        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue

        if isinstance(parsed, list):
            collected_lines.extend(parsed)
        elif isinstance(parsed, dict):
            collected_lines.append(parsed)

    if collected_lines:
        return collected_lines

    raise ValueError("Could not find a valid JSON object or array in the response.")
