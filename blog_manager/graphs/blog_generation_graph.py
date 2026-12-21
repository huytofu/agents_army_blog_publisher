"""LangGraph wiring for the blog generation and publishing workflow."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import json
import logging
import re
from typing import Any, Callable

from blog_manager.agents import (
    BlogExpansionAgent,
    FaqGenerationAgent,
    BlogPipelineAgent,
    HtmlAgent,
    ImageAgent,
    InfographicAgent,
)
from blog_manager.agents.blog_pipeline_agent import build_pre_faq_generation_observation
from blog_manager.config import WORKER_CONFIG
from blog_manager.constants import (
    COVER_IMAGE_CONTENT_TYPE,
    SUPPORTING_IMAGE_CONTENT_TYPE,
    COVER_IMAGE_FILENAME,
    POST_HTML_CONTENT_TYPE,
    POST_HTML_FILENAME,
)
from blog_manager.schemas import (
    AgentInvocation,
    BlogGraphState,
    BlogIdea,
    BlogPipelineDecision,
    HtmlArtifactState,
    ImageArtifactState,
    LocalArtifact,
)
from blog_manager.services.idea_parser import (
    idea_note_from_frontmatter,
    related_slugs_from_frontmatter,
)
from blog_manager.services.local_artifact_service import (
    LocalArtifactService,
    infographic_canvas_size,
)
from blog_manager.services.s3_blog_store import S3BlogStore

try:
    from langgraph.graph import END, StateGraph  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional deployment dependency
    END = "__end__"
    StateGraph = None

logger = logging.getLogger(__name__)


class BlogGraphError(RuntimeError):
    """Raised when the blog generation graph cannot continue safely."""


@dataclass(frozen=True)
class _InfographicOutcome:
    artifact: LocalArtifact | None = None
    error: str = ""


class BlogGenerationWorkflow:
    """Dependency container for graph nodes.

    Subagent branches receive only local agents/tools. S3 store access is used
    only by publisher nodes on this class.
    """

    def __init__(
        self,
        *,
        pipeline_agent: BlogPipelineAgent | None = None,
        expansion_agent: BlogExpansionAgent | None = None,
        faq_agent: FaqGenerationAgent | None = None,
        html_agent: HtmlAgent | None = None,
        image_agent: ImageAgent | None = None,
        infographic_agent: InfographicAgent | None = None,
        artifact_service: LocalArtifactService | None = None,
        s3_store: S3BlogStore | None = None,
        config: dict[str, Any] | None = None,
    ):
        self.pipeline_agent = pipeline_agent or BlogPipelineAgent()
        self.expansion_agent = expansion_agent or BlogExpansionAgent()
        self.faq_agent = faq_agent or FaqGenerationAgent()
        self.html_agent = html_agent or HtmlAgent()
        self.image_agent = image_agent or ImageAgent()
        self.infographic_agent = infographic_agent or InfographicAgent()
        self.artifact_service = artifact_service or LocalArtifactService()
        self.s3_store = s3_store
        self.config = config or WORKER_CONFIG

    async def load_idea(self, state: BlogGraphState) -> BlogGraphState:
        if state.idea is None:
            return _append_error(state, "Graph state is missing an idea.")
        return state

    async def main_think(self, state: BlogGraphState) -> BlogGraphState:
        if _rounds_exhausted(state, self.config):
            return _with_decision(state, _fail_decision("Main agent round limit reached."))
        decision = await self.pipeline_agent.think(state)
        return _with_decision(replace(state, main_round=state.main_round + 1), decision)

    async def expand_content(self, state: BlogGraphState) -> BlogGraphState:
        if state.idea is None:
            return _append_error(state, "Cannot expand content without an idea.")
        result = await self.expansion_agent.expand_idea(state.idea)
        return replace(
            state,
            expanded_post=result.post,
            feed_entry=result.post.to_feed_entry(),
        )

    async def revise_content(self, state: BlogGraphState) -> BlogGraphState:
        if state.expanded_post is None:
            return _append_error(state, "Cannot revise content without expanded content.")
        revision_instruction = ""
        if state.main_decision:
            revision_instruction = state.main_decision.content_revision_instruction
        if not revision_instruction:
            return _append_error(state, "Cannot revise content without revision instructions.")
        idea_note = idea_note_from_frontmatter(
            None if state.idea is None else state.idea.frontmatter.get("note")
        )
        revise_kwargs: dict[str, Any] = {
            "revision_instruction": revision_instruction,
        }
        if idea_note:
            revise_kwargs["idea_note"] = idea_note
        result = await self.expansion_agent.revise_content(
            state.expanded_post,
            **revise_kwargs,
        )
        return replace(
            state,
            expanded_post=result.post,
            feed_entry=result.post.to_feed_entry(),
        )

    async def main_review_content(self, state: BlogGraphState) -> BlogGraphState:
        decision = await self.pipeline_agent.review_content(state)
        return _with_decision(replace(state, main_round=state.main_round + 1), decision)

    async def generate_faq_items(self, state: BlogGraphState) -> BlogGraphState:
        if state.expanded_post is None:
            return _append_error(state, "Cannot generate FAQ items without expanded content.")
        try:
            faq_items = await self.faq_agent.generate_faq_items(
                build_pre_faq_generation_observation(state)
            )
        except Exception as exc:
            return _append_error(state, f"FAQ generation failed: {exc}")
        return replace(
            state,
            expanded_post=replace(state.expanded_post, faq_items=faq_items),
        )

    async def finalize_subagents_plan(self, state: BlogGraphState) -> BlogGraphState:
        if state.expanded_post is None:
            return _append_error(state, "Cannot finalize subagent plan without expanded content.")
        default_plan = _default_subagent_plan()
        decision = await self.pipeline_agent.finalize_subagents_plan(state, default_plan)
        plan = decision.subagent_plan or default_plan
        return _with_decision(replace(state, subagent_plan=plan), decision)

    async def run_artifact_branches(self, state: BlogGraphState) -> BlogGraphState:
        if state.expanded_post is None:
            return _append_error(state, "Cannot generate artifacts without expanded content.")

        placeholder_errors = _validate_supporting_image_placeholders(state.expanded_post)
        if placeholder_errors:
            return replace(state, errors=[*state.errors, *placeholder_errors])

        html_instructions = _instructions_for(state.subagent_plan, "html_subagent")
        image_instructions = _build_image_instructions(
            state.expanded_post,
            _instructions_for(state.subagent_plan, "image_subagent"),
        )

        html_state = HtmlArtifactState(
            expanded_post=state.expanded_post,
            instructions=html_instructions,
            retry_count=state.html_retry_count,
        )
        image_state = ImageArtifactState(
            expanded_post=state.expanded_post,
            instructions=image_instructions,
            retry_count=state.image_retry_count,
        )
        posts_feed = self._read_posts_feed_for_related_posts()
        pinned_slugs = related_slugs_from_frontmatter(
            None if state.idea is None else state.idea.frontmatter.get("related_slugs")
        )
        html_result, image_result, infographic_result = await asyncio.gather(
            self.run_html_subgraph(
                html_state,
                posts_feed=posts_feed,
                pinned_slugs=pinned_slugs,
            ),
            self.run_image_subgraph(image_state),
            self.run_infographic_once(state),
        )
        infographic_error = self._include_pinterest_in_article(
            html_artifact=html_result.artifact,
            infographic_artifact=infographic_result.artifact,
            alt=state.expanded_post.title,
            existing_error=infographic_result.error,
        )

        markdown_artifact = None
        markdown_error = ""
        feed_entry = state.feed_entry
        try:
            markdown_artifact = self.artifact_service.write_article_markdown(state.expanded_post)
        except Exception as exc:
            markdown_error = f"Markdown twin generation failed: {exc}"
            logger.warning(markdown_error)
            if feed_entry is not None:
                feed_entry = replace(feed_entry, markdownPath="")

        return replace(
            state,
            html_artifact=html_result.artifact,
            image_artifact=image_result.artifacts[0] if image_result.artifacts else None,
            image_artifacts=image_result.artifacts,
            html_retry_count=html_result.retry_count,
            image_retry_count=image_result.retry_count,
            infographic_artifact=infographic_result.artifact,
            infographic_error=infographic_error,
            infographic_attempted=True,
            markdown_artifact=markdown_artifact,
            markdown_error=markdown_error,
            feed_entry=feed_entry,
            artifact_round=state.artifact_round + 1,
            errors=[*state.errors, *html_result.errors, *image_result.errors],
        )

    async def run_html_subgraph(
        self,
        state: HtmlArtifactState,
        *,
        posts_feed: list[dict[str, object]] | None = None,
        pinned_slugs: list[str] | None = None,
    ) -> HtmlArtifactState:
        max_retries = int(self.config["SUBAGENT_MAX_RETRIES"])
        current = state
        while current.retry_count <= max_retries:
            try:
                artifact = await self.html_agent.create_html_artifact(
                    current.expanded_post,
                    instructions=current.instructions,
                    prior_errors=current.errors,
                    posts_feed=posts_feed,
                    pinned_slugs=pinned_slugs,
                )
                errors = self.artifact_service.validate_artifact(
                    artifact,
                    slug=current.expanded_post.slug,
                    filename=POST_HTML_FILENAME,
                    content_type=POST_HTML_CONTENT_TYPE,
                )
                if not errors:
                    return replace(current, artifact=artifact, errors=[])
                current = replace(
                    current,
                    artifact=artifact,
                    retry_count=current.retry_count + 1,
                    errors=errors,
                )
            except Exception as exc:
                current = replace(
                    current,
                    retry_count=current.retry_count + 1,
                    errors=[f"HTML artifact generation failed: {exc}"],
                )
        return current

    async def run_image_subgraph(self, state: ImageArtifactState) -> ImageArtifactState:
        max_retries = int(self.config["SUBAGENT_MAX_RETRIES"])
        attempt_limit = max_retries + 1
        current = state
        slug = current.expanded_post.slug
        while current.retry_count <= max_retries:
            attempt = current.retry_count + 1
            logger.info(
                "Image artifact attempt slug=%s attempt=%s/%s prior_errors=%s",
                slug,
                attempt,
                attempt_limit,
                current.errors,
            )
            try:
                artifact_result = await self.image_agent.create_image_artifact(
                    current.expanded_post,
                    instructions=current.instructions,
                    prior_errors=current.errors,
                )
                artifacts = (
                    artifact_result
                    if isinstance(artifact_result, list)
                    else [artifact_result]
                )
                errors = _validate_image_artifacts(
                    self.artifact_service,
                    artifacts,
                    current.expanded_post,
                )
                if not errors:
                    logger.info(
                        "Image artifacts ready slug=%s attempt=%s/%s count=%s",
                        slug,
                        attempt,
                        attempt_limit,
                        len(artifacts),
                    )
                    return replace(current, artifacts=artifacts, errors=[])
                logger.warning(
                    "Image artifact validation failed slug=%s attempt=%s/%s errors=%s",
                    slug,
                    attempt,
                    attempt_limit,
                    errors,
                )
                current = replace(
                    current,
                    artifacts=artifacts,
                    retry_count=current.retry_count + 1,
                    errors=errors,
                )
            except Exception as exc:
                logger.exception(
                    "Image artifact generation failed slug=%s attempt=%s/%s error=%s",
                    slug,
                    attempt,
                    attempt_limit,
                    exc,
                )
                current = replace(
                    current,
                    retry_count=current.retry_count + 1,
                    errors=[f"Image artifact generation failed: {exc}"],
                )
        logger.error(
            "Image artifact generation exhausted retries slug=%s attempts=%s errors=%s",
            slug,
            current.retry_count,
            current.errors,
        )
        return current

    def _include_pinterest_in_article(
        self,
        *,
        html_artifact: LocalArtifact | None,
        infographic_artifact: LocalArtifact | None,
        alt: str,
        existing_error: str,
    ) -> str:
        """Add the pin to the article only after a successful render."""
        if infographic_artifact is None or html_artifact is None:
            return existing_error
        try:
            width, height = infographic_canvas_size(infographic_artifact.metadata)
            self.artifact_service.insert_pinterest_infographic(
                html_artifact.local_path,
                alt=alt,
                width=width,
                height=height,
            )
        except Exception as exc:
            message = f"Pinterest infographic layout insert failed: {exc}"
            logger.exception(
                "Pinterest infographic layout insert failed path=%s error=%s",
                html_artifact.local_path,
                exc,
            )
            return existing_error or message
        return existing_error

    async def run_infographic_once(self, state: BlogGraphState) -> _InfographicOutcome:
        """Generate one Pinterest pin. Failures stay off BlogGraphState.errors."""
        if state.infographic_attempted:
            logger.info("Pinterest infographic already attempted; skipping another render.")
            return _InfographicOutcome(
                artifact=state.infographic_artifact,
                error=state.infographic_error,
            )
        if state.expanded_post is None:
            logger.error("Pinterest infographic generation skipped: expanded content is missing.")
            return _InfographicOutcome(error="Cannot generate infographic without expanded content.")
        slug = state.expanded_post.slug
        logger.info("Pinterest infographic generation starting slug=%s", slug)
        try:
            artifact = await self.infographic_agent.create_infographic(state.expanded_post)
        except Exception as exc:
            message = f"Pinterest infographic generation failed: {exc}"
            logger.exception(
                "Pinterest infographic generation failed slug=%s error=%s",
                slug,
                exc,
            )
            return _InfographicOutcome(error=message)
        logger.info(
            "Pinterest infographic ready slug=%s key=%s",
            slug,
            artifact.relative_key,
        )
        return _InfographicOutcome(artifact=artifact)

    async def main_review_artifacts(self, state: BlogGraphState) -> BlogGraphState:
        decision = await self.pipeline_agent.review_artifacts(state)
        return _with_decision(replace(state, main_round=state.main_round + 1), decision)

    async def validate_publish_inputs(self, state: BlogGraphState) -> BlogGraphState:
        if state.expanded_post is None or state.feed_entry is None:
            return _append_error(state, "Publish validation failed: missing post metadata.")
        html_errors = self.artifact_service.validate_artifact(
            state.html_artifact,
            slug=state.expanded_post.slug,
            filename=POST_HTML_FILENAME,
            content_type=POST_HTML_CONTENT_TYPE,
        )
        image_artifacts = state.image_artifacts or (
            [state.image_artifact] if state.image_artifact else []
        )
        image_errors = _validate_image_artifacts(
            self.artifact_service,
            image_artifacts,
            state.expanded_post,
        )
        errors = [*html_errors, *image_errors]
        if errors:
            return replace(state, publish_ready=False, errors=[*state.errors, *errors])
        return replace(state, publish_ready=True)

    async def update_feed(self, state: BlogGraphState) -> BlogGraphState:
        if self.config.get("DRY_RUN"):
            logger.info("Dry run enabled; skipping posts feed update.")
            return state
        self._require_s3_store()
        if not state.publish_ready or state.feed_entry is None or state.errors:
            return _append_error(state, "Feed update skipped: publish inputs are not ready.")
        if self.s3_store is None:
            return _append_error(state, "Feed update skipped: S3 store is not available.")
        self.s3_store.append_feed_entry(state.feed_entry)
        return state

    async def upload_assets(self, state: BlogGraphState) -> BlogGraphState:
        if self.config.get("DRY_RUN"):
            logger.info("Dry run enabled; skipping local artifact uploads.")
            return state
        self._require_s3_store()
        if state.html_artifact is None or not state.image_artifacts:
            return _append_error(state, "Asset upload skipped: artifacts are missing.")
        if self.s3_store is None:
            return _append_error(state, "Asset upload skipped: S3 store is not available.")
        self.s3_store.upload_local_artifact(state.html_artifact)
        for artifact in state.image_artifacts:
            self.s3_store.upload_local_artifact(artifact)
        if state.markdown_artifact is not None:
            try:
                self.s3_store.upload_local_artifact(state.markdown_artifact)
            except Exception as exc:
                message = f"Markdown twin upload failed: {exc}"
                logger.warning(message)
                feed_entry = state.feed_entry
                if feed_entry is not None:
                    feed_entry = replace(feed_entry, markdownPath="")
                state = replace(
                    state,
                    markdown_error=state.markdown_error or message,
                    feed_entry=feed_entry,
                )
        if state.infographic_artifact is None:
            return state
        try:
            self.s3_store.upload_local_artifact(state.infographic_artifact)
        except Exception as exc:
            message = f"Pinterest infographic upload failed: {exc}"
            slug = "" if state.expanded_post is None else state.expanded_post.slug
            logger.exception(
                "Pinterest infographic upload failed slug=%s key=%s error=%s",
                slug,
                state.infographic_artifact.relative_key,
                exc,
            )
            return replace(state, infographic_error=state.infographic_error or message)
        return state

    async def mark_processed(self, state: BlogGraphState) -> BlogGraphState:
        if self.config.get("DRY_RUN"):
            logger.info("Dry run enabled; skipping source idea processed update.")
            return state
        self._require_s3_store()
        if state.idea is None or state.expanded_post is None:
            return _append_error(state, "Mark processed skipped: idea or post is missing.")
        if self.s3_store is None:
            return _append_error(state, "Mark processed skipped: S3 store is not available.")
        self.s3_store.mark_idea_processed(
            state.idea,
            slug=state.expanded_post.slug,
            post_key=f"blog/{state.expanded_post.slug}/{POST_HTML_FILENAME}",
        )
        return state

    async def cleanup_local(self, state: BlogGraphState) -> BlogGraphState:
        if state.expanded_post is not None:
            self.artifact_service.clear_post_artifacts(state.expanded_post.slug)
        return state

    async def fail(self, state: BlogGraphState) -> BlogGraphState:
        if state.main_decision and state.main_decision.reason:
            return _append_error(state, state.main_decision.reason)
        return state

    def _require_s3_store(self) -> None:
        if self.s3_store is None:
            raise BlogGraphError("S3 store is required for publisher graph nodes.")

    def _read_posts_feed_for_related_posts(self) -> list[dict[str, object]]:
        if self.s3_store is None:
            return []
        try:
            return self.s3_store.read_posts_feed()
        except Exception as exc:
            logger.warning("Could not read posts feed for related posts: %s", exc)
            return []


def build_blog_generation_graph(workflow: BlogGenerationWorkflow | None = None) -> Any:
    """Build and compile the optional LangGraph workflow."""
    if StateGraph is None:
        raise BlogGraphError("langgraph is required to build the blog generation graph.")

    wf = workflow or BlogGenerationWorkflow()
    graph = StateGraph(BlogGraphState)
    graph.add_node("load_idea", wf.load_idea)
    graph.add_node("main_think", wf.main_think)
    graph.add_node("expand_content", wf.expand_content)
    graph.add_node("revise_content", wf.revise_content)
    graph.add_node("main_review_content", wf.main_review_content)
    graph.add_node("generate_faq_items", wf.generate_faq_items)
    graph.add_node("finalize_subagents_plan", wf.finalize_subagents_plan)
    graph.add_node("run_artifact_branches", wf.run_artifact_branches)
    graph.add_node("main_review_artifacts", wf.main_review_artifacts)
    graph.add_node("validate_publish_inputs", wf.validate_publish_inputs)
    graph.add_node("update_feed", wf.update_feed)
    graph.add_node("upload_assets", wf.upload_assets)
    graph.add_node("mark_processed", wf.mark_processed)
    graph.add_node("cleanup_local", wf.cleanup_local)
    graph.add_node("fail", wf.fail)

    graph.set_entry_point("load_idea")
    graph.add_edge("load_idea", "main_think")
    graph.add_conditional_edges(
        "main_think",
        route_main_think,
        {
            "expand_content": "expand_content",
            "fail": "fail",
        },
    )
    graph.add_edge("expand_content", "main_review_content")
    graph.add_conditional_edges(
        "main_review_content",
        route_content_review,
        {
            "revise_content": "revise_content",
            "generate_artifacts": "generate_faq_items",
            "fail": "fail",
        },
    )
    graph.add_edge("revise_content", "main_review_content")
    graph.add_edge("generate_faq_items", "finalize_subagents_plan")
    graph.add_conditional_edges(
        "finalize_subagents_plan",
        route_finalize_subagents_plan,
        {
            "generate_artifacts": "run_artifact_branches",
            "fail": "fail",
        },
    )
    graph.add_edge("run_artifact_branches", "main_review_artifacts")
    graph.add_conditional_edges(
        "main_review_artifacts",
        route_artifact_review,
        {
            "retry_artifacts": "run_artifact_branches",
            "publish": "validate_publish_inputs",
            "fail": "fail",
        },
    )
    graph.add_conditional_edges(
        "validate_publish_inputs",
        route_publish_validation,
        {
            "publish": "upload_assets",
            "fail": "fail",
        },
    )
    graph.add_edge("upload_assets", "update_feed")
    graph.add_edge("update_feed", "mark_processed")
    graph.add_edge("mark_processed", "cleanup_local")
    graph.add_edge("cleanup_local", END)
    graph.add_edge("fail", END)
    return graph.compile()


def initial_state(idea: BlogIdea) -> BlogGraphState:
    return BlogGraphState(idea=idea)


def route_main_think(state: BlogGraphState) -> str:
    return _decision_or_fail(state, {"expand_content", "fail"})


def route_content_review(state: BlogGraphState) -> str:
    return _decision_or_fail(state, {"revise_content", "generate_artifacts", "fail"})


def route_finalize_subagents_plan(state: BlogGraphState) -> str:
    return _decision_or_fail(state, {"generate_artifacts", "fail"})


def route_artifact_review(state: BlogGraphState) -> str:
    return _decision_or_fail(state, {"retry_artifacts", "publish", "fail"})


def route_publish_validation(state: BlogGraphState) -> str:
    if state.publish_ready and not state.errors:
        return "publish"
    return "fail"


def _decision_or_fail(state: BlogGraphState, allowed: set[str]) -> str:
    if state.main_decision is None:
        return "fail"
    if state.main_decision.decision not in allowed:
        return "fail"
    if state.main_decision.decision != "publish" and _rounds_exhausted(state, WORKER_CONFIG):
        return "fail"
    return state.main_decision.decision


def _rounds_exhausted(state: BlogGraphState, config: dict[str, Any]) -> bool:
    return state.main_round >= int(config["MAIN_AGENT_MAX_ROUNDS"])


def _with_decision(
    state: BlogGraphState,
    decision: BlogPipelineDecision,
) -> BlogGraphState:
    return replace(state, main_decision=decision)


def _append_error(state: BlogGraphState, error: str) -> BlogGraphState:
    return replace(state, errors=[*state.errors, error])


def _fail_decision(reason: str) -> BlogPipelineDecision:
    return BlogPipelineDecision(decision="fail", reason=reason)


def _default_subagent_plan() -> list[AgentInvocation]:
    return [
        AgentInvocation(
            name="html_subagent",
            purpose="Polish presentation and convert the expanded post into a local static HTML artifact.",
            instructions=(
                "Review the expanded post for web readability, organize the Markdown for clean "
                "section flow when useful, choose a calm Entourage presentation treatment, and "
                "create index.html under the post slug directory."
            ),
        ),
        AgentInvocation(
            name="image_subagent",
            purpose="Enhance visual briefs and create local JPEG cover and supporting images.",
            instructions=(
                "Turn the high-level cover and supporting image prompts into production-quality "
                "JPEG prompts with composition, mood, palette, and safety constraints, then create "
                "cover.jpg and each requested supporting image under the post slug directory."
            ),
        ),
    ]


def _instructions_for(plan: list[AgentInvocation], name: str) -> str:
    for item in plan:
        if item.name == name:
            return item.instructions
    return ""


def _extract_supporting_image_placeholders(body_markdown: str) -> list[str]:
    return re.findall(r"(?m)^\s*\{(image_\d{3}\.jpg)\}\s*$", body_markdown)


def _validate_supporting_image_placeholders(post: Any) -> list[str]:
    placeholders = _extract_supporting_image_placeholders(post.body_markdown)
    filenames = [image.filename for image in post.supporting_images]
    errors: list[str] = []
    if sorted(placeholders) != sorted(filenames):
        errors.append(
            "Supporting image placeholders must match ExpandedPost.supporting_images filenames."
        )
    for filename in filenames:
        if placeholders.count(filename) != 1:
            errors.append(
                f"Supporting image placeholder {{{filename}}} must appear exactly once."
            )
    return errors


def _build_image_instructions(post: Any, base_instructions: str) -> str:
    payload = {
        "instructions": base_instructions,
        "total_image_count": 1 + len(post.supporting_images),
        "cover_image_instruction": post.image_prompt,
        "supporting_image_instructions": [
            {
                "filename": image.filename,
                "prompt": image.prompt,
                "alt_text": image.alt_text,
            }
            for image in post.supporting_images
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _validate_image_artifacts(
    artifact_service: LocalArtifactService,
    artifacts: list[Any],
    post: Any,
) -> list[str]:
    errors: list[str] = []
    expected_count = 1 + len(post.supporting_images)
    if len(artifacts) != expected_count:
        errors.append(
            f"Image artifact count mismatch: expected {expected_count}, got {len(artifacts)}."
        )
    cover_artifact = artifacts[0] if artifacts else None
    errors.extend(
        artifact_service.validate_artifact(
            cover_artifact,
            slug=post.slug,
            filename=COVER_IMAGE_FILENAME,
            content_type=COVER_IMAGE_CONTENT_TYPE,
        )
    )
    for index, supporting_image in enumerate(post.supporting_images, start=1):
        artifact = artifacts[index] if index < len(artifacts) else None
        errors.extend(
            artifact_service.validate_artifact(
                artifact,
                slug=post.slug,
                filename=supporting_image.filename,
                content_type=SUPPORTING_IMAGE_CONTENT_TYPE,
            )
        )
    return errors
