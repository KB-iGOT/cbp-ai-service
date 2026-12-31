"""
Marketplace licence acknowledgement rules (src/services/marketplace_ack_service.py).

The CRUD is replaced by an in-memory fake, so no database is needed.
PLAN_SAVE: a new row only when the plan's marketplace (Free/Paid) courses change.
SEND_FOR_APPROVAL: a row per designation with marketplace courses on every send.
"""
import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.core.configs import settings
from src.models.marketplace_acknowledgement import AckActorType, AckStage
from src.services import marketplace_ack_service as svc

X = {"identifier": "do_x"}                                  # iGOT course, no course_type
Y = {"identifier": "do_y", "course_type": None}             # iGOT course
MANUAL = {"identifier": "do_m", "courseType": "Paid"}        # manually added: never marketplace
A = {"identifier": "do_a", "course_type": "Paid"}
B = {"identifier": "do_b", "course_type": "Free"}
C = {"identifier": "do_c", "course_type": "paid"}

ACTOR = svc.AckActor(actor_id=str(uuid.uuid4()), actor_type=AckActorType.CBP_USER,
                     ip_address="10.0.0.1", user_agent="pytest")


class FakeAckCrud:
    """In-memory stand-in for crud_marketplace_acknowledgement."""

    def __init__(self):
        self.rows = {}

    async def get_by_id(self, db, ack_id):
        return self.rows.get(ack_id)

    async def create_many(self, db, rows):
        acks = []
        for row in rows:
            defaults = {"cbp_plan_id": None, "role_mapping_id": None,
                        "approval_request_id": None, "approval_request_item_id": None}
            ack = SimpleNamespace(id=uuid.uuid4(), ack_type="MARKETPLACE_LICENCE",
                                  acknowledged_at=datetime.now(timezone.utc), **{**defaults, **row})
            self.rows[ack.id] = ack
            acks.append(ack)
        return acks


@pytest.fixture
def crud(monkeypatch):
    fake = FakeAckCrud()
    monkeypatch.setattr(svc, "crud_marketplace_acknowledgement", fake)
    return fake


@pytest.fixture
def plan():
    """Mutable stand-in for a cbp_plans row (only the pointer matters here)."""
    return SimpleNamespace(id=uuid.uuid4(), role_mapping_id=uuid.uuid4(), marketplace_ack_id=None)


def apply(plan, courses, acknowledged=True):
    """Run the PLAN_SAVE rule like the save/update endpoints do and move the plan's pointer."""
    decision = asyncio.run(svc.apply_plan_ack(
        None,
        actor=ACTOR,
        cbp_plan_id=plan.id,
        role_mapping_id=plan.role_mapping_id,
        designation_name="Director",
        current_ack_id=plan.marketplace_ack_id,
        new_courses=courses,
        acknowledged=acknowledged,
    ))
    plan.marketplace_ack_id = decision.ack_id
    return decision


def pointed_ids(crud, plan):
    ack = crud.rows.get(plan.marketplace_ack_id)
    return ack.course_identifiers if ack else None


# ── marketplace_courses ──────────────────────────────────────────────────────

def test_marketplace_courses_detects_free_and_paid_case_insensitively():
    assert svc.marketplace_courses([X, Y, A, B, C]) == {"do_a": "paid", "do_b": "free", "do_c": "paid"}


def test_manually_added_courses_are_never_marketplace():
    assert svc.marketplace_courses([MANUAL, X]) == {}


def test_marketplace_courses_skips_bad_entries():
    assert svc.marketplace_courses([None, "do_a", {"course_type": "Paid"}, {}]) == {}
    assert svc.marketplace_courses(None) == {}


# ── actor ────────────────────────────────────────────────────────────────────

def test_cbp_user_actor_reads_forwarded_ip_and_user_agent():
    request = SimpleNamespace(headers={"X-Forwarded-For": "1.2.3.4, 10.0.0.1", "User-Agent": "Chrome"},
                              client=SimpleNamespace(host="127.0.0.1"))
    actor = svc.cbp_user_actor(uuid.UUID(int=1), request)
    assert (actor.actor_type, actor.ip_address, actor.user_agent) == ("CBP_USER", "1.2.3.4", "Chrome")
    assert actor.actor_id == str(uuid.UUID(int=1))


