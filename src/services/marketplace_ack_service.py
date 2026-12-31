"""
Marketplace licence acknowledgement.

The frontend shows the "Marketplace courses included" pop-up whenever the courses
involved contain marketplace (Free/Paid) courses. The backend enforces it and keeps
an insert-only audit trail in marketplace_acknowledgements:

PLAN_SAVE (CBP plan save/update, one designation)
    | marketplace courses after the change                | result                                    |
    |------------------------------------------------------|-------------------------------------------|
    | none                                                 | no row, cbp_plans.marketplace_ack_id NULL |
    | same set as the current acknowledgement              | no row, pointer unchanged                 |
    | different set, or no current acknowledgement         | ack required (400), new row, pointer set  |

SEND_FOR_APPROVAL (CBP user, several designations)
    Any selected designation with marketplace courses -> ack required (400); one row
    per such designation on every send (shared event_id), referenced by
    approval_request_items.submitter_ack_id.

MDO_PUBLISH is recorded by ai-cbp-mdo-service with the same rules as SEND_FOR_APPROVAL.

Only AI-recommended courses (course embedding table) carry course_type, so manually
added courses (KB search, user added) are never marketplace courses.
"""
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Set

from fastapi import HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.configs import settings
from ..crud.marketplace_acknowledgement import crud_marketplace_acknowledgement
from ..models.marketplace_acknowledgement import AckActorType, AckStage, MarketplaceAcknowledgement

MARKETPLACE_ACK_REQUIRED = "MARKETPLACE_ACK_REQUIRED"
_FREE = "free"
_PAID = "paid"


# ── Who acknowledged ─────────────────────────────────────────────────────────

@dataclass(frozen=True)
class AckActor:
    actor_id: str
    actor_type: str
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None


def cbp_user_actor(user_id: uuid.UUID, request: Optional[Request] = None) -> AckActor:
    """Actor for a CBP portal user, with the caller's IP address and user agent."""
    ip, agent = None, None
    if request is not None:
        forwarded = request.headers.get("X-Forwarded-For")
        ip = forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else None)
        agent = request.headers.get("User-Agent")
    return AckActor(actor_id=str(user_id), actor_type=AckActorType.CBP_USER,
                    ip_address=ip[:64] if ip else None, user_agent=agent)


# ── Marketplace courses ──────────────────────────────────────────────────────

def _course_type(course: Dict[str, Any]) -> str:
    return str(course.get("course_type") or "").strip().lower()


def marketplace_courses(courses: Optional[Iterable[Dict[str, Any]]]) -> Dict[str, str]:
    """Map identifier -> "free"/"paid" for the marketplace courses in a course list."""
    found: Dict[str, str] = {}
    for course in courses or []:
        if not isinstance(course, dict) or not course.get("identifier"):
            continue
        ctype = _course_type(course)
        if ctype in (_FREE, _PAID):
            found[str(course["identifier"])] = ctype
    return found


def summarize(marketplace: Dict[str, str]) -> Dict[str, Any]:
    types = list(marketplace.values())
    return {
        "course_identifiers": sorted(marketplace),
        "marketplace_count": len(types),
        "free_count": types.count(_FREE),
        "paid_count": types.count(_PAID),
    }


def is_current(ack: Optional[MarketplaceAcknowledgement], identifiers: Set[str]) -> bool:
    """True if the acknowledgement covers exactly these courses with the current wording."""
    return (
        ack is not None
        and ack.ack_version == settings.MARKETPLACE_ACK_VERSION
        and set(ack.course_identifiers or []) == identifiers
    )


# ── Errors ───────────────────────────────────────────────────────────────────

@dataclass
class DesignationMarketplace:
    """Marketplace courses of one designation, as shown in the pop-up table."""
    designation_name: Optional[str]
    role_mapping_id: Optional[uuid.UUID]
    marketplace: Dict[str, str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "designation_name": self.designation_name,
            "role_mapping_id": str(self.role_mapping_id) if self.role_mapping_id else None,
            **summarize(self.marketplace),
        }


def ack_required_error(designations: List[DesignationMarketplace]) -> HTTPException:
    """400 listing the marketplace courses per designation plus a total (pop-up table)."""
    total: Dict[str, str] = {}
    for d in designations:
        total.update(d.marketplace)
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "code": MARKETPLACE_ACK_REQUIRED,
            "message": "This plan includes marketplace courses. Please acknowledge that licence "
                       "availability is subject to confirmation by Karmayogi Bharat.",
            "designations": [d.to_dict() for d in designations],
            "total": {"designation_count": len(designations), **summarize(total)},
            # kept for single-designation callers (CBP plan save/update)
            "course_identifiers": sorted(total),
        },
    )


# ── Writing rows ─────────────────────────────────────────────────────────────

