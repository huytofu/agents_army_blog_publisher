"""
Blog Publisher configuration
============================
Environment-driven settings for the standalone blog publishing service.
"""

from __future__ import annotations

import os

try:
    from dotenv import load_dotenv
except Exception:  # pragma: no cover - optional during minimal deployments
    load_dotenv = None

from blog_manager.constants import (
    DEFAULT_FEED_KEY,
    DEFAULT_IDEAS_PREFIX,
    DEFAULT_LOCAL_WORK_ROOT,
    DEFAULT_POSTS_PREFIX,
)

if load_dotenv:
    load_dotenv()


def _local_work_root_default() -> str:
    if os.getenv("AWS_LAMBDA_FUNCTION_NAME"):
        return "/tmp/blog-work"
    return DEFAULT_LOCAL_WORK_ROOT


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return float(raw)


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _list_env(name: str, default: list[str] | None = None) -> list[str]:
    raw = os.getenv(name, "")
    if not raw.strip():
        return list(default or [])
    return [part.strip() for part in raw.split(",") if part.strip()]


SERVER_CONFIG = {
    "HOST": os.getenv("BLOG_PUBLISHER_HOST", "0.0.0.0"),
    "PORT": _int_env("BLOG_PUBLISHER_PORT", 7874),
    "LOG_LEVEL": os.getenv("LOG_LEVEL", "INFO"),
    "LOG_DIR": os.getenv("LOG_DIR", "/app/logs"),
}

AWS_CONFIG = {
    "REGION": os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1")),
    "ACCESS_KEY_ID": os.getenv("AWS_ACCESS_KEY_ID"),
    "SECRET_ACCESS_KEY": os.getenv("AWS_SECRET_ACCESS_KEY"),
    "SESSION_TOKEN": os.getenv("AWS_SESSION_TOKEN"),
}

BLOG_STORAGE_CONFIG = {
    "S3_BUCKET": os.getenv("BLOG_S3_BUCKET", ""),
    "IDEAS_PREFIX": os.getenv("BLOG_IDEAS_PREFIX", DEFAULT_IDEAS_PREFIX),
    "FEED_KEY": os.getenv("BLOG_POSTS_FEED_KEY", DEFAULT_FEED_KEY),
    "POSTS_PREFIX": os.getenv("BLOG_POSTS_PREFIX", DEFAULT_POSTS_PREFIX),
    "SITE_URL": os.getenv("BLOG_SITE_URL", "https://www.entourage-ai.life"),
    "RSS_KEY": os.getenv("BLOG_RSS_KEY", "blog/rss.xml"),
    "RSS_TITLE": os.getenv("BLOG_RSS_TITLE", "ENTOURAGE Blog"),
    "RSS_DESCRIPTION": os.getenv(
        "BLOG_RSS_DESCRIPTION",
        "Stories, practices, and updates from the ENTOURAGE community.",
    ),
    "RSS_LANGUAGE": os.getenv("BLOG_RSS_LANGUAGE", "en"),
    "RSS_MAX_ENTRIES": _int_env("BLOG_RSS_MAX_ENTRIES", 20),
    "SITEMAP_KEY": os.getenv("BLOG_SITEMAP_KEY", "sitemap.xml"),
    "BLOG_INDEX_KEY": os.getenv("BLOG_INDEX_KEY", "blogs.html"),
    "LLMS_KEY": os.getenv("BLOG_LLMS_KEY", "llms.txt"),
    "LLMS_MAX_POSTS": _int_env("BLOG_LLMS_MAX_POSTS", 50),
    "ROBOTS_KEY": os.getenv("BLOG_ROBOTS_KEY", "robots.txt"),
    "STATIC_SITEMAP_PATHS": _list_env(
        "BLOG_STATIC_SITEMAP_PATHS",
        [
            "/",
            "blogs.html",
            "features.html",
            "emotional-healing.html",
            "own-voice-meditation.html",
            "for-ai.html",
            "privacy.html",
            "terms.html",
            "refund.html",
        ],
    ),
    "WEEKLY_HIGHLIGHT_KEY": os.getenv("BLOG_WEEKLY_HIGHLIGHT_KEY", "blog/weekly-highlight.json"),
    "LOCAL_WORK_ROOT": os.getenv("BLOG_LOCAL_WORK_ROOT", _local_work_root_default()),
    "DRY_RUN": _bool_env("BLOG_DRY_RUN", False),
    "OVERWRITE_EXISTING": _bool_env("BLOG_OVERWRITE_EXISTING", False),
    "MAX_IDEAS_PER_RUN": _int_env("BLOG_MAX_IDEAS_PER_RUN", 5),
}

