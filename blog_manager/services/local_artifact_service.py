"""Local artifact tools used by blog publisher subagents.

This module intentionally has no S3 access. Subagents can write local files and
return artifact descriptors; the main pipeline owns S3 upload and cleanup.
"""

from __future__ import annotations

import base64
import html
import asyncio
import json
import logging
import math
import re
import shutil
from pathlib import Path
from typing import Protocol
from urllib.parse import quote, urlencode, urljoin
from urllib.request import Request, urlopen

from blog_manager.config import (
    BLOG_API_CONFIG,
    BLOG_STORAGE_CONFIG,
    IMAGE_CONFIG,
    INFOGRAPHIC_IMAGE_CONFIG,
)
from blog_manager.constants import (
    COVER_IMAGE_CONTENT_TYPE,
    COVER_IMAGE_FILENAME,
    PINTEREST_INFOGRAPHIC_CONTENT_TYPE,
    PINTEREST_INFOGRAPHIC_FILENAME,
    POST_HTML_CONTENT_TYPE,
    POST_HTML_FILENAME,
    POST_MARKDOWN_CONTENT_TYPE,
    POST_MARKDOWN_FILENAME,
)
from blog_manager.schemas import ExpandedPost, LocalArtifact, SupportingImage
from blog_manager.services.idea_parser import slugify

try:
    from together import Together  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional until image provider is enabled
    Together = None

logger = logging.getLogger(__name__)

_DEFAULT_BLOG_API_BASE_URL = "https://461utcww9c.execute-api.ap-southeast-1.amazonaws.com"

# Together Seedream rejects width * height outside this inclusive range.
_TOGETHER_MIN_PIXELS = 921_600
_TOGETHER_MAX_PIXELS = 16_777_216
_TOGETHER_DIMENSION_STEP = 16

_PLACEHOLDER_JPEG_BASE64 = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////"
    "////////////////////////////////2wBDAf//////////////////////////////////////////////////////////////////////////////////////"
    "//////////////////////////////wAARCAABAAEDASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAX/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/"
    "9oADAMBAAIQAxAAAAH/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAEFAqf/xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAEDAQE/ASP/xAAUEQE"
    "AAAAAAAAAAAAAAAAAAAAA/9oACAECAQE/ASP/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAY/Al//xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACA"
    "EBAAE/IV//2gAMAwEAAgADAAAAEP/EFBQRAQAAAAAAAAAAAAAAAAAAABD/2gAIAQMBAT8QH//EFBQRAQAAAAAAAAAAAAAAAAAAABD/2gAIAQIBAT8QH"
    "//EFBABAQAAAAAAAAAAAAAAAAAAABD/2gAIAQEAAT8QH//Z"
)


def _fit_together_image_size(width: int, height: int) -> tuple[int, int]:
    """Scale image dimensions into Together Seedream's allowed pixel range.

    The API requires ``921600 <= width * height <= 16777216``. Blog defaults
    such as 1200x630 (756000 px) and 630x630 (396900 px) are below that floor,
    and retrying the same request cannot succeed.
    """
    width = max(int(width), 1)
    height = max(int(height), 1)
    pixels = width * height
    if (
        _TOGETHER_MIN_PIXELS <= pixels <= _TOGETHER_MAX_PIXELS
        and width % _TOGETHER_DIMENSION_STEP == 0
        and height % _TOGETHER_DIMENSION_STEP == 0
    ):
        return width, height

    if pixels < _TOGETHER_MIN_PIXELS:
        scale = math.sqrt(_TOGETHER_MIN_PIXELS / pixels)
    elif pixels > _TOGETHER_MAX_PIXELS:
        scale = math.sqrt(_TOGETHER_MAX_PIXELS / pixels)
    else:
        scale = 1.0

    fitted_width = _ceil_to_step(width * scale, _TOGETHER_DIMENSION_STEP)
    fitted_height = _ceil_to_step(height * scale, _TOGETHER_DIMENSION_STEP)
    for _ in range(10_000):
        fitted_pixels = fitted_width * fitted_height
        if _TOGETHER_MIN_PIXELS <= fitted_pixels <= _TOGETHER_MAX_PIXELS:
            if (fitted_width, fitted_height) != (width, height):
                logger.info(
                    "Adjusted Together image size from %sx%s (%s px) to %sx%s (%s px).",
                    width,
                    height,
                    pixels,
                    fitted_width,
                    fitted_height,
                    fitted_pixels,
                )
            return fitted_width, fitted_height
        if fitted_pixels > _TOGETHER_MAX_PIXELS:
            if fitted_width >= fitted_height and fitted_width > _TOGETHER_DIMENSION_STEP:
                fitted_width -= _TOGETHER_DIMENSION_STEP
            elif fitted_height > _TOGETHER_DIMENSION_STEP:
                fitted_height -= _TOGETHER_DIMENSION_STEP
            else:
                break
        elif fitted_width / width <= fitted_height / height:
            fitted_width += _TOGETHER_DIMENSION_STEP
        else:
            fitted_height += _TOGETHER_DIMENSION_STEP

    raise LocalArtifactError(
        "Could not fit image dimensions "
        f"{width}x{height} into Together's pixel range "
        f"[{_TOGETHER_MIN_PIXELS}, {_TOGETHER_MAX_PIXELS}]."
    )


def _ceil_to_step(value: float, step: int) -> int:
    return max(step, math.ceil(value / step) * step)


class LocalArtifactError(RuntimeError):
    """Raised when a local artifact tool cannot complete safely."""


class ImageProvider(Protocol):
    """Provider interface for generating JPEG bytes from a prompt."""

    async def generate_jpeg(
        self,
        *,
        prompt: str,
        width: int,
        height: int,
        label: str = "image",
    ) -> bytes:
        ...


class ConfiguredImageProvider:
    """Configurable image provider wrapper.

    `BLOG_IMAGE_PROVIDER=together` uses Together's image API. `placeholder`
    returns a tiny valid JPEG for dry-run plumbing.
    """

    def __init__(self, config: dict | None = None):
        self.config = config or IMAGE_CONFIG

    async def generate_jpeg(
        self,
        *,
        prompt: str,
        width: int,
        height: int,
        label: str = "image",
    ) -> bytes:
        provider = str(self.config.get("PROVIDER") or "").strip().lower()
        if provider == "placeholder":
            return _default_image_bytes()
        if provider == "together":
            return await asyncio.to_thread(
                self._generate_together_image,
                prompt=prompt,
                width=width,
                height=height,
                label=label,
            )
        raise LocalArtifactError(
            "BLOG_IMAGE_PROVIDER is not configured with an implemented image provider."
        )

    def _generate_together_image(
        self,
        *,
        prompt: str,
        width: int,
        height: int,
        label: str = "image",
    ) -> bytes:
        if Together is None:
            raise LocalArtifactError("together is required for BLOG_IMAGE_PROVIDER=together.")
        model = str(self.config.get("MODEL") or "").strip()
        if not model:
            raise LocalArtifactError("BLOG_IMAGE_MODEL is required for Together image generation.")

        api_key = str(self.config.get("API_KEY") or "").strip()
        client = Together(api_key=api_key) if api_key else Together()
        requested_width, requested_height = width, height
        width, height = _fit_together_image_size(width, height)
        prompt_preview = _truncate_log_detail(prompt or "", 500)
        logger.info(
            "Together image request label=%s model=%s size=%sx%s requested=%sx%s prompt_chars=%s prompt=%s",
            label,
            model,
            width,
            height,
            requested_width,
            requested_height,
            len(prompt or ""),
            prompt_preview,
        )
        try:
            response = self._request_together_image(
                client,
                prompt=prompt,
                model=model,
                width=width,
                height=height,
                label=label,
            )
        except Exception as exc:
            logger.error(
                "Together image generation failed label=%s model=%s size=%sx%s requested=%sx%s prompt=%s %s",
                label,
                model,
                width,
                height,
                requested_width,
                requested_height,
                prompt_preview,
                _format_image_provider_exception(exc),
            )
            raise
        data_item = _first_response_item(response)

        image_bytes = _image_bytes_from_b64(data_item)
        if image_bytes:
            logger.info(
                "Together image generated label=%s model=%s size=%sx%s bytes=%s",
                label,
                model,
                width,
                height,
                len(image_bytes),
            )
            return image_bytes

        image_bytes = self._image_bytes_from_url(data_item, label=label, model=model)
        if image_bytes:
            logger.info(
                "Together image downloaded from URL label=%s model=%s size=%sx%s bytes=%s",
                label,
                model,
                width,
                height,
                len(image_bytes),
            )
            return image_bytes

        logger.error(
            "Together image response did not include usable b64_json or url "
            "label=%s model=%s size=%sx%s item_fields=%s; using default image.",
            label,
            model,
            width,
            height,
            _response_item_fields(data_item),
        )
        return _default_image_bytes()

    def _request_together_image(
        self,
        client: object,
        *,
        prompt: str,
        model: str,
        width: int,
        height: int,
        label: str,
    ) -> object:
        """Call Together images.generate, dropping unsupported keyword arguments."""
        attempts = (
            {
                "prompt": prompt,
                "model": model,
                "width": width,
                "height": height,
                "response_format": "base64",
            },
            {
                "prompt": prompt,
                "model": model,
                "width": width,
                "height": height,
            },
            {"prompt": prompt, "model": model},
        )
        images = getattr(client, "images")
        for index, kwargs in enumerate(attempts):
            try:
                return images.generate(**kwargs)
            except TypeError as exc:
                logger.warning(
                    "Together image API rejected parameters label=%s model=%s keys=%s error=%s",
                    label,
                    model,
                    ",".join(kwargs),
                    exc,
                )
                if index == len(attempts) - 1:
                    raise
        raise LocalArtifactError("Together image generation did not attempt a request.")

    def _image_bytes_from_url(
        self,
        data_item: object | None,
        *,
        label: str = "image",
        model: str = "",
    ) -> bytes:
        url = str(getattr(data_item, "url", "") or "").strip()
        if not url:
            return b""
        timeout = int(self.config.get("TIMEOUT_SEC") or IMAGE_CONFIG["TIMEOUT_SEC"])
        request = Request(
            url,
            headers={"User-Agent": "entourage-blog-publisher/1.0"},
        )
        try:
            with urlopen(request, timeout=timeout) as response:
                return response.read()
        except Exception as exc:
            logger.error(
                "Together image URL download failed label=%s model=%s timeout_sec=%s %s",
                label,
                model,
                timeout,
                _format_image_provider_exception(exc),
            )
            return b""


