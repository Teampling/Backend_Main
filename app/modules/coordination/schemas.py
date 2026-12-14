from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, model_validator
from pydantic_core import PydanticCustomError

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160, pattern=r"^[^\x00]*$")]
Detail = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000, pattern=r"^[^\x00]*$")]


class RequestIn(BaseModel):
    work_id: UUID
    recipient_id: UUID
    kind: Literal["help", "transfer"]
    remaining: Detail
    progress: Detail | None = None
    working_material: Detail | None = None
    next_availability: ShortText | None = None

    @model_validator(mode="after")
    def require_transfer_details(self) -> Self:
        if self.kind == "transfer" and not all((self.progress, self.working_material, self.next_availability)):
            raise PydanticCustomError("transfer_details_required", "진행 상황, 작업 자료, 다음 가능 시간을 입력해 주세요.")
        return self


class RequestDecision(BaseModel):
    action: Literal["accept", "decline", "cancel"]


class OfflineIn(BaseModel):
    title: ShortText
    summary: Detail
    reviewer_id: UUID


class OfflineUpdate(OfflineIn):
    version: int = Field(ge=1)


class OfflineDecision(BaseModel):
    version: int = Field(ge=1)
    action: Literal["confirm", "correct"]
    correction: Detail | None = None

    @model_validator(mode="after")
    def require_correction(self) -> Self:
        if self.action == "correct" and not self.correction:
            raise PydanticCustomError("correction_required", "수정할 내용을 입력해 주세요.")
        return self
