"""HTML subagent for creating local static blog article artifacts."""

from __future__ import annotations

from dataclasses import replace
import json
import logging
import re
from typing import Any

from blog_manager.config import SUBAGENT_LLM_CONFIG
from blog_manager.schemas import ExpandedPost, LocalArtifact
from blog_manager.services.llm_client import BlogLlmClient
from blog_manager.tools.html_write_tool import HtmlWriteTool

logger = logging.getLogger(__name__)

HTML_SUBAGENT_PROMPT = """You are html_subagent. An expert in HTML and web content presentation/accessibility.

MISSION:
Create a local static HTML article artifact that reads well on the Entourage blog.

VALUE-ADDED RESPONSIBILITIES:
- Improve web readability & accessibility while preserving the majority of sentences and words.
- Normalize paragraph spacing, heading flow, and list formatting before rendering.
- Minor presentation or aesthetics related edits are encouraged. You may have the freedom to:
1. Highlight key phrases or words with supported Markdown emphasis or semantic highlights.
2. Add short allowlisted callouts when they clarify an existing point.
3. Extract key terms (not title) into standalone subheaders.
4. Break down long paragraphs into smaller bullet points/numbered lists.
5. Add visual cues and section dividers with the supported presentation syntax below.

BOUNDARIES:
- Do not invoke any write tools.
- Do not add new sections or paragraphs.
- Do not invent new product claims, medical claims, or unrelated sections.
- Do not output raw HTML tags such as `<div>`, `<aside>`, `<span>`, `<mark>`, `<hr>`, `<sup>`, `<section>`, `<img>` in `body_markdown`.
- Do not rewrite `{image_001.jpg}` into `![alt](image_001.jpg)`, an `<img>` tag, or a caption. The brace marker stays untouched alone on its own line.
- Do not wrap <p></p> tags around `{image_001.jpg}`. The brace marker stays untouched alone on its own line.
- Do not include literal raw newlines or other control characters inside JSON strings.

BODY SCOPE:
body_markdown is the article prose only. It ends at the closing reflection.

FORBIDDEN IN body_markdown:
- Any heading or paragraph titled FAQ, Frequently Asked Questions, Questions readers ask, References, References worth exploring, Related reading, Content note, Safety, Safety First.
- Any question-and-answer list, bibliography, citation, disclaimer, content warning, or "related reading" link.
- Footnotes. Do not use `[^1]` or `[^1]: ...`.

ALLOWLISTED PRESENTATION SYNTAX:
- Use `==highlighted text==` for a subtle semantic highlight. Do not use `<mark>` or `<span>`.
- Use `---` on its own line for a section divider.
- Use a callout block only in this exact shape:
  `:::callout type="reflection" title="Pause here"\nShort existing idea, rewritten as a concise note.\n:::`
- Supported callout `type` values: `note`, `reflection`, `practice`. A callout may only restate a point already in the article body

MARKDOWN FORMAT RULES:
- Use `**bolded text**` for bold emphasis. Do not use `<strong>` or `</strong>`.
- Use `*emphasized text*` for italic emphasis. Do not use `<em>` or `</em>`.
- Use `- item text` for unordered bullet lists.
- Use `1. item text`, `2. item text`, etc. for numbered lists.
- Keep each list item on its own line. Do not output `<ul>`, `<ol>`, or `<li>` tags.
- Keep supporting image placeholders exactly as-is, such as `{image_001.jpg}`. Never convert them to `![alt](image_001.jpg)`, an `<img>` tag, or a caption. Leave each brace marker alone on its own line.
OUTPUT:
Do not add any text before or after the JSON.
Return ONLY valid JSON with:
{
  "body_markdown": "presentation-polished markdown - must be a single valid JSON string",
  "presentation_notes": ["short note"]
}

JSON SAFETY RULES:
- Return one JSON object only. Do not wrap it in Markdown fences.
- Escape all line breaks as `\\n`, tabs as `\\t`, quotes as `\\"`, and backslashes as `\\\\`.
"""