class LocalArtifactService:
    """Local-only tool service for HTML and image artifacts."""

    def __init__(
        self,
        work_root: str | Path | None = None,
        image_provider: ImageProvider | None = None,
        infographic_image_provider: ImageProvider | None = None,
    ):
        self.work_root = Path(work_root or BLOG_STORAGE_CONFIG["LOCAL_WORK_ROOT"]).resolve()
        self.image_provider = image_provider or ConfiguredImageProvider()
        self.infographic_image_provider = infographic_image_provider or ConfiguredImageProvider(
            INFOGRAPHIC_IMAGE_CONFIG
        )

    def write_article_html(
        self,
        post: ExpandedPost,
        *,
        posts_feed: list[dict[str, object]] | None = None,
        pinned_slugs: list[str] | None = None,
    ) -> LocalArtifact:
        """Render and write a static article HTML file under the post slug."""
        slug = _validate_slug(post.slug)
        output_path = self._post_dir(slug) / POST_HTML_FILENAME
        html_text = render_article_html(post, posts_feed=posts_feed, pinned_slugs=pinned_slugs)
        _write_text(output_path, html_text)
        return LocalArtifact(
            local_path=str(output_path),
            relative_key=f"blog/{slug}/{POST_HTML_FILENAME}",
            content_type=POST_HTML_CONTENT_TYPE,
            metadata={"slug": slug, "artifact_type": "html"},
        )

    def write_article_markdown(self, post: ExpandedPost) -> LocalArtifact:
        """Render and write the agent-facing Markdown twin. No LLM call."""
        slug = _validate_slug(post.slug)
        output_path = self._post_dir(slug) / POST_MARKDOWN_FILENAME
        _write_text(output_path, render_article_markdown(post))
        return LocalArtifact(
            local_path=str(output_path),
            relative_key=f"blog/{slug}/{POST_MARKDOWN_FILENAME}",
            content_type=POST_MARKDOWN_CONTENT_TYPE,
            metadata={"slug": slug, "artifact_type": "markdown"},
        )

    async def create_cover_jpg(self, post: ExpandedPost) -> LocalArtifact:
        """Generate and write a local JPEG cover image under the post slug."""
        slug = _validate_slug(post.slug)
        output_path = self._post_dir(slug) / COVER_IMAGE_FILENAME
        logger.info(
            "Generating cover image slug=%s size=%sx%s prompt_chars=%s",
            slug,
            IMAGE_CONFIG["COVER_WIDTH"],
            IMAGE_CONFIG["COVER_HEIGHT"],
            len(post.image_prompt or ""),
        )
        image_bytes = await self.image_provider.generate_jpeg(
            prompt=post.image_prompt,
            width=IMAGE_CONFIG["COVER_WIDTH"],
            height=IMAGE_CONFIG["COVER_HEIGHT"],
            label=f"cover:{slug}",
        )
        _validate_jpeg(image_bytes)
        _write_bytes(output_path, image_bytes)
        return LocalArtifact(
            local_path=str(output_path),
            relative_key=f"blog/{slug}/{COVER_IMAGE_FILENAME}",
            content_type=COVER_IMAGE_CONTENT_TYPE,
            metadata={"slug": slug, "artifact_type": "cover_image"},
        )

    async def create_supporting_jpg(
        self,
        post: ExpandedPost,
        supporting_image: SupportingImage,
    ) -> LocalArtifact:
        """Generate and write one local supporting JPEG image under the post slug."""
        slug = _validate_slug(post.slug)
        filename = _validate_supporting_image_filename(supporting_image.filename)
        output_path = self._post_dir(slug) / filename
        logger.info(
            "Generating supporting image slug=%s filename=%s size=%sx%s prompt_chars=%s",
            slug,
            filename,
            IMAGE_CONFIG["SUPPORTING_WIDTH"],
            IMAGE_CONFIG["SUPPORTING_HEIGHT"],
            len(supporting_image.prompt or ""),
        )
        image_bytes = await self.image_provider.generate_jpeg(
            prompt=supporting_image.prompt,
            width=IMAGE_CONFIG["SUPPORTING_WIDTH"],
            height=IMAGE_CONFIG["SUPPORTING_HEIGHT"],
            label=f"supporting:{slug}/{filename}",
        )
        _validate_jpeg(image_bytes)
        _write_bytes(output_path, image_bytes)
        return LocalArtifact(
            local_path=str(output_path),
            relative_key=f"blog/{slug}/{filename}",
            content_type=COVER_IMAGE_CONTENT_TYPE,
            metadata={
                "slug": slug,
                "artifact_type": "supporting_image",
                "filename": filename,
                "alt_text": supporting_image.alt_text,
            },
        )

    async def create_pinterest_jpg(
        self,
        post: ExpandedPost,
        *,
        prompt: str,
        width: int,
        height: int,
    ) -> LocalArtifact:
        """Generate one local Pinterest infographic JPEG. Does not affect cover images."""
        slug = _validate_slug(post.slug)
        output_path = self._post_dir(slug) / PINTEREST_INFOGRAPHIC_FILENAME
        logger.info(
            "Generating infographic image slug=%s size=%sx%s prompt_chars=%s",
            slug,
            width,
            height,
            len(prompt or ""),
        )
        image_bytes = await self.infographic_image_provider.generate_jpeg(
            prompt=prompt,
            width=width,
            height=height,
            label=f"infographic:{slug}",
        )
        jpeg_bytes = _coerce_jpeg(image_bytes)
        _write_bytes(output_path, jpeg_bytes)
        return LocalArtifact(
            local_path=str(output_path),
            relative_key=f"blog/{slug}/{PINTEREST_INFOGRAPHIC_FILENAME}",
            content_type=PINTEREST_INFOGRAPHIC_CONTENT_TYPE,
            metadata={
                "slug": slug,
                "artifact_type": "pinterest_infographic",
                "width": str(width),
                "height": str(height),
            },
        )

    def insert_pinterest_infographic(
        self,
        html_path: str,
        *,
        alt: str,
        width: int,
        height: int,
    ) -> None:
        """Insert the pin after the article body when the image was generated."""
        path = self._safe_path(html_path)
        html_text = path.read_text(encoding="utf-8")
        updated = _insert_pinterest_figure(html_text, alt=alt, width=width, height=height)
        if updated != html_text:
            path.write_text(updated, encoding="utf-8")

    def clear_post_artifacts(self, slug: str) -> None:
        """Delete all local artifacts for one post slug.

        This is intended for the main pipeline after confirming S3 uploads.
        Subagents should not call cleanup.
        """
        post_dir = self._post_dir(_validate_slug(slug))
        if post_dir.exists():
            shutil.rmtree(post_dir)

    def clear_artifact(self, artifact: LocalArtifact) -> None:
        """Delete a single local artifact after upload confirmation."""
        path = self._safe_path(artifact.local_path)
        if path.exists():
            path.unlink()

    def validate_artifact(
        self,
        artifact: LocalArtifact | None,
        *,
        slug: str,
        filename: str,
        content_type: str,
    ) -> list[str]:
        """Return validation errors for a local artifact descriptor."""
        errors: list[str] = []
        if artifact is None:
            return ["Artifact is missing."]

        expected_key = f"blog/{_validate_slug(slug)}/{filename}"
        if artifact.relative_key != expected_key:
            errors.append(
                f"Artifact key mismatch: expected {expected_key}, got {artifact.relative_key}."
            )
        if artifact.content_type != content_type:
            errors.append(
                f"Artifact content type mismatch: expected {content_type}, got {artifact.content_type}."
            )

        try:
            path = self._safe_path(artifact.local_path)
        except LocalArtifactError as exc:
            return [*errors, str(exc)]

        if not path.is_file():
            errors.append(f"Artifact file does not exist: {path}.")
        return errors

    def _post_dir(self, slug: str) -> Path:
        path = self._safe_path(self.work_root / "blog" / slug)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _safe_path(self, path: str | Path) -> Path:
        resolved = Path(path).resolve()
        if self.work_root != resolved and self.work_root not in resolved.parents:
            raise LocalArtifactError(f"Path escapes local work root: {resolved}")
        return resolved