LLM_CONFIG = {
    "TOGETHER_MODEL": os.getenv("BLOG_TOGETHER_MODEL", ""),
    "HF_MODEL": os.getenv("BLOG_HF_MODEL", ""),
    "HF_PROVIDER": os.getenv("BLOG_HF_PROVIDER", "auto"),
    "HF_FALLBACK_MODEL_IDS": _list_env("BLOG_HF_FALLBACK_MODEL_IDS"),
    "MAX_TOKENS": _int_env("BLOG_LLM_MAX_TOKENS", 8192),
    "TEMPERATURE": _float_env("BLOG_LLM_TEMPERATURE", 0.7),
    "TOP_P": _float_env("BLOG_LLM_TOP_P", 0.9),
    "TIMEOUT_SEC": _int_env("BLOG_LLM_TIMEOUT_SEC", 90),
    "REASONING_EFFORT": os.getenv("BLOG_LLM_REASONING_EFFORT", ""),
    "DEBUG": _bool_env("BLOG_LLM_DEBUG", False),
}

PIPELINE_LLM_CONFIG = {
    "TOGETHER_MODEL": os.getenv(
        "BLOG_PIPELINE_TOGETHER_MODEL",
        LLM_CONFIG["TOGETHER_MODEL"],
    ),
    "HF_MODEL": os.getenv("BLOG_PIPELINE_HF_MODEL", LLM_CONFIG["HF_MODEL"]),
    "HF_PROVIDER": os.getenv("BLOG_PIPELINE_HF_PROVIDER", LLM_CONFIG["HF_PROVIDER"]),
    "HF_FALLBACK_MODEL_IDS": _list_env("BLOG_PIPELINE_HF_FALLBACK_MODEL_IDS")
    or LLM_CONFIG["HF_FALLBACK_MODEL_IDS"],
    "MAX_TOKENS": _int_env("BLOG_PIPELINE_LLM_MAX_TOKENS", LLM_CONFIG["MAX_TOKENS"]),
    "TEMPERATURE": _float_env(
        "BLOG_PIPELINE_LLM_TEMPERATURE",
        0.2,
    ),
    "TOP_P": _float_env("BLOG_PIPELINE_LLM_TOP_P", LLM_CONFIG["TOP_P"]),
    "TIMEOUT_SEC": _int_env("BLOG_PIPELINE_LLM_TIMEOUT_SEC", LLM_CONFIG["TIMEOUT_SEC"]),
    "REASONING_EFFORT": os.getenv("BLOG_PIPELINE_LLM_REASONING_EFFORT", LLM_CONFIG["REASONING_EFFORT"]),
}

EXPANSION_LLM_CONFIG = {
    "TOGETHER_MODEL": os.getenv(
        "BLOG_EXPANSION_TOGETHER_MODEL",
        LLM_CONFIG["TOGETHER_MODEL"],
    ),
    "HF_MODEL": os.getenv("BLOG_EXPANSION_HF_MODEL", LLM_CONFIG["HF_MODEL"]),
    "HF_PROVIDER": os.getenv("BLOG_EXPANSION_HF_PROVIDER", LLM_CONFIG["HF_PROVIDER"]),
    "HF_FALLBACK_MODEL_IDS": _list_env("BLOG_EXPANSION_HF_FALLBACK_MODEL_IDS")
    or LLM_CONFIG["HF_FALLBACK_MODEL_IDS"],
    "MAX_TOKENS": _int_env("BLOG_EXPANSION_LLM_MAX_TOKENS", LLM_CONFIG["MAX_TOKENS"]),
    "TEMPERATURE": _float_env(
        "BLOG_EXPANSION_LLM_TEMPERATURE",
        LLM_CONFIG["TEMPERATURE"],
    ),
    "TOP_P": _float_env("BLOG_EXPANSION_LLM_TOP_P", LLM_CONFIG["TOP_P"]),
    "TIMEOUT_SEC": _int_env("BLOG_EXPANSION_LLM_TIMEOUT_SEC", LLM_CONFIG["TIMEOUT_SEC"]),
    "REASONING_EFFORT": os.getenv("BLOG_EXPANSION_LLM_REASONING_EFFORT", LLM_CONFIG["REASONING_EFFORT"]),
}

