"""One-off Lambda entrypoint for Markdown twin backfill.

The scheduled publisher keeps blog_manager.workers.lambda_handler.handler.
Point a separate function's image command at this handler and invoke it once.
"""

from __future__ import annotations

import logging
from typing import Any

from blog_manager.config import SERVER_CONFIG
from blog_manager.services.s3_blog_store import S3BlogStore
from blog_manager.workers.backfill_markdown_twins import backfill_markdown_twins

logger = logging.getLogger(__name__)


def handler(event: dict[str, Any] | None, context: Any) -> dict[str, Any]:
    """Backfill blog/<slug>/index.md. Uploads only when dry_run is false."""
    logging.basicConfig(level=SERVER_CONFIG["LOG_LEVEL"])
    payload = event or {}
    request_id = str(getattr(context, "aws_request_id", "") or "")
    dry_run = _flag(payload.get("dry_run"))

    try:
        lines = backfill_markdown_twins(
            S3BlogStore(),
            dry_run=dry_run,
            force=_flag(payload.get("force")),
            rewrite_llms=_flag(payload.get("rewrite_llms")),
        )
        return {
            "ok": True,
            "request_id": request_id,
            "dry_run": dry_run,
            "lines": lines,
        }
    except Exception as exc:
        logger.exception("Lambda Markdown backfill failed.")
        return {
            "ok": False,
            "request_id": request_id,
            "dry_run": dry_run,
            "error": str(exc),
        }


def _flag(value: Any) -> bool:
    if value is None or value == "":
        return False
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}