_BLOG_CATEGORY_CAMPAIGNS = {
    "purpose": "purpose",
    "stoicism": "stoicism",
    "relationships": "relationships",
    "finance": "finance",
    "inner work": "inner-work",
    "discipline": "discipline",
    "meditation": "meditation",
    "productivity": "discipline",
    "philosophy": "philosophy",
    "habit": "discipline",
    "habits": "discipline",
    "unknown": "unknown",
}


def _article_campaign_slug(category: str) -> str:
    key = str(category or "").strip().casefold()
    return _BLOG_CATEGORY_CAMPAIGNS.get(key, "unknown")


def _store_get_url(*, campaign: str, content: str, store: str) -> str:
    query = urlencode(
        {
            "utm_source": "blog",
            "utm_medium": "cta",
            "utm_campaign": campaign,
            "utm_content": content,
            "store": store,
        }
    )
    return f"https://www.entourage-ai.life/get.html?{query}"


def _render_store_cta(post: ExpandedPost) -> str:
    """Bottom-of-article store badges. Google referrer swaps utm_source in the browser."""
    campaign = _article_campaign_slug(post.category)
    content = _validate_slug(post.slug)
    ios = html.escape(_store_get_url(campaign=campaign, content=content, store="ios"))
    android = html.escape(_store_get_url(campaign=campaign, content=content, store="android"))
    return f"""<section class="store-cta" aria-labelledby="getAppTitle">
            <h2 id="getAppTitle">Get Entourage Life <span class="gradient-text">today</span></h2>
            <div class="stores">
                <a class="store-btn" data-store-gate="article" href="{ios}">
                    <svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M16.365 1.43c0 1.14-.493 2.27-1.177 3.08-.744.9-1.99 1.57-2.987 1.57-.12 0-.23-.02-.3-.03-.01-.06-.04-.22-.04-.39 0-1.15.572-2.27 1.206-2.98.804-.94 2.142-1.64 3.248-1.68.03.13.05.28.05.43zm4.565 15.71c-.03.07-.463 1.58-1.518 3.12-.945 1.34-1.94 2.71-3.43 2.71-1.517 0-1.9-.88-3.63-.88-1.698 0-2.302.91-3.67.91-1.377 0-2.332-1.26-3.428-2.8-1.287-1.82-2.323-4.63-2.323-7.28 0-4.28 2.797-6.55 5.552-6.55 1.448 0 2.675.95 3.6.95.865 0 2.222-1.01 3.902-1.01.613 0 2.886.06 4.374 2.19-.13.09-2.383 1.37-2.383 4.19 0 3.26 2.854 4.42 2.955 4.45z"/></svg>
                    <span><small>Download on the</small>App Store</span>
                </a>
                <a class="store-btn" data-store-gate="article" href="{android}">
                    <svg viewBox="0 0 24 24" aria-hidden="true"><path fill="#00d7fe" d="M3.6 1.8 13.3 12 3.6 22.2c-.4-.2-.6-.7-.6-1.2V3c0-.5.2-1 .6-1.2z"/><path fill="#ffce00" d="m16.6 15.4-3.3-3.4 3.3-3.4 4 2.3c1.1.6 1.1 1.6 0 2.2z"/><path fill="#ff3a44" d="M16.6 15.4 13.3 12 3.6 22.2c.4.3 1 .3 1.6 0z"/><path fill="#00f076" d="M16.6 8.6 5.2 1.8c-.6-.3-1.2-.3-1.6 0L13.3 12z"/></svg>
                    <span><small>Get it on</small>Google Play</span>
                </a>
            </div>
        </section>
        <script>
            (function () {{
                var host = '';
                try {{ host = new URL(document.referrer).hostname; }} catch (e) {{ return; }}
                if (!/(^|\\.)google\\./i.test(host)) return;
                document.querySelectorAll('a[data-store-gate="article"]').forEach(function (link) {{
                    var url = new URL(link.href);
                    url.searchParams.set('utm_source', 'google');
                    link.href = url.toString();
                }});
            }})();
        </script>"""


