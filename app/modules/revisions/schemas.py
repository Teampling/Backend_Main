from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from app.modules.work.schemas import EventOut

PageNumber = Annotated[int, Field(strict=True, ge=1, le=100_000)]
Region = Annotated[str, Field(min_length=1, max_length=160, pattern=r"^[^\x00]*$")]
RequestedChange = Annotated[str, Field(min_length=1, max_length=2000, pattern=r"^[^\x00]*$")]
ChangedLocation = Annotated[str, Field(min_length=1, max_length=400, pattern=r"^[^\x00]*$")]
Status = Literal["open", "responded", "resolved"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CreateIssue(Input):
    source_event_id: UUID
    expected_head_id: UUID
    owner_id: UUID
    page: PageNumber
    region: Region
    requested_change: RequestedChange
    required: bool = Field(default=True, strict=True)


class Respond(Input):
    action: Literal["respond"]
    revision: int = Field(strict=True, ge=1)
    response_event_id: UUID
    response_page: PageNumber
    changed_location: ChangedLocation


class ReviewDecision(Input):
    action: Literal["resolve", "reopen"]
    revision: int = Field(strict=True, ge=1)


class TransferOwner(Input):
    action: Literal["transfer_owner"]
    revision: int = Field(strict=True, ge=1)
    owner_id: UUID


UpdateIssue = Annotated[Respond | ReviewDecision | TransferOwner, Field(discriminator="action")]


class IssueOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    reviewer_id: UUID
    owner_id: UUID
    page: int
    region: str
    requested_change: str
    required: bool
    status: Status
    revision: int
    response_page: int | None
    changed_location: str | None
    created_at: datetime
    source: EventOut
    response: EventOut | None