def _row(stage: str, actor: AckActor, event_id: uuid.UUID, marketplace: Dict[str, str], **context) -> Dict[str, Any]:
    s = summarize(marketplace)
    return {
        "event_id": event_id,
        "stage": stage,
        "actor_id": actor.actor_id,
        "actor_type": actor.actor_type,
        "ack_version": settings.MARKETPLACE_ACK_VERSION,
        "course_identifiers": s["course_identifiers"],
        "free_count": s["free_count"],
        "paid_count": s["paid_count"],
        "ip_address": actor.ip_address,
        "user_agent": actor.user_agent,
        **context,
    }


@dataclass
class AckDecision:
    """What to store in cbp_plans.marketplace_ack_id."""
    ack_id: Optional[uuid.UUID]
    created: bool


async def apply_plan_ack(
    db: AsyncSession,
    *,
    actor: AckActor,
    cbp_plan_id: uuid.UUID,
    role_mapping_id: uuid.UUID,
    designation_name: Optional[str],
    current_ack_id: Optional[uuid.UUID],
    new_courses: List[Dict[str, Any]],
    acknowledged: bool,
) -> AckDecision:
    """
    PLAN_SAVE: decide and, if needed, insert the acknowledgement for a plan's new courses.
    Runs before the plan is committed; the row is only flushed so it commits (or rolls
    back) together with the plan change.
    """
    marketplace = marketplace_courses(new_courses)
    if not marketplace:
        return AckDecision(ack_id=None, created=False)

    current = await crud_marketplace_acknowledgement.get_by_id(db, current_ack_id)
    if is_current(current, set(marketplace)):
        return AckDecision(ack_id=current.id, created=False)

    if not acknowledged:
        raise ack_required_error([DesignationMarketplace(designation_name, role_mapping_id, marketplace)])

    [ack] = await crud_marketplace_acknowledgement.create_many(db, [
        _row(AckStage.PLAN_SAVE, actor, uuid.uuid4(), marketplace,
             cbp_plan_id=cbp_plan_id, role_mapping_id=role_mapping_id),
    ])
    return AckDecision(ack_id=ack.id, created=True)


@dataclass
class ApprovalItemCourses:
    """One designation of an approval request and the courses it carries."""
    approval_request_item_id: uuid.UUID
    role_mapping_id: Optional[uuid.UUID]
    designation_name: Optional[str]
    courses: List[Dict[str, Any]]


async def record_approval_acks(
    db: AsyncSession,
    *,
    stage: str,
    actor: AckActor,
    approval_request_id: uuid.UUID,
    items: List[ApprovalItemCourses],
    acknowledged: bool,
) -> Dict[uuid.UUID, uuid.UUID]:
    """
    SEND_FOR_APPROVAL: one row per designation with marketplace courses, on every call
    (each send is its own act), all sharing one event_id.

    Returns {approval_request_item_id: ack_id}; empty when no designation has
    marketplace courses (no pop-up, nothing recorded).
    Raises the 400 MARKETPLACE_ACK_REQUIRED when acknowledgement is missing.
    """
    with_marketplace = [(i, marketplace_courses(i.courses)) for i in items]
    with_marketplace = [(i, m) for i, m in with_marketplace if m]
    if not with_marketplace:
        return {}

    if not acknowledged:
        raise ack_required_error([
            DesignationMarketplace(i.designation_name, i.role_mapping_id, m) for i, m in with_marketplace
        ])

    event_id = uuid.uuid4()
    acks = await crud_marketplace_acknowledgement.create_many(db, [
        _row(stage, actor, event_id, m,
             approval_request_id=approval_request_id,
             approval_request_item_id=i.approval_request_item_id,
             role_mapping_id=i.role_mapping_id)
        for i, m in with_marketplace
    ])
    return {ack.approval_request_item_id: ack.id for ack in acks}


# ── Output ───────────────────────────────────────────────────────────────────

def ack_to_dict(ack: Optional[MarketplaceAcknowledgement]) -> Optional[Dict[str, Any]]:
    """JSON-safe summary, used in API responses and the approval snapshot."""
    if ack is None:
        return None
    identifiers = list(ack.course_identifiers or [])
    return {
        "id": str(ack.id),
        "event_id": str(ack.event_id),
        "stage": ack.stage,
        "actor_id": ack.actor_id,
        "actor_type": ack.actor_type,
        "ack_type": ack.ack_type,
        "ack_version": ack.ack_version,
        "acknowledged_at": ack.acknowledged_at.isoformat() if ack.acknowledged_at else None,
        "course_identifiers": identifiers,
        "marketplace_count": len(identifiers),  # not stored: derived from course_identifiers
        "free_count": ack.free_count,
        "paid_count": ack.paid_count,
    }
