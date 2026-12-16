"""S3 storage adapter for the main blog publishing flow.

Only main-flow publisher code should receive this store. Subagents should receive
local-only tools and pass local artifact descriptors back to the main flow.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from urllib.parse import urljoin
from xml.sax.saxutils import escape
from typing import Any, Iterable

from blog_manager.config import BLOG_STORAGE_CONFIG, get_aws_client_kwargs
from blog_manager.constants import (
    IDEA_MARKDOWN_CONTENT_TYPE,
    POST_HTML_CONTENT_TYPE,
    POSTS_JSON_CONTENT_TYPE,
    ROBOTS_TXT_CONTENT_TYPE,
    RSS_XML_CONTENT_TYPE,
    SITEMAP_XML_CONTENT_TYPE,
    migrate_blog_category,
)
from blog_manager.schemas import BlogIdea, FeedEntry, LocalArtifact
from blog_manager.services.idea_parser import (
    is_idea_key,
    mark_idea_processed,
    parse_idea_markdown,
)


logger = logging.getLogger(__name__)

_BLOG_POSTS_START = "<!-- blog-posts:start -->"
_BLOG_POSTS_END = "<!-- blog-posts:end -->"
_BLOG_SCHEMA_START = "<!-- blog-schema:start -->"
_BLOG_SCHEMA_END = "<!-- blog-schema:end -->"
_SHORT_LIVED_CACHE_CONTROL = "max-age=300"
_LONG_LIVED_IMAGE_CACHE_CONTROL = "public, max-age=31536000"
_FEED_CACHE_CONTROL = "max-age=0, must-revalidate"


class BlogStoreError(RuntimeError):
    """Raised when S3 blog storage cannot complete an operation."""


class S3BlogStore:
    """Read and publish blog assets in the configured S3 bucket."""

    def __init__(self, client: Any | None = None, config: dict[str, Any] | None = None):
        self.config = config or BLOG_STORAGE_CONFIG
        self.bucket = self.config.get("S3_BUCKET", "")
        self.ideas_prefix = self.config["IDEAS_PREFIX"]
        self.feed_key = self.config["FEED_KEY"]
        self.posts_prefix = self.config["POSTS_PREFIX"]
        self.client = client or self._create_s3_client()

    def list_idea_keys(self, *, max_items: int | None = None) -> list[str]:
        """List S3 idea keys matching `idea_<integer>.md`."""
        self._require_bucket()
        keys: list[str] = []

        paginator = self.client.get_paginator("list_objects_v2")
        pages = paginator.paginate(Bucket=self.bucket, Prefix=self.ideas_prefix)
        for page in pages:
            for item in page.get("Contents", []):
                key = item.get("Key", "")
                if not is_idea_key(key):
                    continue
                keys.append(key)
                if max_items and len(keys) >= max_items:
                    return sorted(keys)

        return sorted(keys)

    def read_text(self, key: str) -> str:
        """Read a UTF-8 S3 object as text."""
        self._require_bucket()
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        body = response["Body"].read()
        return body.decode("utf-8")

    def read_idea(self, key: str) -> BlogIdea:
        """Read and parse an idea Markdown object."""
        return parse_idea_markdown(key, self.read_text(key))

    def list_unprocessed_ideas(self, *, max_items: int | None = None) -> list[BlogIdea]:
        """Return unprocessed idea documents in key order."""
        ideas: list[BlogIdea] = []
        for key in self.list_idea_keys():
            idea = self.read_idea(key)
            if idea.processed:
                continue
            ideas.append(idea)
            if max_items and len(ideas) >= max_items:
                break
        return ideas

    def read_posts_feed(self) -> list[dict[str, Any]]:
        """Read `blog/posts.json`; return an empty feed if the object is absent."""
        try:
            raw_feed = self.read_text(self.feed_key)
        except Exception as exc:
            if _is_s3_not_found(exc):
                return []
            raise

        if not raw_feed.strip():
            return []

        parsed = json.loads(raw_feed)
        if not isinstance(parsed, list):
            raise BlogStoreError("Blog posts feed must be a JSON array.")
        return [_with_canonical_category(dict(item)) for item in parsed if isinstance(item, dict)]

    def append_feed_entry(self, entry: FeedEntry | dict[str, Any]) -> list[dict[str, Any]]:
        """Append one metadata entry to `posts.json`, deduping by slug."""
        entry_dict = entry.to_dict() if isinstance(entry, FeedEntry) else dict(entry)
        slug = entry_dict.get("slug")
        if not slug:
            raise BlogStoreError("Feed entry requires a slug.")

        feed = self.read_posts_feed()
        without_slug = [item for item in feed if item.get("slug") != slug]
        updated_feed = _sort_feed([entry_dict, *without_slug])
        self.write_posts_feed(updated_feed)
        return updated_feed

    def write_posts_feed(self, entries: Iterable[dict[str, Any]]) -> None:
        """Upload the normalized `blog/posts.json` feed."""
        normalized = _sort_feed([_with_canonical_category(dict(item)) for item in entries])
        payload = json.dumps(normalized, indent=2, ensure_ascii=False) + "\n"
        self.put_text(
            self.feed_key,
            payload,
            content_type=POSTS_JSON_CONTENT_TYPE,
            cache_control=_FEED_CACHE_CONTROL,
        )
        self.write_rss_feed(normalized)
        self.write_sitemap(normalized)
        self.write_robots_txt()
        self.write_weekly_highlight(normalized)
        self.write_blog_index(normalized)
        self.write_llms_txt(normalized)

    def write_rss_feed(self, entries: Iterable[dict[str, Any]]) -> None:
        """Upload RSS XML derived from normalized `blog/posts.json` metadata."""
        normalized = _sort_feed([dict(item) for item in entries])
        payload = _render_rss_feed(normalized, self.config)
        self.put_text(self.config["RSS_KEY"], payload, content_type=RSS_XML_CONTENT_TYPE)

    def write_sitemap(self, entries: Iterable[dict[str, Any]]) -> None:
        """Upload root sitemap XML from configured public pages and blog feed entries."""
        normalized = _sort_feed([dict(item) for item in entries])
        payload = _render_sitemap(normalized, self.config)
        self.put_text(
            self.config["SITEMAP_KEY"],
            payload,
            content_type=SITEMAP_XML_CONTENT_TYPE,
            cache_control=_SHORT_LIVED_CACHE_CONTROL,
        )

    def write_robots_txt(self) -> None:
        """Upload root robots.txt pointing crawlers at the generated sitemap."""
        payload = _render_robots_txt(self.config)
        self.put_text(self.config["ROBOTS_KEY"], payload, content_type=ROBOTS_TXT_CONTENT_TYPE)

    def write_blog_index(self, entries: Iterable[dict[str, Any]]) -> None:
        """Replace the crawlable post list inside `blogs.html` and upload it."""
        key = str(self.config.get("BLOG_INDEX_KEY") or "blogs.html").lstrip("/")
        try:
            current_html = self.read_text(key)
        except Exception as exc:
            if _is_s3_not_found(exc) or isinstance(exc, KeyError):
                logger.warning("Blog index %s is missing; skipping crawlable link rewrite.", key)
                return
            raise

        updated_html = _replace_blog_index_links(
            current_html,
            _sort_feed([dict(item) for item in entries]),
            site_url=_site_url(self.config),
        )
        if updated_html is None:
            logger.warning("Blog index %s has no blog-posts markers; skipping crawlable link rewrite.", key)
            return
        self.put_text(
            key,
            updated_html,
            content_type=POST_HTML_CONTENT_TYPE,
            cache_control=_FEED_CACHE_CONTROL,
        )

    def write_llms_txt(self, entries: Iterable[dict[str, Any]]) -> None:
        """Replace the blog list inside llms.txt. Missing file or markers are non-fatal."""
        key = str(self.config.get("LLMS_KEY") or "llms.txt").lstrip("/")
        try:
            current = self.read_text(key)
        except Exception as exc:
            if _is_s3_not_found(exc) or isinstance(exc, KeyError):
                logger.warning("llms.txt %s is missing; skipping blog-list rewrite.", key)
                return
            raise
        normalized = _sort_feed([dict(item) for item in entries])
        limit = int(self.config.get("LLMS_MAX_POSTS") or 50)
        updated = _replace_marked_block(
            current,
            _BLOG_POSTS_START,
            _BLOG_POSTS_END,
            _render_llms_blog_block(normalized[:limit], self.config),
        )
        if updated is None:
            logger.warning("llms.txt %s has no blog-posts markers; skipping blog-list rewrite.", key)
            return
        self.put_text(
            key,
            updated,
            content_type="text/plain; charset=utf-8",
            cache_control=_SHORT_LIVED_CACHE_CONTROL,
        )

    def write_weekly_highlight(self, entries: Iterable[dict[str, Any]]) -> None:
        """Upload the deterministic weekly highlight artifact for email digests."""
        normalized = _sort_feed([dict(item) for item in entries])
        if not normalized:
            return
        payload = json.dumps(_weekly_highlight(normalized[0], self.config), indent=2, ensure_ascii=False) + "\n"
        self.put_text(
            self.config["WEEKLY_HIGHLIGHT_KEY"],
            payload,
            content_type=POSTS_JSON_CONTENT_TYPE,
        )

    def upload_local_artifact(self, artifact: LocalArtifact | dict[str, Any]) -> None:
        """Upload a local file prepared by the main flow to its S3 key."""
        data = artifact if isinstance(artifact, dict) else artifact.__dict__
        local_path = Path(data["local_path"])
        if not local_path.is_file():
            raise BlogStoreError(f"Local artifact does not exist: {local_path}")

        relative_key = str(data["relative_key"]).lstrip("/")
        content_type = data["content_type"]
        self._require_bucket()
        params: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": relative_key,
            "ContentType": content_type,
        }
        cache_control = _artifact_cache_control(content_type)
        if cache_control:
            params["CacheControl"] = cache_control
        with local_path.open("rb") as file_obj:
            params["Body"] = file_obj
            self.client.put_object(**params)

    def mark_idea_processed(self, idea: BlogIdea, *, slug: str, post_key: str) -> None:
        """Flip the original S3 idea file to processed after publication succeeds."""
        updated_markdown = mark_idea_processed(idea.raw_text, slug=slug, post_key=post_key)
        self.overwrite_source_idea(idea.key, updated_markdown)

    def overwrite_source_idea(self, key: str, markdown: str) -> None:
        """Overwrite the original S3 idea object with updated Markdown."""
        self.put_text(
            key,
            markdown,
            content_type=IDEA_MARKDOWN_CONTENT_TYPE,
        )

    def put_text(
        self,
        key: str,
        text: str,
        *,
        content_type: str,
        cache_control: str | None = None,
    ) -> None:
        """Upload a UTF-8 text object to S3."""
        self._require_bucket()
        params: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": key,
            "Body": text.encode("utf-8"),
            "ContentType": content_type,
        }
        if cache_control:
            params["CacheControl"] = cache_control
        self.client.put_object(**params)

    def _require_bucket(self) -> None:
        if not self.bucket:
            raise BlogStoreError("BLOG_S3_BUCKET is required for S3 blog storage.")

    @staticmethod
    def _create_s3_client() -> Any:
        try:
            import boto3  # type: ignore[import-not-found]
        except ImportError as exc:
            raise BlogStoreError("boto3 is required for S3 blog storage.") from exc

        return boto3.client("s3", **get_aws_client_kwargs())


def _artifact_cache_control(content_type: str) -> str | None:
    """Return cache policy for published post HTML and images.

    HTML stays short so article edits show up quickly. Images use a one-year
    public cache because their keys are stable filenames under the post slug.
    Other artifact types are left unset.
    """
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type in {"text/html", "text/markdown"}:
        return _SHORT_LIVED_CACHE_CONTROL
    if media_type.startswith("image/"):
        return _LONG_LIVED_IMAGE_CACHE_CONTROL
    return None


def _replace_blog_index_links(html: str, entries: list[dict[str, Any]], *, site_url: str) -> str | None:
    """Return HTML with the crawlable links and article schema replaced.

    Link markers are required. Schema markers are updated when present so an
    older index still receives the crawlable list.
    """
    updated = _replace_marked_block(html, _BLOG_POSTS_START, _BLOG_POSTS_END, _render_blog_index_links(entries))
    if updated is None:
        return None
    with_schema = _replace_marked_block(
        updated,
        _BLOG_SCHEMA_START,
        _BLOG_SCHEMA_END,
        _render_blog_schema_block(entries, site_url),
    )
    return with_schema if with_schema is not None else updated


def _replace_marked_block(html: str, start_marker: str, end_marker: str, replacement: str) -> str | None:
    start = html.find(start_marker)
    end = html.find(end_marker)
    if start < 0 or end < 0 or end < start:
        return None
    return f"{html[: start + len(start_marker)]}{replacement}{html[end:]}"


def _render_blog_schema_block(entries: list[dict[str, Any]], site_url: str) -> str:
    payload = _blog_index_schema(entries, site_url)
    json_text = json.dumps(payload, ensure_ascii=False, indent=2).replace("<", "\\u003c")
    return (
        '\n    <script type="application/ld+json" id="blog-article-schema">\n'
        f"{json_text}\n"
        "    </script>\n    "
    )


def _blog_index_schema(entries: list[dict[str, Any]], site_url: str) -> list[dict[str, Any]]:
    """Return one self-contained BlogPosting per post.

    Google's Rich Results Test only reports Article, NewsArticle, or BlogPosting.
    A Blog or Organization object on the index is ignored, which shows up as
    "No items detected".
    """
    origin = site_url if site_url.endswith("/") else f"{site_url}/"
    postings: list[dict[str, Any]] = []
    for entry in entries:
        posting = _blog_posting_from_entry(entry, origin)
        if posting is None:
            continue
        postings.append({"@context": "https://schema.org", **posting})
    return postings


def _blog_posting_from_entry(entry: dict[str, Any], site_url: str) -> dict[str, Any] | None:
    slug = str(entry.get("slug") or "").strip()
    if not slug:
        return None
    content_path = str(entry.get("contentPath") or f"blog/{slug}/index.html").strip()
    url = _absolute_url(content_path, site_url)
    title = str(entry.get("title") or "Untitled Post").strip() or "Untitled Post"
    posting: dict[str, Any] = {
        "@type": "BlogPosting",
        "@id": f"{url}#article",
        "headline": title,
        "url": url,
        "mainEntityOfPage": url,
        "author": {
            "@type": "Organization",
            "name": "Entourage Life",
            "url": site_url,
        },
        "publisher": {
            "@type": "Organization",
            "name": "Entourage Life",
            "url": site_url,
            "logo": {
                "@type": "ImageObject",
                "url": _absolute_url("logo_transparent.png", site_url),
            },
        },
    }
    date = str(entry.get("date") or "").strip()
    if date:
        posting["datePublished"] = date
    excerpt = str(entry.get("excerpt") or "").strip()
    if excerpt:
        posting["description"] = excerpt
    cover = str(entry.get("coverImage") or "").strip()
    if cover:
        posting["image"] = _absolute_url(cover, site_url)
    category = str(entry.get("category") or "").strip()
    if category and category.casefold() != "unknown":
        posting["articleSection"] = category
    return posting


def _render_blog_index_links(entries: list[dict[str, Any]]) -> str:
    items: list[str] = []
    for entry in entries:
        slug = str(entry.get("slug") or "").strip()
        if not slug:
            continue
        title = str(entry.get("title") or "Untitled Post")
        href = f"blog/{slug}/index.html"
        items.append(f'    <li><a href="{escape(href)}">{escape(title)}</a></li>')
    body = "\n".join(items)
    return f"\n  <ul>\n{body}\n  </ul>\n  "


def _md_link_text(value: str) -> str:
    return value.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _render_llms_blog_block(entries: list[dict[str, Any]], config: dict[str, Any]) -> str:
    site_url = _site_url(config)
    lines: list[str] = []
    for entry in entries:
        slug = str(entry.get("slug") or "").strip()
        if not slug:
            continue
        title = _md_link_text(str(entry.get("title") or "Untitled Post"))
        excerpt = " ".join(str(entry.get("excerpt") or "").split())
        html_path = str(entry.get("contentPath") or f"blog/{slug}/index.html")
        html_url = _absolute_url(html_path, site_url)
        markdown_path = str(entry.get("markdownPath") or "").strip()
        if markdown_path:
            markdown_url = _absolute_url(markdown_path, site_url)
            lines.append(f"- [{title}]({markdown_url}) ([HTML]({html_url})): {excerpt}")
        else:
            lines.append(f"- [{title}]({html_url}): {excerpt}")
    if not lines:
        return "\n"
    return "\n" + "\n".join(lines) + "\n"


def _sort_feed(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(entries, key=lambda item: str(item.get("date") or ""), reverse=True)


def _render_rss_feed(entries: list[dict[str, Any]], config: dict[str, Any]) -> str:
    site_url = _site_url(config)
    max_entries = int(config.get("RSS_MAX_ENTRIES") or 20)
    items = "\n".join(_rss_item(entry, site_url) for entry in entries[:max_entries])
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>{escape(str(config.get("RSS_TITLE") or "ENTOURAGE Blog"))}</title>
    <link>{escape(_absolute_url("blogs.html", site_url))}</link>
    <description>{escape(str(config.get("RSS_DESCRIPTION") or ""))}</description>
    <language>{escape(str(config.get("RSS_LANGUAGE") or "en"))}</language>
{items}
  </channel>
</rss>
"""