SUBAGENT_LLM_CONFIG = {
    "TOGETHER_MODEL": os.getenv(
        "BLOG_SUBAGENT_TOGETHER_MODEL",
        LLM_CONFIG["TOGETHER_MODEL"],
    ),
    "HF_MODEL": os.getenv("BLOG_SUBAGENT_HF_MODEL", LLM_CONFIG["HF_MODEL"]),
    "HF_PROVIDER": os.getenv("BLOG_SUBAGENT_HF_PROVIDER", LLM_CONFIG["HF_PROVIDER"]),
    "HF_FALLBACK_MODEL_IDS": _list_env("BLOG_SUBAGENT_HF_FALLBACK_MODEL_IDS")
    or LLM_CONFIG["HF_FALLBACK_MODEL_IDS"],
    "MAX_TOKENS": _int_env("BLOG_SUBAGENT_LLM_MAX_TOKENS", LLM_CONFIG["MAX_TOKENS"]),
    "TEMPERATURE": _float_env("BLOG_SUBAGENT_LLM_TEMPERATURE", LLM_CONFIG["TEMPERATURE"]),
    "TOP_P": _float_env("BLOG_SUBAGENT_LLM_TOP_P", LLM_CONFIG["TOP_P"]),
    "TIMEOUT_SEC": _int_env("BLOG_SUBAGENT_LLM_TIMEOUT_SEC", LLM_CONFIG["TIMEOUT_SEC"]),
    "REASONING_EFFORT": os.getenv("BLOG_SUBAGENT_LLM_REASONING_EFFORT", LLM_CONFIG["REASONING_EFFORT"]),
}

FAQ_LLM_CONFIG = {
    "TOGETHER_MODEL": os.getenv(
        "BLOG_FAQ_TOGETHER_MODEL",
        SUBAGENT_LLM_CONFIG["TOGETHER_MODEL"],
    ),
    "HF_MODEL": os.getenv("BLOG_FAQ_HF_MODEL", SUBAGENT_LLM_CONFIG["HF_MODEL"]),
    "HF_PROVIDER": os.getenv("BLOG_FAQ_HF_PROVIDER", SUBAGENT_LLM_CONFIG["HF_PROVIDER"]),
    "HF_FALLBACK_MODEL_IDS": _list_env("BLOG_FAQ_HF_FALLBACK_MODEL_IDS")
    or SUBAGENT_LLM_CONFIG["HF_FALLBACK_MODEL_IDS"],
    "MAX_TOKENS": _int_env("BLOG_FAQ_LLM_MAX_TOKENS", SUBAGENT_LLM_CONFIG["MAX_TOKENS"]),
    "TEMPERATURE": _float_env(
        "BLOG_FAQ_LLM_TEMPERATURE",
        0.2,
    ),
    "TOP_P": _float_env("BLOG_FAQ_LLM_TOP_P", SUBAGENT_LLM_CONFIG["TOP_P"]),
    "TIMEOUT_SEC": _int_env("BLOG_FAQ_LLM_TIMEOUT_SEC", SUBAGENT_LLM_CONFIG["TIMEOUT_SEC"]),
    "REASONING_EFFORT": os.getenv(
        "BLOG_FAQ_LLM_REASONING_EFFORT",
        SUBAGENT_LLM_CONFIG["REASONING_EFFORT"],
    ),
}

IMAGE_CONFIG = {
    "PROVIDER": os.getenv("BLOG_IMAGE_PROVIDER", "huggingface"),
    "API_KEY": os.getenv("BLOG_IMAGE_API_KEY", ""),
    "HF_PROVIDER": os.getenv("BLOG_IMAGE_HF_PROVIDER", "auto"),
    "MODEL": os.getenv("BLOG_IMAGE_MODEL", "Qwen/Qwen-Image"),
    # Qwen-Image training sizes. 1664x928 is 16:9; 1328x1328 is 1:1.
    "COVER_WIDTH": _int_env("BLOG_IMAGE_COVER_WIDTH", 1664),
    "COVER_HEIGHT": _int_env("BLOG_IMAGE_COVER_HEIGHT", 928),
    "SUPPORTING_WIDTH": _int_env("BLOG_IMAGE_SUPPORTING_WIDTH", 1328),
    "SUPPORTING_HEIGHT": _int_env("BLOG_IMAGE_SUPPORTING_HEIGHT", 1328),
    "TIMEOUT_SEC": _int_env("BLOG_IMAGE_TIMEOUT_SEC", 120),
}

