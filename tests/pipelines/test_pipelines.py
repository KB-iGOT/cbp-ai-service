import asyncio
import json
from dataclasses import dataclass

import pytest

from pipelines.common.errors import InvalidEventError, NonRetryableError, StaleReadError
from pipelines.common.types import Outcome
from pipelines.common.worker import PipelineWorker
from pipelines.content_pipeline import pipeline as pipeline_module
from pipelines.content_pipeline.pipeline import ContentEvent, ContentPipeline
from pipelines.content_pipeline.references import CleanupResult, TableResult


class FakeContent:
    """Stands in for the KB content read API: returns the item, or None (404)."""

    def __init__(self, items=None):
        self.items = items or {}
        self.reads = []

    async def read_content(self, identifier, fields=None):
        self.reads.append((identifier, fields))
        return self.items.get(identifier)


class FakeRepository:
    def __init__(self, existing=()):
        self.existing = set(existing)
        self.deleted = []

    async def delete(self, identifiers):
        self.deleted.extend(identifiers)
        hits = self.existing & set(identifiers)
        self.existing -= hits
        return len(hits)


class FakeIndexer:
    def __init__(self):
        self.indexed = []

    async def index(self, course):
        self.indexed.append(course)
        return Outcome.INSERTED


class FakeCtx:
    def __init__(self, settings, content=None, existing=()):
        self.settings = settings
        self.content = content or FakeContent()
        self.repository = FakeRepository(existing)
        self.pool = object()


@dataclass
class Record:
    value: bytes | None
    topic: str = "content-events"
    partition: int = 0
    offset: int = 0
    key: bytes | None = None


class FakeDLQ:
    def __init__(self):
        self.published = []

    async def publish(self, record, error, attempts):
        self.published.append((record.offset, type(error).__name__, attempts))


def course(identifier="do_1", status="Live", version="200", category="Course", level="Beginner"):
    return {"identifier": identifier, "status": status, "versionKey": version, "name": "C",
            "primaryCategory": category, "courseCategory": category, "courseLevel": level}


def kafka_event(identifier="do_1", op="PUBLISHED", status=None, version="200", **overrides):
    """Event as the platform sends it: status and versionKey at the root."""
    if status is None:
        status = "Retired" if str(op).upper() == "RETIRED" else "Live"
    event = {
        "identifier": identifier, "operationType": op, "objectType": "Collection",
        "primaryCategory": "Course", "courseCategory": "Course", "contentType": "Course",
        "status": status, "versionKey": version,
        "transactionData": {"properties": {"status": {"ov": "Processing", "nv": "Live"}}},
    }
    event.update(overrides)
    return event


def make_pipeline(ctx):
    pipeline = ContentPipeline(ctx)
    pipeline.kb_indexer = FakeIndexer()  # normally created in on_start()
    return pipeline


def fake_cleanup(rows):
    calls = []

    async def remove_course_references(pool, identifier):
        calls.append(identifier)
        return CleanupResult({"cbp_plans": TableResult(rows=rows, removed=rows)})

    return remove_course_references, calls


def run(coro):
    return asyncio.run(coro)


def encode(event):
    return json.dumps(event).encode()


# ── parse ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("op, status", [("PUBLISHED", "Live"), ("updated", "Live"), ("RETIRED", "Retired")])
def test_parses_each_operation(settings, op, status):
    event = make_pipeline(FakeCtx(settings)).parse(kafka_event(identifier=" do_1 ", op=op))
    assert event == ContentEvent("do_1", op.upper(), status, "200")


def test_status_and_version_come_from_the_root_not_transaction_data(settings):
    payload = kafka_event(op="UPDATED", version="1797577041409")
    payload["transactionData"] = {"properties": {"status": {"ov": "Live", "nv": "Draft"}}}
    event = make_pipeline(FakeCtx(settings)).parse(payload)
    assert (event.status, event.version) == ("Live", "1797577041409")


def test_version_key_is_optional(settings):
    assert make_pipeline(FakeCtx(settings)).parse(kafka_event(version=None)).version is None


