from pydantic import BaseModel, Field
from typing import Any, Dict, List
from datetime import datetime
import uuid

_ACK_FIELD_DESCRIPTION = (
    "True when the user ticked the marketplace licence acknowledgement in the pop-up. "
    "Required only when the plan's marketplace (Free/Paid) courses changed."
)

# Schemas for CBP Plan
class CBPPlanSaveRequest(BaseModel):
    """Schema for saving CBP plan with selected courses"""
    role_mapping_id: uuid.UUID = Field(..., description="Role mapping ID")
    recommended_course_id: uuid.UUID = Field(..., description="Role mapping ID")
    course_identifiers: List[str] = Field(..., description="List of selected course identifiers/IDs from recommendations")
    marketplace_acknowledged: bool = Field(False, description=_ACK_FIELD_DESCRIPTION)

class CBPPlanUpdateRequest(BaseModel):
    """Schema for saving CBP plan with selected courses"""
    course_identifiers: List[str] = Field(..., description="List of selected course identifiers/IDs from recommendations")
    marketplace_acknowledged: bool = Field(False, description=_ACK_FIELD_DESCRIPTION)


class CBPPlanDeleteResponse(BaseModel):
    """Schema for CBP plan delete response"""
    message: str = Field(..., description="Delete operation message")
    role_mapping_id: str = Field(..., description="Role mapping ID")
    deleted_count: int = Field(..., description="Number of CBP plans deleted")


class CBPPlanSaveResponse(BaseModel):
    """Schema for CBP plan save response"""
    id: uuid.UUID = Field(..., description="Unique identifier")
    user_id: uuid.UUID = Field(..., description="User ID")
    created_at: datetime = Field(..., description="Creation timestamp")
    updated_at: datetime = Field(..., description="Last update timestamp")
    selected_courses: List[Dict[str, Any]] = Field(..., description="Selected course details")

    class Config:
        from_attributes = True
        json_encoders = {
            datetime: lambda v: v.isoformat(),
            uuid.UUID: lambda v: str(v)
        }