INFOGRAPHIC_IMAGE_CONFIG = {
    "PROVIDER": os.getenv(
        "BLOG_INFOGRAPHIC_IMAGE_PROVIDER",
        os.getenv("BLOG_IMAGE_PROVIDER", "huggingface"),
    ),
    "API_KEY": os.getenv("BLOG_INFOGRAPHIC_IMAGE_API_KEY", os.getenv("BLOG_IMAGE_API_KEY", "")),
    "HF_PROVIDER": os.getenv(
        "BLOG_INFOGRAPHIC_IMAGE_HF_PROVIDER",
        os.getenv("BLOG_IMAGE_HF_PROVIDER", "auto"),
    ),
    "MODEL": os.getenv("BLOG_INFOGRAPHIC_IMAGE_MODEL", "ideogram-ai/ideogram-4-fp8"),
    # Ideogram 4 sizes. Sides must be multiples of 16 between 256 and 2048.
    # 1024x1536 is 2:3; 2048x2048 is the highest-quality square.
    "rectangular": {
        "WIDTH": _int_env(
            "BLOG_INFOGRAPHIC_RECTANGULAR_WIDTH",
            _int_env("BLOG_INFOGRAPHIC_WIDTH", 1024),
        ),
        "HEIGHT": _int_env(
            "BLOG_INFOGRAPHIC_RECTANGULAR_HEIGHT",
            _int_env("BLOG_INFOGRAPHIC_HEIGHT", 1536),
        ),
    },
    "squared": {
        "WIDTH": _int_env("BLOG_INFOGRAPHIC_SQUARED_WIDTH", 2048),
        "HEIGHT": _int_env("BLOG_INFOGRAPHIC_SQUARED_HEIGHT", 2048),
    },
    "TIMEOUT_SEC": _int_env("BLOG_INFOGRAPHIC_IMAGE_TIMEOUT_SEC", _int_env("BLOG_IMAGE_TIMEOUT_SEC", 120)),
}

WORKER_CONFIG = {
    "MAX_IDEAS_PER_RUN": BLOG_STORAGE_CONFIG["MAX_IDEAS_PER_RUN"],
    "DRY_RUN": BLOG_STORAGE_CONFIG["DRY_RUN"],
    "MAIN_AGENT_MAX_ROUNDS": _int_env("BLOG_MAIN_AGENT_MAX_ROUNDS", 3),
    "SUBAGENT_MAX_RETRIES": _int_env("BLOG_SUBAGENT_MAX_RETRIES", 2),
}

_DEFAULT_COMMENT_MODERATION_TOGETHER_MODEL = "meta-llama/Llama-3.3-70B-Instruct-Turbo"
_DEFAULT_COMMENT_MODERATION_HF_MODEL = "meta-llama/Llama-3.3-70B-Instruct-Turbo"

COMMENT_MODERATION_LLM_CONFIG = {
    "TOGETHER_MODEL": os.getenv(
        "BLOG_COMMENT_MODERATION_TOGETHER_MODEL",
        _DEFAULT_COMMENT_MODERATION_TOGETHER_MODEL,
    ),
    "HF_MODEL": os.getenv(
        "BLOG_COMMENT_MODERATION_HF_MODEL",
        _DEFAULT_COMMENT_MODERATION_HF_MODEL,
    ),
    "HF_PROVIDER": os.getenv("BLOG_COMMENT_MODERATION_HF_PROVIDER", "auto"),
    "HF_FALLBACK_MODEL_IDS": _list_env("BLOG_COMMENT_MODERATION_HF_FALLBACK_MODEL_IDS"),
    "MAX_TOKENS": _int_env("BLOG_COMMENT_MODERATION_LLM_MAX_TOKENS", 256),
    "TEMPERATURE": _float_env("BLOG_COMMENT_MODERATION_LLM_TEMPERATURE", 0.1),
    "TOP_P": _float_env("BLOG_COMMENT_MODERATION_LLM_TOP_P", 0.9),
    "TIMEOUT_SEC": _int_env("BLOG_COMMENT_MODERATION_LLM_TIMEOUT_SEC", 30),
    "REASONING_EFFORT": os.getenv("BLOG_COMMENT_MODERATION_LLM_REASONING_EFFORT", LLM_CONFIG["REASONING_EFFORT"]),
    "DEBUG": _bool_env("BLOG_COMMENT_MODERATION_LLM_DEBUG", False),
}