@pytest.mark.parametrize("payload, reason", [
    (["not", "a", "dict"], "expected a JSON object"),
    (kafka_event(op="DELETED"), "operationType must be PUBLISHED, UPDATED or RETIRED"),
    (kafka_event(op=None), "operationType must be PUBLISHED, UPDATED or RETIRED"),
    (kafka_event(identifier=""), "identifier is missing"),
    (kafka_event(identifier=None), "identifier is missing"),
    (kafka_event(identifier=123), "identifier is missing or not a string"),
    (kafka_event(identifier="do_1.img"), "draft image node"),
    (kafka_event(identifier="abc-1"), "must look like do_<id>"),
    (kafka_event(primaryCategory="Resource"), "primaryCategory must be 'Course'"),
    (kafka_event(courseCategory="Program"), "courseCategory must be 'Course'"),
    (kafka_event(contentType="Resource"), "contentType must be 'Course'"),
    (kafka_event(contentType=None), "contentType must be 'Course'"),
    (kafka_event(op="PUBLISHED", status="Draft"), "status must be 'Live' for PUBLISHED"),
    (kafka_event(op="UPDATED", status="Retired"), "status must be 'Live' for UPDATED"),
    (kafka_event(op="RETIRED", status="Live"), "status must be 'Retired' for RETIRED"),
    ({k: v for k, v in kafka_event().items() if k != "status"}, "status must be 'Live' for PUBLISHED, got None"),
])
def test_invalid_message_raises(settings, payload, reason):
    with pytest.raises(InvalidEventError, match=reason):
        make_pipeline(FakeCtx(settings)).parse(payload)


# ── PUBLISHED / UPDATED ──────────────────────────────────────────────────────
def published(identifier="do_1", version="200", op="PUBLISHED"):
    return ContentEvent(identifier, op, "Live", version)


def test_indexes_live_course(settings):
    content = FakeContent({"do_1": course()})
    pipeline = make_pipeline(FakeCtx(settings, content))
    result = run(pipeline.handle(published()))
    assert result.outcome is Outcome.INSERTED
    assert pipeline.kb_indexer.indexed[0]["courseLevel"] == "Beginner"
    identifier, fields = content.reads[0]
    assert identifier == "do_1" and "courseLevel" in fields


def test_not_found_in_kb_goes_to_dlq(settings):
    with pytest.raises(NonRetryableError, match="not found in KB"):
        run(make_pipeline(FakeCtx(settings)).handle(published()))


def test_stale_when_kb_has_older_version(settings):
    pipeline = make_pipeline(FakeCtx(settings, FakeContent({"do_1": course(version="100")})))
    with pytest.raises(StaleReadError):
        run(pipeline.handle(published(version="200")))


def test_non_course_in_kb_goes_to_dlq(settings):
    pipeline = make_pipeline(FakeCtx(settings, FakeContent({"do_1": course(category="Resource")})))
    with pytest.raises(NonRetryableError, match="not a Course"):
        run(pipeline.handle(published(op="UPDATED")))
    assert not pipeline.kb_indexer.indexed


def test_not_live_in_kb_goes_to_dlq(settings):
    pipeline = make_pipeline(FakeCtx(settings, FakeContent({"do_1": course(status="Draft")})))
    with pytest.raises(NonRetryableError, match="KB status is 'Draft'"):
        run(pipeline.handle(published(op="UPDATED")))


def test_update_deletes_if_already_retired_in_kb(settings):
    ctx = FakeCtx(settings, FakeContent({"do_1": course(status="Retired")}), existing={"do_1"})
    pipeline = make_pipeline(ctx)
    assert run(pipeline.handle(published(op="UPDATED"))).outcome is Outcome.DELETED
    assert not pipeline.kb_indexer.indexed


def test_update_retired_in_kb_and_not_in_table_is_unchanged(settings):
    pipeline = make_pipeline(FakeCtx(settings, FakeContent({"do_1": course(status="Retired")})))
    assert run(pipeline.handle(published(op="UPDATED"))).outcome is Outcome.UNCHANGED