def _render_sitemap(entries: list[dict[str, Any]], config: dict[str, Any]) -> str:
    site_url = _site_url(config)
    urls: list[tuple[str, str]] = []

    for path in config.get("STATIC_SITEMAP_PATHS") or []:
        static_path = str(path or "").strip()
        urls.append((_absolute_url(static_path, site_url), ""))

    for entry in entries:
        content_path = str(entry.get("contentPath") or "").strip()
        if not content_path:
            slug = str(entry.get("slug") or "").strip()
            if not slug:
                continue
            content_path = f"blog/{slug}/index.html"
        urls.append((_absolute_url(content_path, site_url), str(entry.get("date") or "").strip()))

    seen: set[str] = set()
    sitemap_items: list[str] = []
    for url, lastmod in urls:
        if url in seen:
            continue
        seen.add(url)
        lastmod_line = f"\n    <lastmod>{escape(lastmod)}</lastmod>" if lastmod else ""
        sitemap_items.append(f"  <url>\n    <loc>{escape(url)}</loc>{lastmod_line}\n  </url>")

    body = "\n".join(sitemap_items)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
{body}
</urlset>
"""


def _render_robots_txt(config: dict[str, Any]) -> str:
    sitemap_url = _absolute_url(str(config.get("SITEMAP_KEY") or "sitemap.xml"), _site_url(config))
    return f"""User-agent: *
