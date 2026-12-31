import uuid
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from ..models.marketplace_acknowledgement import MarketplaceAcknowledgement


class CRUDMarketplaceAcknowledgement:
    """Insert-only access to marketplace_acknowledgements (rows are never updated or deleted)."""

    async def get_by_id(self, db: AsyncSession, ack_id: Optional[uuid.UUID]) -> Optional[MarketplaceAcknowledgement]:
        if not ack_id:
            return None
        result = await db.execute(select(MarketplaceAcknowledgement).where(MarketplaceAcknowledgement.id == ack_id))
        return result.scalars().first()

    async def get_by_ids(self, db: AsyncSession, ack_ids: Iterable[Optional[uuid.UUID]]) -> Dict[uuid.UUID, MarketplaceAcknowledgement]:
        ids = [i for i in set(ack_ids) if i]
        if not ids:
            return {}
        result = await db.execute(select(MarketplaceAcknowledgement).where(MarketplaceAcknowledgement.id.in_(ids)))
        return {ack.id: ack for ack in result.scalars().all()}

    async def create_many(self, db: AsyncSession, rows: List[Dict[str, Any]]) -> List[MarketplaceAcknowledgement]:
        """
        Add rows and flush them, without committing: the caller commits them in the
        same transaction as the plan / approval request change they belong to.
        """
        acks = [MarketplaceAcknowledgement(id=uuid.uuid4(), **row) for row in rows]
        db.add_all(acks)
        await db.flush()
        return acks


crud_marketplace_acknowledgement = CRUDMarketplaceAcknowledgement()