def test_cbp_user_actor_falls_back_to_client_host():
    request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))
    actor = svc.cbp_user_actor(uuid.UUID(int=1), request)
    assert (actor.ip_address, actor.user_agent) == ("127.0.0.1", None)
    assert svc.cbp_user_actor(uuid.UUID(int=1)).ip_address is None


# ── PLAN_SAVE: agreed scenario flow ─────────────────────────────────────────

def test_full_plan_scenario_flow(crud, plan):
    d = apply(plan, [X, A, B])                                   # 1. create X, A, B -> row 1 [A, B]
    assert d.created and pointed_ids(crud, plan) == ["do_a", "do_b"]

    d = apply(plan, [X, A])                                      # 2. remove B -> row 2 [A]
    assert d.created and pointed_ids(crud, plan) == ["do_a"]

    d = apply(plan, [X], acknowledged=False)                     # 3. remove A -> pointer NULL
    assert not d.created and plan.marketplace_ack_id is None

    d = apply(plan, [X, B])                                      # 4. add B -> row 3 [B]
    assert d.created and pointed_ids(crud, plan) == ["do_b"]

    before = plan.marketplace_ack_id                             # 5. iGOT / manual only -> no row
    d = apply(plan, [X, Y, MANUAL, B])
    assert not d.created and plan.marketplace_ack_id == before

    d = apply(plan, [X, Y, A, B])                                # 6. add A back -> row 4 [A, B]
    assert d.created and pointed_ids(crud, plan) == ["do_a", "do_b"]

    assert len(crud.rows) == 4
    assert {r.stage for r in crud.rows.values()} == {AckStage.PLAN_SAVE}
    assert len({r.event_id for r in crud.rows.values()}) == 4    # each tick its own event


def test_plan_row_fields(crud, plan):
    apply(plan, [C, X, B, A])
    ack = crud.rows[plan.marketplace_ack_id]
    assert ack.course_identifiers == ["do_a", "do_b", "do_c"]
    assert (ack.free_count, ack.paid_count) == (1, 2)
    assert (ack.cbp_plan_id, ack.role_mapping_id) == (plan.id, plan.role_mapping_id)
    assert (ack.actor_id, ack.actor_type) == (ACTOR.actor_id, "CBP_USER")
    assert (ack.ip_address, ack.user_agent) == ("10.0.0.1", "pytest")
    assert ack.ack_version == settings.MARKETPLACE_ACK_VERSION
    assert ack.approval_request_id is None


def test_course_removed_then_added_back_needs_new_row(crud, plan):
    apply(plan, [A])
    apply(plan, [X], acknowledged=False)
    assert apply(plan, [A]).created and len(crud.rows) == 2


def test_plan_changed_set_without_ack_returns_400_and_writes_nothing(crud, plan):
    apply(plan, [A])
    before = plan.marketplace_ack_id
    with pytest.raises(HTTPException) as exc:
        apply(plan, [A, C], acknowledged=False)
    detail = exc.value.detail
    assert exc.value.status_code == 400 and detail["code"] == svc.MARKETPLACE_ACK_REQUIRED
    assert detail["course_identifiers"] == ["do_a", "do_c"]
    assert detail["designations"][0]["designation_name"] == "Director"
    assert detail["total"] == {"designation_count": 1, "course_identifiers": ["do_a", "do_c"],
                               "marketplace_count": 2, "free_count": 0, "paid_count": 2}
    assert plan.marketplace_ack_id == before and len(crud.rows) == 1


def test_plan_unchanged_set_and_no_marketplace_need_no_flag(crud, plan):
    assert apply(plan, [X, Y, MANUAL], acknowledged=False).ack_id is None
    apply(plan, [A, B])
    assert not apply(plan, [B, A, X], acknowledged=False).created
    assert len(crud.rows) == 1


