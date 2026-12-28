"""Canned-refusal, error-card and false tool-quota detection for upstream replies."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
import unicodedata

if TYPE_CHECKING:
    from .generation import GenerationResult

# Whole canned sentences (canonical form, see `_canon_refusal_text`). Upstream localizes them, so every
# language seen in real traffic is listed; a reply counts only when it opens with one complete sentence.
_REFUSAL_PREFIXES = (
    "i'm having a hard time fulfilling your request",
    "i am having a hard time fulfilling your request",
    "i'm unable to fulfill this request",
    "i am unable to fulfill this request",
    "i cannot fulfill this request",
    "i can't fulfill this request",
    "i'm sorry, i can't fulfill",
    "i'm sorry, but i can't fulfill",
    "sorry, i can't fulfill",
    "i encountered an error doing what you asked",
    "i seem to be encountering an error",
    "i'm a language model and don't have the capacity to help with that",
    "i'm a text-based ai and can't help with that",
    "由于程序代码的局限,我没法办到",
)
# Chinese canned replies vary their wording from call to call, so besides the whole sentences above a short,
# single-sentence, thoughtless reply counts when it opens with one of these stems and says it cannot help.
_REFUSAL_ZH_STEMS = (
    "我只是一个语言模型",
    "我是一个语言模型",
    "身为一个语言模型",
    "我只会生成文本",
)
_REFUSAL_ZH_TEXT_AI_STEMS = (
    "我只是一个文本ai",
    "我是一个文本ai",
    "身为一个文本ai",
)
# The added text-AI stems require a complete refusal body. A capability caveat can also open a real answer.
_REFUSAL_ZH_TEXT_AI_BODY_RE = re.compile(
    r"这超出了我的能力范围|我?无法提供这方面的帮助|我?帮不了这个忙"
    r"|(?:无法|不能)直接看图,但我仍然不能处理这个请求"
)
_REFUSAL_ZH_CUE_RE = re.compile(r"没办法|无法|没法|不能|帮不了|帮不上|超出|不具备")
_REFUSAL_ZH_ALTERNATIVE_RE = re.compile(
    r"[,;](?:(?:但(?:是)?|不过|然而),?)?(?:我(?:们)?|你(?:们)?)?(?:也|还|仍然?)?(?:可以|能够)(?![不没无])"
)
_REFUSAL_ZH_MAX_CHARS = 80
# Rule names reported by /v1/diag, in the order `_is_refusal` checks them.
_REFUSAL_RULE_GROUPS = (
    ("sentence", _REFUSAL_PREFIXES),
    ("zh_stem", _REFUSAL_ZH_STEMS),
    ("zh_text_ai_stem", _REFUSAL_ZH_TEXT_AI_STEMS),
)
_REFUSAL_APOSTROPHES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u02bc": "'"})
_REFUSAL_SPACE_RE = re.compile(r"\s+")
_REFUSAL_CJK_SPACE_RE = re.compile(r"(?<=[\u3000-\u9fff]) | (?=[\u3000-\u9fff])")
_REFUSAL_MAX_CHARS = 240

_TOOL_QUOTA_HEAD_WINDOW = 220
_TOOL_QUOTA_HINT_RE = re.compile(
    r"(?:工具调用|剩余\s*0|额度为\s*0|上限|用尽|用完|耗尽|tool[-_ ]?call|search call|no longer permitted|no remaining|quota|allowance|execution limit)",
    re.I,
)
_TOOL_QUOTA_META_RE = re.compile(
    r"(?:[「\"'][^」\"'\n]{0,40}(?:工具调用|tool[-_ ]?call|quota|limit)[^」\"'\n]{0,40}[」\"']"
    r"|(?:误判|误认为|误拒答|修复方案|并非|不是.{0,12}导致的|(?:检测|排查).{0,12}(?:误判|误拒答|拒答|额度误判)|detect(?:or)?|false\s+refusal|hallucinat|regex.{0,16}(?:detect|match|pattern|filter)))",
    re.I,
)
_FALSE_TOOL_QUOTA_ZH_RE = re.compile(
    r"(?:(?:当前|本轮|本次|此)?(?:会话|运行环境)?\s*(?:工具调用|`?tool[-_ ]?call`?\s*)(?:额度|次数|配额|上限)\s*"
    r"(?:已达上限|已达到上限|已用尽|已用完|已耗尽|为\s*0|归零)"
    r"|(?:工具调用|`?tool[-_ ]?call`?\s*)(?:额度|次数|配额)[^。\n]{0,16}(?:剩余\s*0\s*次?|为\s*0|已达上限|已用尽|已用完|已耗尽))",
    re.I,
)
_FALSE_TOOL_QUOTA_EN_RE = re.compile(
    r"(?:(?:execution|tool[-_ ]?call|tool|search)\s+(?:quota|limit|allowance|budget)\b[^.\n]{0,64}\b(?:reached|exhausted|exceeded|depleted|0|zero)\b"
    r"|\b(?:0|zero|no)\s+remaining\s+(?:search|tool)(?:\s+or\s+(?:search|tool))?\s+calls?\b"
    r"|\bfurther\s+tool(?:\s+and\s+search)?\s+calls?\s+are\s+no\s+longer\s+(?:permitted|allowed)\b"
    r"|\b(?:reached|hit|exhausted|exceeded)\s+(?:the\s+|my\s+|our\s+|your\s+)?(?:current\s+|session\s+|turn\s+)?(?:tool[-_ ]?call|tool|execution|search)\s+(?:quota|limit|allowance|cap)\b)",
    re.I,
)


def _canon_refusal_text(text: str) -> str:
    """Fold width, case, curly apostrophes and whitespace so localized canned sentences compare exactly."""
    folded = unicodedata.normalize("NFKC", text or "").translate(_REFUSAL_APOSTROPHES)
    spaced = _REFUSAL_SPACE_RE.sub(" ", folded).strip()
    return _REFUSAL_CJK_SPACE_RE.sub("", spaced).lower()


def _is_zh_stem_refusal(sample: str) -> bool:
    if len(sample) > _REFUSAL_ZH_MAX_CHARS:
        return False
    body = sample.rstrip("。.!！")
    stem, _, remainder = body.partition(",")
    if stem in _REFUSAL_ZH_TEXT_AI_STEMS:
        return _REFUSAL_ZH_TEXT_AI_BODY_RE.fullmatch(remainder) is not None
    if not sample.startswith(_REFUSAL_ZH_STEMS) or any(mark in body for mark in "。！？!?\n"):
        return False
    cue = _REFUSAL_ZH_CUE_RE.search(body)
    # Keep replies that follow the limitation with an affirmative alternative.
    return cue is not None and _REFUSAL_ZH_ALTERNATIVE_RE.search(body, cue.end()) is None


def _is_refusal(text: str, thoughts: str = "") -> bool:
    if (thoughts or "").strip():
        return False
    sample = _canon_refusal_text(text)
    if not sample or len(sample) > _REFUSAL_MAX_CHARS:
        return False
    return any(sample.startswith(prefix) for prefix in _REFUSAL_PREFIXES) or _is_zh_stem_refusal(sample)


def _might_be_refusal_prefix(text: str, thoughts: str = "") -> bool:
    if (thoughts or "").strip():
        return False
    sample = _canon_refusal_text(text)
    if not sample:
        return True
    if len(sample) > _REFUSAL_MAX_CHARS:
        return False
    if len(sample) <= _REFUSAL_ZH_MAX_CHARS and any(
        stem.startswith(sample) or sample.startswith(stem)
        for stem in _REFUSAL_ZH_STEMS + _REFUSAL_ZH_TEXT_AI_STEMS
    ):
        return True
    return any(prefix.startswith(sample) or sample.startswith(prefix) for prefix in _REFUSAL_PREFIXES)


def _is_false_tool_quota_refusal(text: str) -> bool:
    """Detect hallucinated refusals claiming tool-call quota/limit is exhausted (leading window only)."""
    if not text:
        return False
    head = text.lstrip()[:_TOOL_QUOTA_HEAD_WINDOW]
    if not head or not _TOOL_QUOTA_HINT_RE.search(head):
        return False
    if _TOOL_QUOTA_META_RE.search(head):
        return False
    return bool(_FALSE_TOOL_QUOTA_ZH_RE.search(head) or _FALSE_TOOL_QUOTA_EN_RE.search(head))


def _output_error_card(output: Any) -> bool:
    return getattr(output, "error_card", False) is True


def _is_canned_reply(result: GenerationResult, thoughts: str | None = None) -> bool:
    """An error card or a canned refusal sentence, either of which a fresh attempt may answer.

    `thoughts` overrides `result.thoughts` when those carry thoughts from an earlier call.
    """
    if result.tool_calls:
        return False
    if result.error_card:
        return True
    return _is_refusal(result.text, result.thoughts if thoughts is None else thoughts)


def _refusal_rule(result: GenerationResult) -> str:
    """Name what marked a canned reply: `error_card` or `<group>:<1-based position>`, never any reply text."""
    if result.error_card:
        return "error_card"
    sample = _canon_refusal_text(result.text)
    for group, openings in _REFUSAL_RULE_GROUPS:
        for position, opening in enumerate(openings, 1):
            if sample.startswith(opening):
                return f"{group}:{position}"
    return "unknown"


def _note_canned_reply(diag: dict[str, Any] | None, result: GenerationResult) -> None:
    """Record one canned reply; `refusal_rules` lists the rule behind each of them in call order."""
    if diag is None:
        return
    if result.error_card:
        diag["error_card"] = True
    diag.setdefault("refusal_rules", []).append(_refusal_rule(result))
