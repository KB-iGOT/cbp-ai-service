"""Publish a test course event to the content_pipeline topic (local/dev only).

    uv run python pipelines/scripts/publish_test_event.py --identifier do_123 --operation-type PUBLISHED
    uv run python pipelines/scripts/publish_test_event.py --identifier do_123 --operation-type UPDATED --version-key 1797577041409
    uv run python pipelines/scripts/publish_test_event.py --identifier do_123 --operation-type RETIRED

Builds a valid event: primaryCategory / courseCategory / contentType = Course and the matching root
status (Live for PUBLISHED / UPDATED, Retired for RETIRED). --status overrides it, to test the DLQ.
The topic defaults to KAFKA_CONTENT_TOPIC."""
import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipelines.common.kafka.producer import build_producer  # noqa: E402
from pipelines.common.settings import PipelineSettings  # noqa: E402

DEFAULT_STATUS = {"PUBLISHED": "Live", "UPDATED": "Live", "RETIRED": "Retired"}


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--identifier", required=True)
    parser.add_argument("--operation-type", required=True, type=str.upper, help="PUBLISHED | UPDATED | RETIRED")
    parser.add_argument("--status", default=None, help="Defaults to Live, or Retired for RETIRED")
    parser.add_argument("--version-key", default=None)
    parser.add_argument("--topic", default=None, help="Defaults to KAFKA_CONTENT_TOPIC")
    args = parser.parse_args()

    settings = PipelineSettings()
    topic = args.topic or settings.KAFKA_CONTENT_TOPIC
    payload = {
        "identifier": args.identifier,
        "operationType": args.operation_type,
        "objectType": "Collection",
        "primaryCategory": "Course",
        "courseCategory": "Course",
        "contentType": "Course",
        "status": args.status or DEFAULT_STATUS.get(args.operation_type, "Live"),
    }
    if args.version_key:
        payload["versionKey"] = args.version_key

    producer = build_producer(settings)
    await producer.start()
    try:
        await producer.send_and_wait(topic, json.dumps(payload).encode(), key=args.identifier.encode())
    finally:
        await producer.stop()
    print(f"Sent to {topic}: {payload}")


if __name__ == "__main__":
    asyncio.run(main())