BLOG_API_CONFIG = {
    "JWT_SECRET": os.getenv("BLOG_API_JWT_SECRET", ""),
    "JWT_ALGORITHM": os.getenv("BLOG_API_JWT_ALGORITHM", "HS256"),
    "ACCESS_TOKEN_TTL_MINUTES": _int_env("BLOG_API_ACCESS_TOKEN_TTL_MINUTES", 60),
    "CORS_ORIGINS": _list_env("BLOG_API_CORS_ORIGINS"),
    "MONGODB_URI": os.getenv("BLOG_API_MONGODB_URI", ""),
    "MONGODB_USERNAME": os.getenv("BLOG_API_MONGODB_USERNAME", ""),
    "MONGODB_PASSWORD": os.getenv("BLOG_API_MONGODB_PASSWORD", ""),
    "MONGODB_AUTH_MECHANISM": os.getenv("BLOG_API_MONGODB_AUTH_MECHANISM", "SCRAM-SHA-256"),
    "MONGODB_REQUIRE_AUTH": _bool_env("BLOG_API_MONGODB_REQUIRE_AUTH", True),
    "MONGODB_AUTH_SOURCE": os.getenv("BLOG_API_MONGODB_AUTH_SOURCE", "admin"),
    "MONGODB_DATABASE": os.getenv("BLOG_API_MONGODB_DATABASE", "entourage_blog"),
    "USERS_COLLECTION": os.getenv("BLOG_API_USERS_COLLECTION", "blog_users"),
    "COMMENTS_COLLECTION": os.getenv("BLOG_API_COMMENTS_COLLECTION", "blog_comments"),
    "SUBSCRIBERS_COLLECTION": os.getenv("BLOG_API_SUBSCRIBERS_COLLECTION", "blog_subscribers"),
    "EMAIL_TOKENS_COLLECTION": os.getenv("BLOG_API_EMAIL_TOKENS_COLLECTION", "blog_email_tokens"),
    "DIGEST_SENDS_COLLECTION": os.getenv("BLOG_API_DIGEST_SENDS_COLLECTION", "blog_digest_sends"),
    "API_BASE_URL": os.getenv("BLOG_API_BASE_URL", ""),
    "SES_SENDER_EMAIL": os.getenv("BLOG_API_SES_SENDER_EMAIL", ""),
    "SES_CONFIGURATION_SET": os.getenv("BLOG_API_SES_CONFIGURATION_SET", ""),
    "MODERATION_MODE": os.getenv("BLOG_API_MODERATION_MODE", "manual_v1"),
}


def get_aws_client_kwargs() -> dict:
    """Return boto3 client kwargs from standard AWS environment variables."""
    kwargs = {"region_name": AWS_CONFIG["REGION"]}
    access_key_id = AWS_CONFIG.get("ACCESS_KEY_ID")
    secret_access_key = AWS_CONFIG.get("SECRET_ACCESS_KEY")

    if access_key_id and secret_access_key:
        kwargs["aws_access_key_id"] = access_key_id
        kwargs["aws_secret_access_key"] = secret_access_key
        session_token = AWS_CONFIG.get("SESSION_TOKEN")
        if session_token:
            kwargs["aws_session_token"] = session_token

    return kwargs


def get_hf_token() -> str:
    return os.getenv("BLOG_HUGGINGFACE_API_KEY", os.getenv("HUGGINGFACE_API_KEY", ""))


def get_together_token() -> str:
    return os.getenv("BLOG_TOGETHER_API_KEY", os.getenv("TOGETHER_API_KEY", ""))


def get_image_api_key() -> str:
    return IMAGE_CONFIG["API_KEY"] or get_hf_token()