def test_plan_saved_before_feature_needs_ack_once(crud, plan):
    with pytest.raises(HTTPException):
        apply(plan, [A], acknowledged=False)
    assert apply(plan, [A]).created
    assert not apply(plan, [A], acknowledged=False).created


def test_new_ack_version_needs_fresh_ack(crud, plan, monkeypatch):
    apply(plan, [A])
    monkeypatch.setattr(settings, "MARKETPLACE_ACK_VERSION", "V2")
    with pytest.raises(HTTPException):
        apply(plan, [A], acknowledged=False)
    assert apply(plan, [A]).created and crud.rows[plan.marketplace_ack_id].ack_version == "V2"


# ── SEND_FOR_APPROVAL ────────────────────────────────────────────────────────

def _items(*course_lists):
    return [svc.ApprovalItemCourses(approval_request_item_id=uuid.uuid4(), role_mapping_id=uuid.uuid4(),
                                    designation_name=f"Designation {n}", courses=courses)
            for n, courses in enumerate(course_lists, start=1)]


def send(items, acknowledged=True, request_id=None):
    return asyncio.run(svc.record_approval_acks(
        None, stage=AckStage.SEND_FOR_APPROVAL, actor=ACTOR,
        approval_request_id=request_id or uuid.uuid4(), items=items, acknowledged=acknowledged,
    ))


def test_send_without_marketplace_records_nothing(crud):
    assert send(_items([X], [Y, MANUAL]), acknowledged=False) == {}
    assert crud.rows == {}


def test_send_without_ack_returns_per_designation_breakdown(crud):
    items = _items([X, A, B, C], [Y], [B])
    with pytest.raises(HTTPException) as exc:
        send(items, acknowledged=False)
    detail = exc.value.detail
    assert detail["code"] == svc.MARKETPLACE_ACK_REQUIRED
    assert [d["designation_name"] for d in detail["designations"]] == ["Designation 1", "Designation 3"]
    assert [(d["marketplace_count"], d["free_count"], d["paid_count"]) for d in detail["designations"]] == [(3, 1, 2), (1, 1, 0)]
    # total counts distinct courses across designations (B appears in both)
    assert (detail["total"]["designation_count"], detail["total"]["marketplace_count"]) == (2, 3)
    assert crud.rows == {}


def test_send_writes_one_row_per_marketplace_designation_with_shared_event(crud):
    request_id = uuid.uuid4()
    items = _items([X, A, B], [Y], [B])
    ack_ids = send(items, request_id=request_id)

    assert set(ack_ids) == {items[0].approval_request_item_id, items[2].approval_request_item_id}
    rows = [crud.rows[a] for a in ack_ids.values()]
    assert {r.stage for r in rows} == {AckStage.SEND_FOR_APPROVAL}
    assert len({r.event_id for r in rows}) == 1
    assert {r.approval_request_id for r in rows} == {request_id}
    first = crud.rows[ack_ids[items[0].approval_request_item_id]]
    assert first.course_identifiers == ["do_a", "do_b"] and first.role_mapping_id == items[0].role_mapping_id
    assert first.cbp_plan_id is None


def test_every_send_writes_new_rows_even_if_unchanged(crud):
    items = _items([A])
    first = send(items)
    second = send(items)
    assert first != second and len(crud.rows) == 2
    assert len({r.event_id for r in crud.rows.values()}) == 2


# ── ack_to_dict (API responses + approval snapshot) ──────────────────────────

def test_ack_to_dict(crud, plan):
    assert svc.ack_to_dict(None) is None
    apply(plan, [A, B])
    data = svc.ack_to_dict(crud.rows[plan.marketplace_ack_id])
    assert data["id"] == str(plan.marketplace_ack_id)
    assert (data["stage"], data["actor_type"], data["actor_id"]) == ("PLAN_SAVE", "CBP_USER", ACTOR.actor_id)
    assert data["course_identifiers"] == ["do_a", "do_b"]
    assert (data["marketplace_count"], data["free_count"], data["paid_count"]) == (2, 1, 1)
    assert isinstance(data["acknowledged_at"], str) and data["event_id"]
    assert "ip_address" not in data and "user_agent" not in data   # not exposed in API responses
