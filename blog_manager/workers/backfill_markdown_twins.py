"""Write blog/<slug>/index.md for feed entries that do not yet have markdownPath.

Does not call an LLM. Does not upload unless invoked without --dry-run.
"""

from __future__ import annotations

import argparse
import logging

from blog_manager.constants import POST_MARKDOWN_CONTENT_TYPE
from blog_manager.services.local_artifact_service import render_backfill_markdown
from blog_manager.services.s3_blog_store import S3BlogStore

logger = logging.getLogger(__name__)
_MARKDOWN_CACHE_CONTROL = "max-age=300"


def backfill_markdown_twins(
    store: S3BlogStore,
    *,
    dry_run: bool = False,
    force: bool = False,
    rewrite_llms: bool = False,
) -> list[str]:
    """Return one status line per slug. Upload only when dry_run is false."""
    feed = store.read_posts_feed()
    lines: list[str] = []
    changed = False
    for entry in feed:
        slug = str(entry.get("slug") or "").strip()
        if not slug:
            continue
        has_path = bool(str(entry.get("markdownPath") or "").strip())
        if has_path and not force:
            lines.append(f"skip {slug}")
            continue
        html_key = str(entry.get("contentPath") or f"blog/{slug}/index.html")
        article_html = store.read_text(html_key)
        markdown = render_backfill_markdown(entry, article_html)
        markdown_key = f"blog/{slug}/index.md"
        if dry_run:
            lines.append(f"dry-run {slug}")
            continue
        store.put_text(
            markdown_key,
            markdown,
            content_type=POST_MARKDOWN_CONTENT_TYPE,
            cache_control=_MARKDOWN_CACHE_CONTROL,
        )
        entry["markdownPath"] = markdown_key
        changed = True
        lines.append(f"write {slug}")
    if not dry_run and (changed or rewrite_llms):
        store.write_posts_feed(feed)
        lines.append("rewrote feed")
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill blog Markdown twins on S3.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--rewrite-llms", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    for line in backfill_markdown_twins(
        S3BlogStore(),
        dry_run=args.dry_run,
        force=args.force,
        rewrite_llms=args.rewrite_llms,
    ):
        print(line)


if __name__ == "__main__":
    main()
