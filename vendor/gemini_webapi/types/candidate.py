# Modified 2026-12-10 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Added `&` precheck to Candidate.decode_html and IncrementalHtmlUnescaper
# helper for lossless O(L) streaming HTML entity decoding. Modified 2026-12-11: `error_card` flag.
import html
import re
from textwrap import shorten

from pydantic import BaseModel, field_validator

from .citation import Citation
from .image import GeneratedImage, Image, WebImage
from .research import DeepResearchDocument, DeepResearchPlan
from .video import GeneratedMedia, GeneratedVideo

_ENTITY_BREAK_RE = re.compile(r"[;\t\n\f <]")


class IncrementalHtmlUnescaper:
    """Lossless incremental `html.unescape` for cumulative streaming text.

    Commits only the prefix guaranteed not to end inside a partial HTML character reference
    (e.g. `&am` before `p;` arrives), and falls back to full `html.unescape` if the prefix
    ever changes or shrinks.
    """

    __slots__ = ("_prev_raw", "_safe_len", "_safe_unescaped", "_modified")

    def __init__(self) -> None:
        self._prev_raw = ""
        self._safe_len = 0
        self._safe_unescaped = ""
        self._modified = False

    @staticmethod
    def _safe_cut(text: str, start: int = 0) -> int:
        last_amp = text.rfind("&", start)
        if last_amp == -1:
            return len(text)
        if _ENTITY_BREAK_RE.search(text, last_amp + 1) is not None:
            return len(text)
        return last_amp

    def feed(self, raw: str) -> str:
        if not raw:
            self._prev_raw = ""
            self._safe_len = 0
            self._safe_unescaped = ""
            self._modified = False
            return ""

        prev_raw = self._prev_raw
        safe_len = self._safe_len
        n = len(raw)

        if prev_raw:
            pn = len(prev_raw)
            if n == pn and raw == prev_raw:
                if safe_len == n:
                    return raw if not self._modified else self._safe_unescaped
                return self._safe_unescaped + html.unescape(raw[safe_len:])
            prefix_ok = n > pn and raw.startswith(prev_raw)
        else:
            prefix_ok = False

        if prefix_ok:
            last_amp = raw.rfind("&", safe_len)
            if last_amp == -1:
                self._prev_raw = raw
                self._safe_len = n
                if not self._modified:
                    return raw
                res = self._safe_unescaped + raw[safe_len:]
                self._safe_unescaped = res
                return res
            cut = n if _ENTITY_BREAK_RE.search(raw, last_amp + 1) is not None else last_amp
            if not self._modified and safe_len > 0:
                self._safe_unescaped = raw[:safe_len]
            if cut == n:
                delta = raw[safe_len:]
                unesc_delta = html.unescape(delta)
                res = self._safe_unescaped + unesc_delta
                self._prev_raw = raw
                self._safe_len = n
                self._safe_unescaped = res
                self._modified = self._modified or (unesc_delta != delta)
                return res
            if cut > safe_len:
                committed = raw[safe_len:cut]
                unesc_committed = html.unescape(committed)
                self._safe_unescaped = self._safe_unescaped + unesc_committed
                self._safe_len = cut
                self._prev_raw = raw
                self._modified = True
                return self._safe_unescaped + html.unescape(raw[cut:])
            self._prev_raw = raw
            self._modified = True
            return self._safe_unescaped + html.unescape(raw[safe_len:])

        # First frame or prefix changed/shortened -> full decode.
        if "&" not in raw:
            self._prev_raw = raw
            self._safe_len = n
            self._safe_unescaped = ""
            self._modified = False
            return raw
        cut = self._safe_cut(raw, 0)
        if cut == n:
            res = html.unescape(raw)
            self._prev_raw = raw
            self._safe_len = n
            self._modified = res != raw
            self._safe_unescaped = res if self._modified else ""
            return res
        if cut > 0:
            self._prev_raw = raw
            self._safe_len = cut
            self._safe_unescaped = html.unescape(raw[:cut])
            self._modified = True
            return self._safe_unescaped + html.unescape(raw[cut:])
        self._prev_raw = raw
        self._safe_len = 0
        self._safe_unescaped = ""
        self._modified = True
        return html.unescape(raw)


class Candidate(BaseModel):
    """A single reply candidate object in the model output. A full response from Gemini usually contains multiple reply candidates.

    Parameters
    ----------
    rcid: `str`
        Reply candidate ID to build the metadata
    text: `str`
        Text output
    thoughts: `str`, optional
        Model's thought process, can be empty.
    web_images: `list[WebImage]`, optional
        List of web images in reply, can be empty.
    generated_images: `list[GeneratedImage]`, optional
        List of generated images in reply, can be empty
    generated_videos: `list[GeneratedVideo]`, optional
        List of generated videos in reply, can be empty
    generated_media: `list[GeneratedMedia]`, optional
        List of generated media (music/audio) in reply, can be empty
    citations: `list[Citation]`, optional
        Web sources resolving the `[cite: N]` markers in `text`, can be empty
    deep_research_plan: `DeepResearchPlan`, optional
        Research plan proposed by a deep research turn, if any.
    deep_research_document: `DeepResearchDocument`, optional
        Inline report document attached by a deep research turn, if any.
    error_card: `bool`, optional
        True when Gemini answered with an error card instead of a reply: the web app shows `text`
        as a notice with a retry button.

    """

    rcid: str
    text: str
    text_delta: str | None = None
    thoughts: str | None = None
    thoughts_delta: str | None = None
    web_images: list[WebImage] = []
    generated_images: list[GeneratedImage] = []
    generated_videos: list[GeneratedVideo] = []
    generated_media: list[GeneratedMedia] = []
    citations: list[Citation] = []
    deep_research_plan: DeepResearchPlan | None = None
    deep_research_document: DeepResearchDocument | None = None
    error_card: bool = False

    def __str__(self) -> str:
        return shorten(self.text, width=100)

    def __repr__(self) -> str:
        return (
            f"Candidate(rcid={self.rcid!r}, text={shorten(self.text, width=100)!r}, "
            f"images={self.images!r}, videos={self.generated_videos!r}, media={self.generated_media!r})"
        )

    @field_validator("text", "thoughts")
    @classmethod
    def decode_html(cls, value: str) -> str:
        """Auto unescape HTML entities in text/thoughts if any."""
        if value and "&" in value:
            value = html.unescape(value)
        return value

    @property
    def images(self) -> list[Image]:
        images: list[Image] = [*self.web_images, *self.generated_images]
        return images