Allow: /

Sitemap: {sitemap_url}
"""


def _with_canonical_category(entry: dict[str, Any]) -> dict[str, Any]:
    if "category" in entry:
        entry["category"] = migrate_blog_category(entry.get("category"))
    return entry


def _rss_item(entry: dict[str, Any], site_url: str) -> str:
    url = _absolute_url(str(entry.get("contentPath") or f"blog/{entry.get('slug')}/index.html"), site_url)
    category = str(entry.get("category") or "Unknown")
    return f"""    <item>
      <title>{escape(str(entry.get("title") or "Untitled Post"))}</title>
      <link>{escape(url)}</link>
      <guid>{escape(url)}</guid>
      <description>{escape(str(entry.get("excerpt") or ""))}</description>
      <pubDate>{escape(str(entry.get("date") or ""))}</pubDate>
      <category>{escape(category)}</category>
    </item>"""


def _weekly_highlight(entry: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    date = str(entry.get("date") or "").strip()
    selected_at = f"{date}T00:00:00Z" if date else ""
    return {
        "slug": str(entry.get("slug") or ""),
        "title": str(entry.get("title") or "Untitled Post"),
        "excerpt": str(entry.get("excerpt") or ""),
        "url": _absolute_url(str(entry.get("contentPath") or f"blog/{entry.get('slug')}/index.html"), _site_url(config)),
        "category": str(entry.get("category") or "Unknown"),
        "tags": list(entry.get("tags") or []),
        "selected_at": selected_at,
    }


def _site_url(config: dict[str, Any]) -> str:
    return str(config.get("SITE_URL") or "https://www.entourage-ai.life").rstrip("/") + "/"


def _absolute_url(path: str, site_url: str) -> str:
    return urljoin(site_url, path.lstrip("/"))


def _is_s3_not_found(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    error = response.get("Error", {})
    code = str(error.get("Code", ""))
    return code in {"NoSuchKey", "404", "NotFound"}
