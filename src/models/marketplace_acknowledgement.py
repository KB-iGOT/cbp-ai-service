from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.sql import func
import uuid

from ..core.database import Base


class AckStage:
    """Where the marketplace acknowledgement was given."""
    PLAN_SAVE = "PLAN_SAVE"                      # CBP user saves/updates a designation's CBP plan
    SEND_FOR_APPROVAL = "SEND_FOR_APPROVAL"      # CBP user sends designations for MDO approval
    MDO_PUBLISH = "MDO_PUBLISH"                  # MDO user approves & publishes (ai-cbp-mdo-service)


class AckActorType:
    CBP_USER = "CBP_USER"
    MDO_USER = "MDO_USER"


class MarketplaceAcknowledgement(Base):
    """
    Insert-only audit trail of marketplace licence acknowledgements, for all stages.

    One row per designation; rows written by one tick of the acknowledgement share
    an event_id (e.g. send for approval of 3 designations -> 3 rows, 1 event_id).
    Rows are never updated or deleted. The current acknowledgement is referenced from
    cbp_plans.marketplace_ack_id and approval_request_items.submitter_ack_id /
    publisher_ack_id.

    No foreign keys to plans or requests on purpose: the audit record must survive
    plans being deleted and requests being revoked. ai-cbp-mdo-service mirrors this
    table (MDO_PUBLISH rows); keep both definitions in sync.
    """
    __tablename__ = "marketplace_acknowledgements"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, nullable=False)
    event_id = Column(UUID(as_uuid=True), nullable=False, index=True,
                      comment="Groups the rows written by one acknowledgement tick")
    stage = Column(String(30), nullable=False, comment="PLAN_SAVE | SEND_FOR_APPROVAL | MDO_PUBLISH")

    actor_id = Column(String(255), nullable=False, index=True,
                      comment="CBP users.user_id, or the MDO user's iGOT user id")
    actor_type = Column(String(20), nullable=False, comment="CBP_USER | MDO_USER")

    role_mapping_id = Column(UUID(as_uuid=True), nullable=True)
    cbp_plan_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    approval_request_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    approval_request_item_id = Column(UUID(as_uuid=True), nullable=True, index=True)

    ack_type = Column(String(50), nullable=False, default="MARKETPLACE_LICENCE")
    ack_version = Column(String(20), nullable=False,
                         comment="Version of the acknowledgement wording shown by the frontend")

    course_identifiers = Column(JSONB, nullable=False, default=list,
                                comment="Marketplace course identifiers acknowledged")
    free_count = Column(Integer, nullable=False, default=0)
    paid_count = Column(Integer, nullable=False, default=0)

    ip_address = Column(String(64), nullable=True)
    user_agent = Column(Text, nullable=True)

    acknowledged_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    def __repr__(self):
        return (
            f"<MarketplaceAcknowledgement(id={self.id}, stage={self.stage}, "
            f"actor={self.actor_type}:{self.actor_id}, courses={self.course_identifiers})>"
        )