def render_article_html(
    post: ExpandedPost,
    *,
    posts_feed: list[dict[str, object]] | None = None,
    pinned_slugs: list[str] | None = None,
) -> str:
    """Render a complete static HTML article from expanded post content."""
    title = html.escape(post.title)
    excerpt = html.escape(post.excerpt)
    seo_title = html.escape(post.seo_title or post.title)
    seo_description = html.escape(post.seo_description or post.excerpt)
    body = markdown_to_html(post.body_markdown, supporting_images=post.supporting_images)
    cover_path = html.escape(f"cover.jpg")
    cover_width = int(IMAGE_CONFIG["COVER_WIDTH"])
    cover_height = int(IMAGE_CONFIG["COVER_HEIGHT"])
    article_url = html.escape(_article_url(post))
    cover_url = html.escape(_cover_image_url(post))
    rss_url = html.escape(_rss_feed_url())
    article_tags = _article_tags(post)
    article_meta_tags = "\n".join(
        f'    <meta property="article:tag" content="{html.escape(tag)}">'
        for tag in article_tags
    )
    structured_data = _structured_data_scripts(post)
    content_note = _render_safety_notes(post.safety_notes)
    references = _render_citation_suggestions(post.citation_suggestions)
    faq_section = _render_faq_section(post)
    app_section = _render_app_section_link(post)
    growth_sections = _render_growth_sections(
        post,
        posts_feed=posts_feed,
        pinned_slugs=pinned_slugs,
    )
    store_cta = _render_store_cta(post)
    blog_api_base_url = html.escape(_blog_api_base_url())
    article_script = _render_article_script(post)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{seo_title}</title>
    <meta name="description" content="{seo_description}">
    <meta name="blog-api-base-url" content="{blog_api_base_url}">
    <link rel="stylesheet" href="../blog-client.css">
    <link rel="canonical" href="{article_url}">
    <meta property="og:type" content="article">
    <meta property="og:title" content="{seo_title}">
    <meta property="og:description" content="{seo_description}">
    <meta property="og:url" content="{article_url}">
    <meta property="og:image" content="{cover_url}">
    <meta name="twitter:card" content="summary_large_image">
    <meta name="twitter:title" content="{seo_title}">
    <meta name="twitter:description" content="{seo_description}">
    <meta name="twitter:image" content="{cover_url}">
    <meta property="article:published_time" content="{html.escape(post.date)}">
    <link rel="alternate" type="application/rss+xml" title="Entourage Life Blog" href="{rss_url}">
{article_meta_tags}
{structured_data}
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; line-height: 1.7; color: #1f2937; margin: 0; background: #f9fafb; }}
        main {{ max-width: 900px; margin: 0 auto; padding: 2rem 1.25rem 4rem; background: #ffffff; }}
        .cover {{ width: 100%; height: auto; border-radius: 16px; margin: 1.5rem 0; object-fit: cover; }}
        .supporting-figure {{ margin: 1.5rem auto; max-width: 520px; }}
        .supporting-image {{ display: block; width: 100%; max-width: 100%; max-height: 360px; border-radius: 12px; object-fit: cover; }}
        .pinterest-infographic {{ margin: 2rem auto; max-width: 420px; text-align: center; }}
        .pinterest-infographic img {{ display: block; height: auto; margin: 0 auto; max-width: 100%; width: 100%; }}
        .meta {{ color: #6b7280; font-size: 0.95rem; }}
        .excerpt {{ color: #5b21b6; font-size: 1.05rem; }}
        .content-note, .reference-list {{ background: #fff7ed; border-left: 4px solid #f97316; border-radius: 12px; margin-top: 2rem; padding: 1rem 1.25rem; }}
        .article-faq, .app-feature-link {{ background: #f8fafc; border-radius: 12px; margin-top: 2rem; padding: 1rem 1.25rem; }}
        .article-faq dt {{ font-weight: 800; margin-top: 0.8rem; }}
        .article-faq dd {{ margin: 0.3rem 0 0; }}
        .callout {{ background: #eef2ff; border-left: 4px solid #6366f1; border-radius: 12px; margin: 1.5rem 0; padding: 1rem 1.25rem; }}
        .callout h4 {{ margin: 0 0 0.5rem; }}
        .section-divider {{ border: 0; border-top: 1px solid #e5e7eb; margin: 2rem 0; }}
        .semantic-highlight {{ background: #fef3c7; border-radius: 4px; padding: 0.05rem 0.2rem; }}
        .footnotes {{ border-top: 1px solid #e5e7eb; color: #4b5563; font-size: 0.95rem; margin-top: 2rem; padding-top: 1rem; }}
        .subscribe-cta, .comments-section, .related-posts, .share-actions {{ background: #eef2ff; border-radius: 14px; margin-top: 2rem; padding: 1rem 1.25rem; }}
        .subscribe-cta form {{ display: flex; gap: 0.75rem; flex-wrap: wrap; margin-top: 1rem; }}
        .subscribe-cta input {{ border: 1px solid #c7d2fe; border-radius: 999px; flex: 1 1 220px; font: inherit; padding: 0.8rem 1rem; }}
        .subscribe-cta button {{ background: #6366f1; border: none; border-radius: 999px; color: white; cursor: pointer; font: inherit; font-weight: 800; padding: 0.8rem 1.2rem; }}
        .subscribe-status {{ border-radius: 12px; font-size: 0.95rem; font-weight: 600; margin: 0.75rem 0 0; padding: 0.85rem 1rem; }}
        .subscribe-status[hidden] {{ display: none; }}
        .subscribe-status.is-success {{ background: #ecfdf5; border: 1px solid #6ee7b7; color: #065f46; }}
        .subscribe-status.is-error {{ background: #fef2f2; border: 1px solid #fca5a5; color: #991b1b; }}
        .comments-section, .share-actions {{ background: #f9fafb; border: 1px solid #e5e7eb; }}
        .share-actions h2 {{ margin: 0 0 0.75rem; }}
        .share-copy-row {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 0.75rem;
            margin-bottom: 0.75rem;
        }}
        .share-copy-row h2 {{ margin: 0; }}
        .share-links {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 0.5rem 0.75rem; }}
        .share-links a {{ display: inline-block; }}
        .copy-link-button {{ background: #6366f1; border: none; border-radius: 999px; color: white; cursor: pointer; font: inherit; font-weight: 700; padding: 0.4rem 0.9rem; }}
        h1, h2, h3 {{ color: #111827; line-height: 1.25; }}
        p {{ margin: 1rem 0; }}
        a {{ color: #4f46e5; }}
        blockquote {{ border-left: 4px solid #6366f1; margin: 1.5rem 0; padding-left: 1rem; color: #4b5563; }}
        .store-cta {{ position: relative; margin: 2rem -1.25rem -4rem; padding: 2.6rem 1.25rem 2.8rem; text-align: center; color: #fff; overflow: hidden; background: radial-gradient(520px 200px at 50% 130%, rgba(196, 181, 253, 0.55), transparent 62%), radial-gradient(420px 180px at 8% -30%, rgba(125, 211, 252, 0.4), transparent 60%), linear-gradient(165deg, #4f46e5 0%, #6d5bd0 55%, #7c6bb8 100%); }}
        .store-cta h2 {{ color: #fff; font-size: clamp(1.35rem, 3vw, 1.8rem); font-weight: 800; letter-spacing: -0.02em; line-height: 1.15; margin: 0 auto 1.1rem; max-width: 16em; }}
        .store-cta .gradient-text {{ background: linear-gradient(92deg, #6ee7b7 0%, #67e8f9 45%, #ddd6fe 100%); -webkit-background-clip: text; background-clip: text; color: transparent; }}
        .store-cta .stores {{ display: flex; flex-wrap: wrap; gap: 0.9rem; justify-content: center; }}
        .store-cta .store-btn {{ position: relative; display: inline-flex; align-items: center; gap: 0.75rem; padding: 0.7rem 1.35rem 0.7rem 1rem; border-radius: 14px; background: #fff; color: #0f172a; text-decoration: none; font-weight: 700; line-height: 1.15; overflow: hidden; box-shadow: 0 14px 30px -12px rgba(15, 23, 42, 0.45); }}
        .store-cta .store-btn small {{ display: block; font-size: 0.68rem; font-weight: 600; opacity: 0.65; letter-spacing: 0.02em; }}
        .store-cta .store-btn span {{ display: block; font-size: 1rem; text-align: left; }}
        .store-cta .store-btn svg {{ width: 26px; height: 26px; flex-shrink: 0; }}
    </style>
</head>
<body>
    <main>
        <p><a href="../../blogs.html">Back to Blog</a></p>
        <article>
            <p class="meta">Entourage Life · {html.escape(post.date)}</p>
            <h1>{title}</h1>
            <p class="excerpt"><strong>{excerpt}</strong></p>
            <img class="cover" src="{cover_path}" width="{cover_width}" height="{cover_height}" alt="{title}">
            {body}
            {content_note}
            {references}
            {faq_section}
        </article>
        {growth_sections}
        {app_section}
        {store_cta}
    </main>
{article_script}
</body>
</html>
"""


def render_article_markdown(post: ExpandedPost) -> str:
    """Render the Markdown twin from the expanded post."""
    body = post.body_markdown
    for image in post.supporting_images:
        url = _absolute_url(f"blog/{post.slug}/{image.filename}")
        alt = image.alt_text.replace("[", "").replace("]", "")
        body = body.replace("{" + image.filename + "}", f"![{alt}]({url})")
    return render_markdown_document(
        title=post.title,
        slug=post.slug,
        date=post.date,
        excerpt=post.excerpt,
        category=post.category,
        tags=list(post.tags),
        body_markdown=body,
        faq_items=list(post.faq_items),
        citation_suggestions=list(post.citation_suggestions),
    )


def render_markdown_document(
    *,
    title: str,
    slug: str,
    date: str,
    excerpt: str,
    category: str,
    tags: list[str],
    body_markdown: str,
    faq_items: list[dict[str, str]],
    citation_suggestions: list[str],
) -> str:
    """Shared Markdown shape for new posts and the backfill worker."""
    canonical = _absolute_url(f"blog/{slug}/index.html")
    lines = [
        "---",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"slug: {json.dumps(slug, ensure_ascii=False)}",
        f"date: {json.dumps(date, ensure_ascii=False)}",
        f"category: {json.dumps(category, ensure_ascii=False)}",
        "tags: " + json.dumps(list(tags), ensure_ascii=False),
        f"canonical_url: {json.dumps(canonical, ensure_ascii=False)}",
        f"description: {json.dumps(excerpt, ensure_ascii=False)}",
        "---",
        "",
        f"# {title}",
        "",
        excerpt.strip(),
        "",
        body_markdown.strip(),
        "",
    ]
    faq_lines: list[str] = []
    for item in faq_items:
        question = str(item.get("question") or "").strip()
        answer = str(item.get("answer") or "").strip()
        if question and answer:
            faq_lines.append(f"### {question}")
            faq_lines.append("")
            faq_lines.append(answer)
            faq_lines.append("")
    if faq_lines:
        lines.extend(["## Questions readers ask", "", *faq_lines])
    citation_lines: list[str] = []
    for item in citation_suggestions:
        raw = str(item or "").strip()
        if not raw:
            continue
        label, separator, url = raw.partition(" | ")
        href = url.strip()
        if separator and _CITATION_URL_RE.match(href):
            citation_lines.append(f"- [{label.strip()}]({href})")
        elif separator:
            citation_lines.append(f"- {label.strip()}")
        else:
            citation_lines.append(f"- {raw}")
    if citation_lines:
        lines.extend(["## References worth exploring", "", *citation_lines, ""])
    app_url, app_label = _APP_SECTION_BY_CATEGORY.get(
        str(category or "").strip().casefold(),
        _APP_SECTION_BY_CATEGORY["unknown"],
    )
    campaign = _article_campaign_slug(category)
    content = _validate_slug(slug)
    ios = _store_get_url(campaign=campaign, content=content, store="ios")
    android = _store_get_url(campaign=campaign, content=content, store="android")
    lines.extend(
        [
            "## In the app",
            "",
            f"[{app_label}]({app_url})",
            "",
            "Entourage Life is a self-care companion, not medical care or therapy.",
            "",
            f"[App Store]({ios})",
            "",
            f"[Google Play]({android})",
            "",
        ]
    )
    return "\n".join(lines)


def _tag_list(tags: object) -> list[str]:
    if not isinstance(tags, list):
        return []
    return [str(tag) for tag in tags if str(tag).strip()]


def render_backfill_markdown(entry: dict[str, object], article_html: str) -> str:
    """Build a Markdown twin from a live article HTML file. No LLM call."""
    slug = _validate_slug(str(entry.get("slug") or ""))
    article_match = re.search(r"<article\b[^>]*>(.*)</article>", article_html, flags=re.I | re.S)
    article = article_match.group(1) if article_match else article_html
    article = re.sub(r'<section class="(?:article-faq|content-note|reference-list)">.*?</section>', "", article, flags=re.S)
    faq_items = _faq_items_from_article_html(article_html)
    return render_markdown_document(
        title=str(entry.get("title") or "Untitled Post"),
        slug=slug,
        date=str(entry.get("date") or ""),
        excerpt=str(entry.get("excerpt") or ""),
        category=str(entry.get("category") or "Unknown"),
        tags=_tag_list(entry.get("tags")),
        body_markdown=_html_fragment_to_markdown(article),
        faq_items=faq_items,
        citation_suggestions=[],
    )


def _faq_items_from_article_html(html_text: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for match in re.finditer(
        r'<script type="application/ld\+json">\s*(\{.*?\})\s*</script>',
        html_text,
        flags=re.S,
    ):
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if payload.get("@type") != "FAQPage":
            continue
        for entity in payload.get("mainEntity") or []:
            question = str(entity.get("name") or "").strip()
            answer = str((entity.get("acceptedAnswer") or {}).get("text") or "").strip()
            if question and answer:
                items.append({"question": question, "answer": answer})
    return items


def _html_fragment_to_markdown(fragment: str) -> str:
    text = re.sub(r"<script\b[^>]*>.*?</script>", "", fragment, flags=re.I | re.S)
    text = re.sub(r"<style\b[^>]*>.*?</style>", "", text, flags=re.I | re.S)
    text = re.sub(r"<h1[^>]*>", "\n# ", text, flags=re.I)
    text = re.sub(r"<h2[^>]*>", "\n## ", text, flags=re.I)
    text = re.sub(r"<h3[^>]*>", "\n### ", text, flags=re.I)
    text = re.sub(r"<h4[^>]*>", "\n#### ", text, flags=re.I)
    text = re.sub(r"</h[1-4]>", "\n", text, flags=re.I)
    text = re.sub(r"<li[^>]*>", "\n- ", text, flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p>", "\n\n", text, flags=re.I)
    text = re.sub(r"<blockquote[^>]*>", "\n> ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    kept: list[str] = []
    blank = False
    for line in text.splitlines():
        cleaned = re.sub(r"[ \t]+", " ", line).strip()
        if not cleaned:
            if kept and not blank:
                kept.append("")
            blank = True
            continue
        blank = False
        kept.append(cleaned)
    return "\n".join(kept).strip()


def markdown_to_html(
    markdown: str,
    *,
    supporting_images: list[SupportingImage] | None = None,
) -> str:
    """Convert a conservative Markdown subset into static HTML."""
    blocks: list[str] = []
    list_items: list[str] = []
    list_tag: str | None = None
    footnotes: list[tuple[str, str]] = []
    supporting_image_by_filename = {
        image.filename: image for image in supporting_images or []
    }
    supporting_width = int(IMAGE_CONFIG["SUPPORTING_WIDTH"])
    supporting_height = int(IMAGE_CONFIG["SUPPORTING_HEIGHT"])

    def flush_list() -> None:
        nonlocal list_tag
        if list_items:
            tag = list_tag or "ul"
            blocks.append(f"<{tag}>" + "".join(list_items) + f"</{tag}>")
            list_items.clear()
        list_tag = None

    def append_list_item(tag: str, value: str) -> None:
        nonlocal list_tag
        if list_tag and list_tag != tag:
            flush_list()
        list_tag = tag
        list_items.append(f"<li>{_inline_markdown(value)}</li>")

    lines = markdown.splitlines()

    def next_nonblank_continues_list(start: int) -> bool:
        for upcoming in lines[start:]:
            stripped = upcoming.strip()
            if not stripped:
                continue
            return _parse_list_item(stripped) is not None
        return False

    index = 0
    while index < len(lines):
        line = lines[index].strip()
        index += 1
        if not line:
            if list_items and next_nonblank_continues_list(index):
                continue
            flush_list()
            continue
        footnote_match = re.fullmatch(r"\[\^([A-Za-z0-9_-]+)\]:\s+(.+)", line)
        if footnote_match:
            flush_list()
            footnotes.append((footnote_match.group(1), footnote_match.group(2)))
            continue
        placeholder_match = re.fullmatch(r"\{(image_\d{3}\.jpg)\}", line)
        if placeholder_match and placeholder_match.group(1) in supporting_image_by_filename:
            flush_list()
            image = supporting_image_by_filename[placeholder_match.group(1)]
            filename = html.escape(image.filename)
            alt_text = html.escape(image.alt_text)
            blocks.append(
                '<figure class="supporting-figure">'
                f'<img class="supporting-image" src="{filename}" width="{supporting_width}" height="{supporting_height}" alt="{alt_text}">'
                "</figure>"
            )
            continue
        if callout_match := re.fullmatch(r":::callout(?:\s+(.+))?", line):
            flush_list()
            callout_lines: list[str] = []
            while index < len(lines):
                callout_line = lines[index].strip()
                index += 1
                if callout_line == ":::":
                    break
                callout_lines.append(callout_line)
            blocks.append(_render_callout(callout_match.group(1) or "", callout_lines))
            continue
        if line == "---":
            flush_list()
            blocks.append('<hr class="section-divider">')
            continue
        if line.startswith("### "):
            flush_list()
            blocks.append(f"<h4>{_inline_markdown(line[4:])}</h4>")
        elif line.startswith("## "):
            flush_list()
            blocks.append(f"<h3>{_inline_markdown(line[3:])}</h3>")
        elif line.startswith("# "):
            flush_list()
            blocks.append(f"<h2>{_inline_markdown(line[2:])}</h2>")
        elif line.startswith("> "):
            flush_list()
            blocks.append(f"<blockquote>{_inline_markdown(line[2:])}</blockquote>")
        elif parsed_list_item := _parse_list_item(line):
            append_list_item(*parsed_list_item)
        else:
            flush_list()
            blocks.append(f"<p>{_inline_markdown(line)}</p>")

    flush_list()
    if footnotes:
        blocks.append(_render_footnotes(footnotes))
    return "\n            ".join(blocks)


def _parse_list_item(line: str) -> tuple[str, str] | None:
    """Return ``(ul|ol, item text)`` when ``line`` is a supported list marker."""
    if line.startswith("- "):
        return "ul", line[2:]
    ordered_match = re.fullmatch(r"\d+\.\s+(.+)", line)
    if ordered_match:
        return "ol", ordered_match.group(1)
    return None


def _inline_markdown(value: str) -> str:
    escaped = html.escape(value)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"\*(.+?)\*", r"<em>\1</em>", escaped)
    escaped = re.sub(
        r"==(.+?)==",
        r'<mark class="semantic-highlight">\1</mark>',
        escaped,
    )
    escaped = re.sub(
        r"\[\^([A-Za-z0-9_-]+)\]",
        lambda match: _render_footnote_reference(match.group(1)),
        escaped,
    )
    return escaped


def _render_callout(attributes: str, lines: list[str]) -> str:
    callout_type = _callout_attribute(attributes, "type") or "note"
    callout_type = re.sub(r"[^a-z0-9_-]+", "-", callout_type.lower()).strip("-") or "note"
    title = _callout_attribute(attributes, "title")
    title_html = f"<h4>{_inline_markdown(title)}</h4>" if title else ""
    body_html = "".join(
        f"<p>{_inline_markdown(line)}</p>"
        for line in lines
        if line.strip()
    )
    return f'<aside class="callout callout-{html.escape(callout_type)}">{title_html}{body_html}</aside>'


def _callout_attribute(attributes: str, name: str) -> str:
    match = re.search(rf'{re.escape(name)}="([^"]*)"', attributes)
    if not match:
        return ""
    return match.group(1).strip()


def _render_footnote_reference(label: str) -> str:
    safe_label = _footnote_label(label)
    return f'<sup id="fnref-{safe_label}"><a href="#fn-{safe_label}">{html.escape(label)}</a></sup>'


def _render_footnotes(footnotes: list[tuple[str, str]]) -> str:
    items = "".join(
        f'<li id="fn-{_footnote_label(label)}">{_inline_markdown(text)} '
        f'<a href="#fnref-{_footnote_label(label)}" aria-label="Back to content">Back</a></li>'
        for label, text in footnotes
    )
    return f'<section class="footnotes"><h2>Footnotes</h2><ol>{items}</ol></section>'


def _footnote_label(label: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", label).strip("-") or "note"


def _article_tags(post: ExpandedPost) -> list[str]:
    tags: list[str] = []
    seen: set[str] = set()
    for item in post.tags:
        tag = str(item or "").strip()
        if not tag:
            continue
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        tags.append(tag)
    return tags


def _structured_data_scripts(post: ExpandedPost) -> str:
    scripts = [_json_ld_script(_blog_posting_schema(post))]
    faq_schema = _faq_page_schema(post)
    if faq_schema:
        scripts.append(_json_ld_script(faq_schema))
    return "\n".join(scripts)


def _blog_posting_schema(post: ExpandedPost) -> dict[str, object]:
    keywords = _article_tags(post)
    return {
        "@context": "https://schema.org",
        "@type": "BlogPosting",
        "headline": post.title,
        "description": post.seo_description or post.excerpt,
        "datePublished": post.date,
        "image": {
            "@type": "ImageObject",
            "url": _cover_image_url(post),
            "width": int(IMAGE_CONFIG["COVER_WIDTH"]),
            "height": int(IMAGE_CONFIG["COVER_HEIGHT"]),
        },
        "author": _article_author(),
        "publisher": _publisher_organization(),
        "mainEntityOfPage": {
            "@type": "WebPage",
            "@id": _article_url(post),
        },
        "keywords": keywords,
        "articleSection": post.category,
    }


def _article_author() -> dict[str, str]:
    return {
        "@type": "Organization",
        "name": "Entourage Life",
        "url": _site_url(),
    }


def _publisher_organization() -> dict[str, object]:
    return {
        "@type": "Organization",
        "name": "Entourage Life",
        "url": _site_url(),
        "logo": {
            "@type": "ImageObject",
            "url": _absolute_url("logo_transparent.png"),
        },
    }


def _faq_page_schema(post: ExpandedPost) -> dict[str, object] | None:
    questions = []
    for item in post.faq_items:
        question = str(item.get("question") or "").strip()
        answer = str(item.get("answer") or "").strip()
        if not question or not answer:
            continue
        questions.append(
            {
                "@type": "Question",
                "name": question,
                "acceptedAnswer": {
                    "@type": "Answer",
                    "text": answer,
                },
            }
        )
    if not questions:
        return None
    return {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": questions,
    }


def _json_ld_script(payload: dict[str, object]) -> str:
    json_text = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return f'    <script type="application/ld+json">\n{json_text}\n    </script>'


_MAX_SAFETY_NOTES = 2
_MAX_CITATION_SUGGESTIONS = 2


_PINTEREST_FIGURE_ANCHORS = (
    '<section class="content-note">',
    '<section class="reference-list">',
    '<section class="article-faq">',
    "</article>",
)


def infographic_canvas_size(metadata: dict[str, str] | None) -> tuple[int, int]:
    """Return the canvas that was rendered, or the rectangular default."""
    metadata = metadata or {}
    width = str(metadata.get("width") or "").strip()
    height = str(metadata.get("height") or "").strip()
    if width.isdigit() and height.isdigit():
        return int(width), int(height)
    rectangular = INFOGRAPHIC_IMAGE_CONFIG["rectangular"]
    return int(rectangular["WIDTH"]), int(rectangular["HEIGHT"])


def _pinterest_figure_html(*, alt: str, width: int, height: int) -> str:
    safe_alt = html.escape(alt.strip() or "Infographic")
    return (
        '<figure class="pinterest-infographic">'
        f'<img src="{PINTEREST_INFOGRAPHIC_FILENAME}" width="{width}" height="{height}" alt="{safe_alt}">'
        "</figure>"
    )


def _insert_pinterest_figure(html_text: str, *, alt: str, width: int, height: int) -> str:
    """Place the pin after the article body and before the content note."""
    if 'class="pinterest-infographic"' in html_text:
        return html_text
    figure = _pinterest_figure_html(alt=alt, width=width, height=height)
    for anchor in _PINTEREST_FIGURE_ANCHORS:
        index = html_text.find(anchor)
        if index == -1:
            continue
        return html_text[:index] + figure + "\n            " + html_text[index:]
    return html_text


def _render_safety_notes(safety_notes: list[str]) -> str:
    items = [str(item or "").strip() for item in safety_notes if str(item or "").strip()]
    if not items:
        return ""
    items = items[:_MAX_SAFETY_NOTES]
    list_items = "".join(f"<li>{html.escape(item)}</li>" for item in items)
    return (
        '<section class="content-note">'
        "<h2>Content note</h2>"
        "<ul>"
        f"{list_items}"
        "</ul>"
        "</section>"
    )


_APP_SECTION_BY_CATEGORY: dict[str, tuple[str, str]] = {
    "inner work": (
        "https://www.entourage-ai.life/emotional-healing.html",
        "Meditation for emotional healing",
    ),
    "meditation": ("https://www.entourage-ai.life/#meditate", "AI meditation in your own voice"),
    "discipline": ("https://www.entourage-ai.life/#habits", "Habit tracking in Entourage Life"),
    "habit": ("https://www.entourage-ai.life/#habits", "Habit tracking in Entourage Life"),
    "habits": ("https://www.entourage-ai.life/#habits", "Habit tracking in Entourage Life"),
    "productivity": ("https://www.entourage-ai.life/#habits", "Habit tracking in Entourage Life"),
    "finance": ("https://www.entourage-ai.life/#habits", "Habit tracking in Entourage Life"),
    "philosophy": ("https://www.entourage-ai.life/#journal", "Mood and emotion journaling"),
    "purpose": ("https://www.entourage-ai.life/#journal", "Mood and emotion journaling"),
    "stoicism": ("https://www.entourage-ai.life/#journal", "Mood and emotion journaling"),
    "relationships": ("https://www.entourage-ai.life/#journal", "Mood and emotion journaling"),
    "unknown": ("https://www.entourage-ai.life/#meditate", "AI meditation in your own voice"),
}

_CITATION_URL_RE = re.compile(
    r"^https://(?:doi\.org|dx\.doi\.org|pubmed\.ncbi\.nlm\.nih\.gov|openlibrary\.org)/\S+$"
)


def _render_faq_section(post: ExpandedPost) -> str:
    parts: list[str] = []
    for item in post.faq_items:
        question = str(item.get("question") or "").strip()
        answer = str(item.get("answer") or "").strip()
        if not question or not answer:
            continue
        parts.append(f"<dt>{html.escape(question)}</dt><dd>{html.escape(answer)}</dd>")
    if not parts:
        return ""
    return (
        '<section class="article-faq"><h2>Questions readers ask</h2><dl>'
        + "".join(parts)
        + "</dl></section>"
    )


def _render_app_section_link(post: ExpandedPost) -> str:
    key = str(post.category or "").strip().casefold()
    url, label = _APP_SECTION_BY_CATEGORY.get(
        key,
        _APP_SECTION_BY_CATEGORY["unknown"],
    )
    return (
        '<section class="app-feature-link"><h2>In the app</h2><p><a href="'
        + html.escape(url, quote=True)
        + '">'
        + html.escape(label)
        + "</a></p></section>"
    )


def _render_citation_suggestions(citation_suggestions: list[str]) -> str:
    items = [str(item or "").strip() for item in citation_suggestions if str(item or "").strip()]
    if not items:
        return ""
    rendered: list[str] = []
    for item in items[:_MAX_CITATION_SUGGESTIONS]:
        label, separator, url = item.partition(" | ")
        href = url.strip()
        if separator and _CITATION_URL_RE.match(href):
            rendered.append(
                f'<li><a href="{html.escape(href, quote=True)}">{html.escape(label.strip())}</a></li>'
            )
        elif separator:
            rendered.append(f"<li>{html.escape(label.strip())}</li>")
        else:
            rendered.append(f"<li>{html.escape(item)}</li>")
    return (
        '<section class="reference-list"><h2>References worth exploring</h2><ul>'
        + "".join(rendered)
        + "</ul></section>"
    )


_CONTENT_TOKEN_RE = re.compile(r"[a-z]+")
_RELATED_OVERLAP_MIN_SCORE = 4
_CONTENT_STOPWORDS = frozenset(
    {
        "about",
        "also",
        "and",
        "are",
        "been",
        "being",
        "but",
        "can",
        "for",
        "from",
        "had",
        "has",
        "have",
        "how",
        "into",
        "its",
        "just",
        "more",
        "most",
        "not",
        "only",
        "our",
        "over",
        "own",
        "same",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "these",
        "they",
        "this",
        "those",
        "through",
        "very",
        "was",
        "were",
        "what",
        "when",
        "where",
        "who",
        "why",
        "will",
        "with",
        "you",
        "your",
    }
)


def _normalize_tag_set(tags: object) -> set[str]:
    if not isinstance(tags, list):
        return set()
    normalized: set[str] = set()
    for item in tags:
        tag = str(item or "").strip().casefold()
        if tag:
            normalized.add(tag)
    return normalized


def _content_tokens(text: object) -> set[str]:
    """Content words from a title or excerpt, with a light plural fold."""
    tokens: set[str] = set()
    for raw in _CONTENT_TOKEN_RE.findall(str(text or "").casefold()):
        if len(raw) < 3 or raw in _CONTENT_STOPWORDS:
            continue
        if len(raw) > 4 and raw.endswith("s") and not raw.endswith("ss"):
            raw = raw[:-1]
        if len(raw) < 3 or raw in _CONTENT_STOPWORDS:
            continue
        tokens.add(raw)
    return tokens


def _title_excerpt_overlap_score(
    current_title: set[str],
    current_excerpt: set[str],
    entry_title: set[str],
    entry_excerpt: set[str],
) -> int:
    """Score shared meaning. Title words count double.

    A score of 4 is two shared title words, four shared excerpt words, or one
    shared title word plus two shared excerpt words.
    """
    shared_title = current_title & entry_title
    shared_text = (current_title | current_excerpt) & (entry_title | entry_excerpt)
    return (2 * len(shared_title)) + len(shared_text - shared_title)


def _older_post_key(entry: dict[str, object]) -> tuple[bool, str, str]:
    date = str(entry.get("date") or "")
    title = str(entry.get("title") or "").casefold()
    return (not date, date, title)


def _select_related_posts(
    post: ExpandedPost,
    posts_feed: list[dict[str, object]] | None,
    *,
    pinned_slugs: list[str] | None = None,
    limit: int = 4,
    minimum: int = 2,
) -> list[dict[str, object]]:
    """Pick related posts from the blog feed.

    Slots fill in order: pinned slugs, title/excerpt word overlap, then same
    category (shared tags before older date), then the oldest remaining posts.
    Fallbacks stop at `minimum`.
    """
    if not posts_feed or limit <= 0:
        return []

    floor = min(limit, max(minimum, 0))
    current_slug = str(post.slug or "").strip().casefold()
    current_category = str(post.category or "").strip().casefold()
    current_tags = _normalize_tag_set(post.tags)
    current_title_tokens = _content_tokens(post.title)
    current_excerpt_tokens = _content_tokens(post.excerpt)

    by_slug: dict[str, dict[str, object]] = {}
    for entry in posts_feed:
        slug = str(entry.get("slug") or "").strip()
        slug_key = slug.casefold()
        if not slug_key or slug_key == current_slug or slug_key in by_slug:
            continue
        by_slug[slug_key] = dict(entry)

    selected: list[dict[str, object]] = []
    seen: set[str] = set()

    def add(entry: dict[str, object]) -> None:
        slug_key = str(entry.get("slug") or "").strip().casefold()
        if not slug_key or slug_key in seen:
            return
        selected.append(entry)
        seen.add(slug_key)

    for slug in pinned_slugs or []:
        if len(selected) >= limit:
            break
        entry = by_slug.get(str(slug or "").strip().casefold())
        if entry is not None:
            add(entry)

    ranked: list[tuple[tuple[int, int, int, str, str], dict[str, object]]] = []
    for slug_key, entry in by_slug.items():
        if slug_key in seen:
            continue
        score = _title_excerpt_overlap_score(
            current_title_tokens,
            current_excerpt_tokens,
            _content_tokens(entry.get("title")),
            _content_tokens(entry.get("excerpt")),
        )
        if score < _RELATED_OVERLAP_MIN_SCORE:
            continue
        entry_category = str(entry.get("category") or "").strip().casefold()
        category_match = bool(current_category and entry_category == current_category)
        shared_tag_count = len(current_tags & _normalize_tag_set(entry.get("tags")))
        title = str(entry.get("title") or "Untitled Post")
        date = str(entry.get("date") or "")
        ranked.append(
            (
                (score, int(category_match), shared_tag_count, date, title.casefold()),
                entry,
            )
        )

    ranked.sort(key=lambda item: item[0], reverse=True)
    for _, entry in ranked:
        if len(selected) >= limit:
            break
        add(entry)

    if len(selected) < floor and current_category:
        category_matches = [
            entry
            for slug_key, entry in by_slug.items()
            if slug_key not in seen
            and str(entry.get("category") or "").strip().casefold() == current_category
        ]
        def category_fallback_key(entry: dict[str, object]) -> tuple[int, bool, str, str]:
            shared_tag_count = len(current_tags & _normalize_tag_set(entry.get("tags")))
            date = str(entry.get("date") or "")
            title = str(entry.get("title") or "").casefold()
            return (-shared_tag_count, not date, date, title)

        category_matches.sort(key=category_fallback_key)
        for entry in category_matches:
            if len(selected) >= floor:
                break
            add(entry)

    if len(selected) < floor:
        remaining = [entry for slug_key, entry in by_slug.items() if slug_key not in seen]
        remaining.sort(key=_older_post_key)
        for entry in remaining:
            if len(selected) >= floor:
                break
            add(entry)

    return selected


def _related_post_href(entry: dict[str, object]) -> str:
    slug = str(entry.get("slug") or "").strip()
    content_path = str(entry.get("contentPath") or f"blog/{slug}/index.html").strip()
    if content_path.startswith("blog/"):
        content_path = content_path[len("blog/") :]
    return f"../{content_path}"


def _render_related_posts(
    post: ExpandedPost,
    posts_feed: list[dict[str, object]] | None,
    *,
    pinned_slugs: list[str] | None = None,
) -> str:
    related = _select_related_posts(post, posts_feed, pinned_slugs=pinned_slugs)
    if not related:
        return """
        <section class="related-posts">
            <h2>Related reflections</h2>
            <p>No related reflections yet.</p>
        </section>"""

    items = "".join(
        f'<li><a href="{html.escape(_related_post_href(entry))}">'
        f'{html.escape(str(entry.get("title") or "Untitled Post"))}</a></li>'
        for entry in related
    )
    return f"""
        <section class="related-posts">
            <h2>Related reflections</h2>
            <ul class="related-posts-list">
                {items}
            </ul>
        </section>"""


def _render_growth_sections(
    post: ExpandedPost,
    *,
    posts_feed: list[dict[str, object]] | None = None,
    pinned_slugs: list[str] | None = None,
) -> str:
    title = html.escape(post.title)
    slug = html.escape(post.slug)
    subject = quote(post.title)
    article_url = _article_url(post)
    article_path = quote(article_url, safe=":/")
    share_url_attr = html.escape(article_url, quote=True)
    # WhatsApp expects a single pre-composed message (title + link) as `text`.
    whatsapp_text = quote(f"{post.title} {article_url}")
    related_posts = _render_related_posts(post, posts_feed, pinned_slugs=pinned_slugs)
    return f"""
        <section class="subscribe-cta">
            <h2>Get the weekly highlight</h2>
            <p>Get one weekly highlight, no spam. We send the strongest reflection from the Entourage Life blog each week.</p>
            <form data-blog-api-placeholder="subscribe" action="#" method="post">
                <label for="subscriber-email">Email address</label>
                <input id="subscriber-email" name="email" type="email" placeholder="you@example.com" autocomplete="email" required>
                <button type="submit">Subscribe</button>
            </form>
            <p id="subscribeStatus" class="subscribe-status" role="status" aria-live="polite" hidden></p>
        </section>
        <section id="comments" class="comments-section" data-blog-api-placeholder="comments" data-post-slug="{slug}">
            <h2>Join the conversation</h2>
            <p>What did this bring up for you? Share a moderated reflection with the Entourage Life community.</p>
            <div id="commentsAuthState" class="comments-auth-state blog-auth-state"></div>
            <form id="commentComposer" class="comment-composer" hidden>
                <textarea name="body" maxlength="2000" required placeholder="Share your reflection..."></textarea>
                <button type="submit">Post comment</button>
            </form>
            <div id="commentsList" class="comments-list" aria-live="polite"></div>
            <p id="commentStatus" class="comment-status" role="status" aria-live="polite" hidden></p>
        </section>
        {related_posts}
        <section class="share-actions">
            <div class="share-copy-row">
                <h2>Share this post</h2>
                <button type="button" class="copy-link-button" data-copy-link="{share_url_attr}" onclick="var b=this;var t=b.textContent;navigator.clipboard.writeText(b.dataset.copyLink).then(function(){{b.textContent='Link copied!';setTimeout(function(){{b.textContent=t;}},2000);}});">Copy link</button>
            </div>
            <div class="share-links">
                <a href="https://www.facebook.com/sharer/sharer.php?u={article_path}">Share on Facebook</a>
                <a href="https://www.linkedin.com/sharing/share-offsite/?url={article_path}">Share on LinkedIn</a>
                <a href="https://twitter.com/intent/tweet?text={subject}&url={article_path}">Share on X</a>
                <a href="https://api.whatsapp.com/send?text={whatsapp_text}" target="_blank" rel="noopener">Share on WhatsApp</a>
                <a href="fb-messenger://share/?link={article_path}">Share on Messenger</a>
                <a href="https://www.reddit.com/submit?url={article_path}&title={subject}" target="_blank" rel="noopener">Share on Reddit</a>
            </div>
        </section>
    """


def _render_article_script(post: ExpandedPost) -> str:
    slug_js = json.dumps(post.slug)
    return f"""    <script src="../blog-client.js"></script>
    <script>
        BlogClient.wireSubscribeForm();
        BlogClient.renderAuthBanner(document.getElementById('commentsAuthState'));
        BlogClient.renderCommentsSection({{
            postSlug: {slug_js},
            rootEl: document.getElementById('comments')
        }});
    </script>"""


def _blog_api_base_url() -> str:
    configured = str(BLOG_API_CONFIG.get("API_BASE_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    return _DEFAULT_BLOG_API_BASE_URL


def _site_url() -> str:
    return str(BLOG_STORAGE_CONFIG.get("SITE_URL") or "https://www.entourage-ai.life").rstrip("/") + "/"


def _absolute_url(path: str) -> str:
    return urljoin(_site_url(), path.lstrip("/"))


def _article_url(post: ExpandedPost) -> str:
    return _absolute_url(f"blog/{post.slug}/index.html")


def _cover_image_url(post: ExpandedPost) -> str:
    return _absolute_url(f"blog/{post.slug}/{COVER_IMAGE_FILENAME}")


def _rss_feed_url() -> str:
    return _absolute_url(str(BLOG_STORAGE_CONFIG.get("RSS_KEY") or "blog/rss.xml"))


def _first_response_item(response: object) -> object | None:
    data = getattr(response, "data", None)
    if not data:
        return None
    try:
        return data[0]
    except (IndexError, TypeError):
        return None


def _format_image_provider_exception(exc: BaseException) -> str:
    """Flatten provider exception fields that CloudWatch otherwise never prints."""
    details = [f"type={type(exc).__name__}"]
    message = str(exc).strip()
    if message:
        details.append(f"message={_truncate_log_detail(message)}")
    for attr in ("status_code", "code", "request_id", "param"):
        value = getattr(exc, attr, None)
        if value not in (None, ""):
            details.append(f"{attr}={value}")
    body = getattr(exc, "body", None)
    if body is not None:
        details.append(f"body={_truncate_log_detail(repr(body))}")
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if status_code is not None:
        details.append(f"response_status={status_code}")
    response_text = getattr(response, "text", None)
    if response_text:
        details.append(f"response_text={_truncate_log_detail(str(response_text))}")
    return " ".join(details)


def _response_item_fields(data_item: object | None) -> str:
    if data_item is None:
        return "none"
    try:
        names = vars(data_item)
    except TypeError:
        names = {}
    fields = sorted(name for name in names if not name.startswith("_"))
    if not fields:
        fields = sorted(
            name for name in ("b64_json", "url") if getattr(data_item, name, None) not in (None, "")
        )
    return ",".join(fields) or type(data_item).__name__


def _truncate_log_detail(value: str, limit: int = 1000) -> str:
    text = " ".join(value.split())
    if len(text) <= limit:
        return text
    return f"{text[:limit]}..."


def _image_bytes_from_b64(data_item: object | None) -> bytes:
    encoded = str(getattr(data_item, "b64_json", "") or "").strip()
    if not encoded:
        return b""
    try:
        return base64.b64decode(encoded)
    except Exception as exc:
        logger.warning("Together image b64_json decode failed: %s", exc)
        return b""


def _default_image_bytes() -> bytes:
    padded = _PLACEHOLDER_JPEG_BASE64 + "=" * (-len(_PLACEHOLDER_JPEG_BASE64) % 4)
    try:
        return base64.b64decode(padded)
    except Exception:
        # Minimal JPEG SOI/EOI bytes keep the pipeline moving if the embedded
        # placeholder is ever malformed.
        return b"\xff\xd8\xff\xd9"


def _validate_slug(slug: str) -> str:
    safe_slug = slugify(slug)
    if safe_slug != slug:
        raise LocalArtifactError(f"Invalid post slug: {slug}")
    return safe_slug


def _validate_supporting_image_filename(filename: str) -> str:
    safe_filename = filename.strip()
    if not re.fullmatch(r"image_\d{3}\.jpg", safe_filename):
        raise LocalArtifactError(f"Invalid supporting image filename: {filename}")
    return safe_filename


def _validate_jpeg(image_bytes: bytes) -> None:
    if not image_bytes.startswith(b"\xff\xd8"):
        raise LocalArtifactError("Image provider did not return JPEG bytes.")


def _coerce_jpeg(image_bytes: bytes) -> bytes:
    """Accept JPEG bytes, or convert a PNG response into JPEG."""
    if image_bytes.startswith(b"\xff\xd8"):
        return image_bytes
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return _png_bytes_to_jpeg(image_bytes)
    raise LocalArtifactError("Infographic provider did not return JPEG or PNG bytes.")


def _png_bytes_to_jpeg(image_bytes: bytes) -> bytes:
    import io

    from PIL import Image

    with Image.open(io.BytesIO(image_bytes)) as image:
        rgb = image.convert("RGB")
        buffer = io.BytesIO()
        rgb.save(buffer, format="JPEG", quality=90)
        return buffer.getvalue()


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _write_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