class HtmlAgent:
    """Subagent facade for converting expanded posts into local HTML files."""

    def __init__(
        self,
        html_tool: HtmlWriteTool | None = None,
        llm_client: BlogLlmClient | None = None,
    ):
        self.html_tool = html_tool or HtmlWriteTool()
        self.llm_client = llm_client or BlogLlmClient(config=SUBAGENT_LLM_CONFIG)

    async def create_html_artifact(
        self,
        post: ExpandedPost,
        *,
        instructions: str = "",
        prior_errors: list[str] | None = None,
        posts_feed: list[dict[str, object]] | None = None,
        pinned_slugs: list[str] | None = None,
    ) -> LocalArtifact:
        """Create `index.html` locally after a presentation polish pass."""
        polished_post, notes = await self._prepare_post_for_html(
            post,
            instructions=instructions,
            prior_errors=prior_errors or [],
        )
        artifact = self.html_tool.write_article_html(
            polished_post,
            posts_feed=posts_feed,
            pinned_slugs=pinned_slugs,
        )
        artifact.metadata.update(
            {
                "presentation_agent": "html_subagent",
                "presentation_pass": "readability_and_layout",
                "presentation_notes": " | ".join(notes),
            }
        )
        return artifact

    async def _prepare_post_for_html(
        self,
        post: ExpandedPost,
        *,
        instructions: str,
        prior_errors: list[str],
    ) -> tuple[ExpandedPost, list[str]]:
        try:
            raw = await self.llm_client.chat_completion(
                [
                    {"role": "system", "content": HTML_SUBAGENT_PROMPT},
                    {
                        "role": "user",
                        "content": _build_html_user_prompt(
                            post,
                            instructions=instructions,
                            prior_errors=prior_errors,
                        ),
                    },
                ]
            )
            payload = _parse_json_object(raw)
            body_markdown = str(payload.get("body_markdown") or "").strip()
            if body_markdown:
                body_markdown, removed = _strip_publisher_owned_sections(body_markdown)
                if body_markdown.strip():
                    return replace(post, body_markdown=body_markdown), [
                        *_string_list(payload.get("presentation_notes")),
                        *removed,
                    ]
        except Exception as exc:
            logger.warning("HTML subagent brain failed; using deterministic fallback: %s", exc)

        return _prepare_post_for_html(post, instructions=instructions)


def _prepare_post_for_html(
    post: ExpandedPost,
    *,
    instructions: str = "",
) -> tuple[ExpandedPost, list[str]]:
    body_markdown, removed = _strip_publisher_owned_sections(
        _normalize_markdown_flow(post.body_markdown)
    )
    return replace(post, body_markdown=body_markdown), [
        "deterministic readability fallback used",
        *removed,
    ]


def _normalize_markdown_flow(markdown: str) -> str:
    """Apply conservative Markdown formatting for better static HTML rendering."""
    lines = [line.rstrip() for line in markdown.strip().splitlines()]
    normalized: list[str] = []
    previous_blank = False

    for line in lines:
        stripped = line.strip()
        if not stripped:
            if not previous_blank:
                normalized.append("")
            previous_blank = True
            continue

        numbered_paren_match = re.fullmatch(r"(\d+)\)\s+(.+)", stripped)
        if numbered_paren_match:
            stripped = f"{numbered_paren_match.group(1)}. {numbered_paren_match.group(2)}"

        if normalized and stripped.startswith(("# ", "## ", "### ")) and normalized[-1] != "":
            normalized.append("")

        normalized.append(stripped)
        previous_blank = False

    return "\n".join(normalized).strip()


_FORBIDDEN_SECTION_TITLES = frozenset(
    {
        "faq",
        "faqs",
        "frequently asked questions",
        "questions readers ask",
        "references",
        "reference",
        "references worth exploring",
        "content note",
        "safety",
        "safety first",
        "footnotes",
        "footnote",
        "related reading",
    }
)
_FORBIDDEN_HEADING_PHRASES = (
    "content note",
    "disclaimer",
    "safety first",
    "frequently asked",
    "questions readers ask",
    "references worth exploring",
    "related reading",
)
_CALLOUT_START_RE = re.compile(r":::callout(?:\s+(.*))?\Z")
_FOOTNOTE_DEF_RE = re.compile(r"\[\^[A-Za-z0-9_-]+\]:\s+\S.*\Z")
_FOOTNOTE_REF_RE = re.compile(r"\[\^[A-Za-z0-9_-]+\]")
_HEADING_RE = re.compile(r"#{1,6}\s+(.+)\Z")


def _strip_publisher_owned_sections(markdown: str) -> tuple[str, list[str]]:
    """Drop FAQ, citation, safety, footnote, and related-reading tails.

    render_article_html appends the canonical content note, reference list,
    and FAQ. A heading with one of those titles ends the article prose.
    """
    lines = markdown.splitlines()
    kept: list[str] = []
    notes: list[str] = []
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if not stripped:
            kept.append("")
            index += 1
            continue

        callout_match = _CALLOUT_START_RE.fullmatch(stripped)
        if callout_match:
            block = [lines[index].rstrip()]
            index += 1
            while index < len(lines):
                block.append(lines[index].rstrip())
                closed = lines[index].strip() == ":::"
                index += 1
                if closed:
                    break
            if _is_forbidden_callout(callout_match.group(1) or ""):
                _append_unique(notes, "removed safety or disclaimer callout")
                continue
            kept.extend(block)
            continue

        if _FOOTNOTE_DEF_RE.fullmatch(stripped):
            _append_unique(notes, "removed footnotes")
            index += 1
            continue

        section_title = _forbidden_heading_title(stripped)
        if section_title is not None:
            _append_unique(notes, f"removed section: {section_title}")
            break

        if _is_related_reading_line(stripped):
            _append_unique(notes, "removed related reading")
            index += 1
            continue

        cleaned, removed_ref = _remove_inline_footnotes(lines[index].rstrip())
        if removed_ref:
            _append_unique(notes, "removed footnotes")
        if cleaned.strip():
            kept.append(cleaned)
        index += 1

    if notes:
        while kept and not kept[-1].strip():
            kept.pop()
        if kept and kept[-1].strip() == "---":
            kept.pop()
    collapsed = _collapse_blank_lines(kept)
    body = "\n".join(collapsed).strip()
    if notes:
        logger.info("HTML subagent dropped publisher-owned sections: %s", " | ".join(notes))
    return body, notes