# ── RETIRED ──────────────────────────────────────────────────────────────────
def retired(identifier="do_1"):
    return ContentEvent(identifier, "RETIRED", "Retired", "200")


def test_retire_deletes_row_then_references(settings, monkeypatch):
    cleanup, calls = fake_cleanup(rows=2)
    monkeypatch.setattr(pipeline_module, "remove_course_references", cleanup)
    ctx = FakeCtx(settings, existing={"do_1"})
    pipeline = make_pipeline(ctx)
    result = run(pipeline.handle(retired()))
    assert result.outcome is Outcome.DELETED
    assert ctx.repository.deleted == ["do_1"]
    assert calls == ["do_1"]
    assert "cbp_plans 2/2" in result.detail
    assert not ctx.content.reads and not pipeline.kb_indexer.indexed  # no KB call, no embedding


def test_retire_skips_when_nothing_references_course(settings, monkeypatch):
    cleanup, calls = fake_cleanup(rows=0)
    monkeypatch.setattr(pipeline_module, "remove_course_references", cleanup)
    result = run(make_pipeline(FakeCtx(settings)).handle(retired()))
    assert result.outcome is Outcome.SKIPPED
    assert calls == ["do_1"]


# ── worker: routing, DLQ, dedupe ─────────────────────────────────────────────
def test_invalid_messages_go_to_dlq_not_ignored(settings, monkeypatch):
    cleanup, calls = fake_cleanup(rows=1)
    monkeypatch.setattr(pipeline_module, "remove_course_references", cleanup)
    dlq = FakeDLQ()
    ctx = FakeCtx(settings, FakeContent({"do_ok": course(identifier="do_ok")}), existing={"do_gone"})
    worker = PipelineWorker(make_pipeline(ctx), consumer=None, dlq=dlq, settings=settings)
    records = [
        Record(encode(kafka_event(identifier="do_ok")), offset=0),
        Record(encode(kafka_event(identifier="do_gone", op="RETIRED")), offset=1),
        Record(encode(kafka_event(identifier="do_2", op="DELETED")), offset=2),
        Record(encode(kafka_event(identifier="do_3", contentType="Resource")), offset=3),
        Record(encode(kafka_event(identifier="do_4", op="RETIRED", status="Live")), offset=4),
        Record(encode(kafka_event(identifier="do_missing")), offset=5),
        Record(b"not json", offset=6),
        Record(None, offset=7),
    ]
    stats = run(worker.process_records(records))
    assert stats == {"inserted": 1, "deleted": 1, "dead_lettered": 6}
    assert sorted((offset, error) for offset, error, _ in dlq.published) == [
        (2, "InvalidEventError"), (3, "InvalidEventError"), (4, "InvalidEventError"),
        (5, "NonRetryableError"), (6, "InvalidEventError"), (7, "InvalidEventError"),
    ]
    assert all(attempts == 1 for _, _, attempts in dlq.published)  # never retried
    assert calls == ["do_gone"]


def test_latest_event_per_course_wins_in_a_batch(settings, monkeypatch):
    cleanup, calls = fake_cleanup(rows=1)
    monkeypatch.setattr(pipeline_module, "remove_course_references", cleanup)
    ctx = FakeCtx(settings, FakeContent({"do_1": course()}), existing={"do_1"})
    pipeline = make_pipeline(ctx)
    worker = PipelineWorker(pipeline, consumer=None, dlq=FakeDLQ(), settings=settings)
    records = [
        Record(encode(kafka_event(op="PUBLISHED")), offset=0),
        Record(encode(kafka_event(op="UPDATED")), offset=1),
        Record(encode(kafka_event(op="RETIRED")), offset=2),
    ]
    stats = run(worker.process_records(records))
    assert stats == {"superseded": 2, "deleted": 1}
    assert calls == ["do_1"] and not pipeline.kb_indexer.indexed
