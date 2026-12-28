"""One pipeline for KB course events: index on PUBLISHED / UPDATED, remove everywhere on RETIRED.

Event (status and versionKey are at the root; transactionData is not read):

    {
      "identifier": "do_12345",
      "operationType": "PUBLISHED" | "UPDATED" | "RETIRED",
      "objectType": "Collection",
      "primaryCategory": "Course",
      "courseCategory": "Course",
      "contentType": "Course",
      "status": "Live" | "Retired",
      "versionKey": "1797577041409",
      "transactionData": {...}
    }

Nothing on the topic is silently ignored or skipped:

  * A message that fails validation raises InvalidEventError → DLQ, not retried:
    empty / not JSON / not a JSON object; operationType not PUBLISHED, UPDATED or RETIRED;
    identifier missing, a .img draft or not do_<id>; primaryCategory, courseCategory or
    contentType not Course; status not Live (PUBLISHED / UPDATED) or not Retired (RETIRED).
  * PUBLISHED / UPDATED: the event is a trigger. The course is re-read from the KB content read
    API (KB is the source of truth). Not found, not a course or not Live in KB → NonRetryableError
    → DLQ. Retired in KB → its row is deleted. KB older than the event → StaleReadError (retried).
  * RETIRED: the course's embeddings row is deleted, then its entries are removed from
    recommended_courses, suggested_courses, cbp_plans and approval_request_items (references.py).

Several events for the same course in one batch collapse to the latest one (worker dedupe), so a
PUBLISHED followed by RETIRED only runs the retirement.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..common.base_pipeline import BasePipeline
from ..common.course_repository import COURSE_TABLE
from ..common.errors import InvalidEventError, NonRetryableError, StaleReadError
from ..common.schema import ensure_schema
from ..common.types import HandleResult, Outcome
from .indexer import KbCourseIndexer, get_kb_course
from .references import remove_course_references
from .utils import CONTENT_ID_RE, LIVE, RETIRED, is_course, is_older

PUBLISHED = "PUBLISHED"
UPDATED = "UPDATED"
RETIRED_OPERATION = "RETIRED"

# operationType -> the root-level status the event must carry.
EXPECTED_STATUS = {PUBLISHED: LIVE, UPDATED: LIVE, RETIRED_OPERATION: RETIRED}

# Each of these root fields must be exactly "Course".
COURSE_FIELDS = ("primaryCategory", "courseCategory", "contentType")


@dataclass(frozen=True)
class ContentEvent:
    """A parsed course event."""

    identifier: str  # e.g. "do_12345"
    operation_type: str  # PUBLISHED | UPDATED | RETIRED
    status: str  # root "status": Live | Retired
    version: str | None = None  # root "versionKey"


class ContentPipeline(BasePipeline[ContentEvent]):
    name = "content_pipeline"

    def topics(self) -> list[str]:
        return [self.settings.require("KAFKA_CONTENT_TOPIC")]

    async def on_start(self) -> None:
        await ensure_schema(self.ctx.pool, COURSE_TABLE, self.settings.EMBEDDING_OUTPUT_DIMENSIONALITY)
        self.kb_indexer = KbCourseIndexer(self.ctx.pool, COURSE_TABLE, self.ctx.embedder)

    def parse(self, payload: Any) -> ContentEvent:
        """Returns the event. Never returns None: an invalid message raises InvalidEventError,
        which the worker sends straight to the DLQ."""
        if not isinstance(payload, dict):
            raise InvalidEventError(f"expected a JSON object, got {type(payload).__name__}")

        raw_operation = payload.get("operationType")
        operation_type = str(raw_operation or "").strip().upper()
        if operation_type not in EXPECTED_STATUS:
            raise InvalidEventError(f"operationType must be PUBLISHED, UPDATED or RETIRED, got {raw_operation!r}")

        raw_identifier = payload.get("identifier")
        if not isinstance(raw_identifier, str) or not raw_identifier.strip():
            raise InvalidEventError(f"identifier is missing or not a string: {raw_identifier!r}")
        identifier = raw_identifier.strip()
        if identifier.endswith(".img"):
            raise InvalidEventError(f"identifier is a draft image node: {identifier!r}")
        if not CONTENT_ID_RE.match(identifier):
            raise InvalidEventError(f"identifier must look like do_<id>, got {identifier!r}")

        for field in COURSE_FIELDS:
            if payload.get(field) != "Course":
                raise InvalidEventError(f"not a Course: {field} must be 'Course', got {payload.get(field)!r}")

        status = payload.get("status")
        expected = EXPECTED_STATUS[operation_type]
        if status != expected:
            raise InvalidEventError(f"status must be {expected!r} for {operation_type}, got {status!r}")

        version = payload.get("versionKey")
        return ContentEvent(
            identifier=identifier,
            operation_type=operation_type,
            status=status,
            version=str(version) if version not in (None, "") else None,
        )

    def describe(self, event: ContentEvent) -> str:
        return f"{event.identifier} ({event.operation_type})"

    async def handle(self, event: ContentEvent) -> HandleResult:
        if event.operation_type == RETIRED_OPERATION:
            return await self._retire(event)
        return await self._index(event)

    async def _index(self, event: ContentEvent) -> HandleResult:
        content = await get_kb_course(self.ctx.content, event.identifier)  # content read API
        if content is None:
            raise NonRetryableError("not found in KB (content read API returned 404)")

        if not is_course(content):
            raise NonRetryableError(
                "KB content is not a Course: primaryCategory / courseCategory are "
                f"{content.get('primaryCategory')!r} / {content.get('courseCategory')!r}"
            )

        status = content.get("status")
        if status == RETIRED:
            # Retired after this event was emitted; the newer state wins.
            removed = await self.ctx.repository.delete([event.identifier])
            if removed:
                return HandleResult(Outcome.DELETED, f"retired in KB; {removed} row(s) removed")
            return HandleResult(Outcome.UNCHANGED, "retired in KB; not in the table")
        if status != LIVE:
            raise NonRetryableError(f"KB status is {status!r}, expected Live")

        if is_older(content.get("versionKey"), event.version):
            # KB's read cache can briefly serve the previous version; retry with backoff.
            raise StaleReadError(f"KB has versionKey {content.get('versionKey')}, event has {event.version}")

        outcome = await self.kb_indexer.index(content)
        return HandleResult(outcome)

    async def _retire(self, event: ContentEvent) -> HandleResult:
        # 1. Embeddings row first (as in the batch retire script), so a recommendation
        #    run during the cleanup cannot bring the course back.
        removed = await self.ctx.repository.delete([event.identifier])
        # 2. Recommendations, suggestions, plans, approval snapshots (all statuses).
        cleanup = await remove_course_references(self.ctx.pool, event.identifier)
        outcome = Outcome.DELETED if removed or cleanup.rows else Outcome.SKIPPED
        return HandleResult(outcome, f"{COURSE_TABLE} {removed} row(s); references: {cleanup.summary()}")