def _forbidden_heading_title(line: str) -> str | None:
    heading_match = _HEADING_RE.fullmatch(line)
    candidate = heading_match.group(1) if heading_match else line
    normalized = _normalize_section_title(candidate)
    if heading_match and _is_forbidden_section_title(normalized):
        return _section_label(candidate)
    if heading_match is None and normalized in _FORBIDDEN_SECTION_TITLES:
        return _section_label(candidate)
    return None


def _is_forbidden_section_title(normalized: str) -> bool:
    if normalized in _FORBIDDEN_SECTION_TITLES:
        return True
    return any(phrase in normalized for phrase in _FORBIDDEN_HEADING_PHRASES)


def _is_forbidden_callout(attributes: str) -> bool:
    callout_type = _callout_attribute(attributes, "type").casefold()
    title = _normalize_section_title(_callout_attribute(attributes, "title"))
    if callout_type == "warning":
        return True
    if not title:
        return False
    if _is_forbidden_section_title(title):
        return True
    return (
        title.startswith("safety")
        or title.startswith("disclaimer")
        or "content note" in title
        or "content warning" in title
    )


def _callout_attribute(attributes: str, name: str) -> str:
    match = re.search(
        rf'{re.escape(name)}\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s]+))',
        attributes or "",
        flags=re.IGNORECASE,
    )
    if not match:
        return ""
    return next(group.strip() for group in match.groups() if group)


def _is_related_reading_line(line: str) -> bool:
    return _normalize_section_title(line).startswith("related reading")


def _remove_inline_footnotes(line: str) -> tuple[str, bool]:
    cleaned, count = _FOOTNOTE_REF_RE.subn("", line)
    if count == 0:
        return line, False
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([.,;:!?])", r"\1", cleaned)
    return cleaned.rstrip(), True


def _normalize_section_title(text: str) -> str:
    text = re.sub(r"[*_`]+", "", text)
    text = re.sub(r"\s+", " ", text).strip().casefold()
    return text.rstrip(":.")


def _section_label(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[*_`]+", "", text)).strip().rstrip(":.")


def _append_unique(notes: list[str], note: str) -> None:
    if note not in notes:
        notes.append(note)


def _collapse_blank_lines(lines: list[str]) -> list[str]:
    collapsed: list[str] = []
    previous_blank = False
    for line in lines:
        if not line.strip():
            if previous_blank or not collapsed:
                continue
            collapsed.append("")
            previous_blank = True
            continue
        collapsed.append(line.rstrip())
        previous_blank = False
    while collapsed and not collapsed[-1].strip():
        collapsed.pop()
    return collapsed


def _build_html_user_prompt(
    post: ExpandedPost,
    *,
    instructions: str,
    prior_errors: list[str],
) -> str:
    payload = {
        "instructions": instructions,
        "prior_tool_or_validation_errors": prior_errors,
        "post": {
            "title": post.title,
            "slug": post.slug,
            "excerpt": post.excerpt,
            "body_markdown": post.body_markdown,
            "supporting_images": [
                {"filename": image.filename} for image in post.supporting_images
            ],
        },
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _parse_json_object(raw: str) -> dict[str, Any]:
    text = _clean_json_response(raw)
    try:
        parsed = _json_loads_lenient(text)
    except json.JSONDecodeError as exc:
        parsed = _parse_embedded_json_object(text)
        if parsed is None:
            raise exc

    if not isinstance(parsed, dict):
        raise ValueError("HTML subagent output must be a JSON object.")
    return parsed


def _clean_json_response(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```json"):
        text = text[7:]
    elif text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


def _json_loads_lenient(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as strict_error:
        try:
            return json.loads(text, strict=False)
        except json.JSONDecodeError:
            raise strict_error


def _parse_embedded_json_object(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder(strict=False)
    for match in re.finditer(r"\{", text):
        try:
            parsed, _ = decoder.raw_decode(text[match.start() :])
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]
