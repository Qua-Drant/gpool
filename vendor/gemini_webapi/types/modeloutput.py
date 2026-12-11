# Modified 2026-12-11 by Qua-Drant for gpool (derived from HanaokaYuzu/Gemini-API by UZQueen, GNU AGPL-3.0).
# AGPL-3.0 §5(a) summary: Added the `error_card` property and removed retired deep-research and delta properties.
from textwrap import shorten

from pydantic import BaseModel

from .candidate import Candidate
from .citation import Citation
from .image import Image
from .video import GeneratedMedia, GeneratedVideo


class ModelOutput(BaseModel):
    """Classified output from gemini.google.com."""

    metadata: list[str]
    candidates: list[Candidate]
    chosen: int = 0

    def __str__(self) -> str:
        return shorten(self.text, width=100)

    def __repr__(self) -> str:
        return f"ModelOutput(metadata={self.metadata!r}, chosen={self.chosen!r}, candidates={self.candidates!r})"

    @property
    def rcid(self) -> str:
        return self.candidates[self.chosen].rcid

    @property
    def text(self) -> str:
        return self.candidates[self.chosen].text

    @property
    def thoughts(self) -> str | None:
        return self.candidates[self.chosen].thoughts

    @property
    def images(self) -> list[Image]:
        return self.candidates[self.chosen].images

    @property
    def videos(self) -> list[GeneratedVideo]:
        return self.candidates[self.chosen].generated_videos

    @property
    def media(self) -> list[GeneratedMedia]:
        return self.candidates[self.chosen].generated_media

    @property
    def citations(self) -> list[Citation]:
        return self.candidates[self.chosen].citations

    @property
    def error_card(self) -> bool:
        return self.candidates[self.chosen].error_card
