"""Shared constants for S3 blog paths and local artifact names."""

DEFAULT_IDEAS_PREFIX = "blog/ideas/"
DEFAULT_FEED_KEY = "blog/posts.json"
DEFAULT_POSTS_PREFIX = "blog/"
DEFAULT_LOCAL_WORK_ROOT = "/app/work"

IDEA_FILE_PREFIX = "idea_"
IDEA_FILE_SUFFIX = ".md"
POST_HTML_FILENAME = "index.html"
POST_MARKDOWN_FILENAME = "index.md"
COVER_IMAGE_FILENAME = "cover.jpg"
PINTEREST_INFOGRAPHIC_FILENAME = "pinterest.jpg"

POST_HTML_CONTENT_TYPE = "text/html; charset=utf-8"
POST_MARKDOWN_CONTENT_TYPE = "text/markdown; charset=utf-8"
COVER_IMAGE_CONTENT_TYPE = "image/jpeg"
SUPPORTING_IMAGE_CONTENT_TYPE = "image/jpeg"
PINTEREST_INFOGRAPHIC_CONTENT_TYPE = "image/jpeg"
POSTS_JSON_CONTENT_TYPE = "application/json; charset=utf-8"
RSS_XML_CONTENT_TYPE = "application/rss+xml; charset=utf-8"
SITEMAP_XML_CONTENT_TYPE = "application/xml; charset=utf-8"
ROBOTS_TXT_CONTENT_TYPE = "text/plain; charset=utf-8"
IDEA_MARKDOWN_CONTENT_TYPE = "text/markdown; charset=utf-8"

BLOG_CATEGORIES = (
    "Purpose",
    "Stoicism",
    "Relationships",
    "Finance",
    "Discipline",
    "Inner Work",
    "Meditation",
    "Philosophy",
    "Unknown",
)
DEFAULT_BLOG_CATEGORY = "Unknown"
_LEGACY_BLOG_CATEGORIES = {
    "habit": "Discipline",
    "habits": "Discipline",
    "productivity": "Discipline",
}


def canonical_blog_category(value: object, *, default: str = DEFAULT_BLOG_CATEGORY) -> str:
    """Return a current blog topic, mapping retired Productivity and Habits names."""
    category = str(value or "").strip()
    if category in BLOG_CATEGORIES:
        return category
    aliased = _LEGACY_BLOG_CATEGORIES.get(category.casefold())
    if aliased:
        return aliased
    return default


def migrate_blog_category(value: object) -> object:
    """Rewrite only retired topic names, leaving other stored values unchanged."""
    if not isinstance(value, str):
        return value
    aliased = _LEGACY_BLOG_CATEGORIES.get(value.strip().casefold())
    return aliased if aliased else value
