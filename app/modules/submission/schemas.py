import unicodedata
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .rules import MAX_FILE_BYTES

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\x00]*$")]
Token = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Condition(Input):
    id: UUID
    label: Text = Field(max_length=200)
    kind: Literal["team", "individual", "file", "link"]
    work_id: UUID | None = None
    event_id: UUID | None = None
    filename: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)] | None = None
    format: Literal["pdf", "png", "jpg", "jpeg", "webp"] | None = None
    max_bytes: int | None = Field(default=None, ge=1, le=MAX_FILE_BYTES)

    @model_validator(mode="after")
    def validate_fields(self):
        if (self.work_id is None) != (self.event_id is None):
            raise ValueError("작업과 결과를 함께 선택해 주세요.")
        if self.work_id and self.kind not in {"file", "link"}:
            raise ValueError("파일과 링크 조건에만 작업 결과를 연결할 수 있어요.")
        if self.kind != "file" and any((self.filename, self.format, self.max_bytes)):
            raise ValueError("파일 조건에만 파일 규격을 지정할 수 있어요.")
        if self.filename:
            if any(c in "/\\" or unicodedata.category(c).startswith("C") for c in self.filename):
                raise ValueError("파일 이름을 확인해 주세요.")
            self.filename = unicodedata.normalize("NFC", self.filename)
        return self


class Plan(Input):
    source: Text = Field(max_length=20000)
    source_verified: Literal[True]
    deadline: AwareDatetime
    submitter_id: UUID
    backup_id: UUID | None = None
    destination: Text = Field(max_length=500)
    conditions: list[Condition] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def unique_values(self):
        if self.submitter_id == self.backup_id:
            raise ValueError("제출 담당자와 예비 담당자는 다른 팀원이어야 해요.")
        if len({condition.id for condition in self.conditions}) != len(self.conditions):
            raise ValueError("같은 조건이 중복되어 있어요.")
        return self


class SavePlan(Plan):
    revision: int = Field(ge=0)


class Confirmation(Input):
    token: Token
    confirmed: bool


class ReportIn(Input):
    token: Token
    note: Text = Field(max_length=1000)


class Report(BaseModel):
    actor_id: UUID
    created_at: datetime
    note: str
    current: bool


class Check(BaseModel):
    id: UUID
    issue: str | None
    token: Token
    can_confirm: bool
    confirmed_by_me: bool
    confirmed_count: int
    required_count: int


class Candidate(BaseModel):
    work_id: UUID
    title: str
    event_id: UUID
    kind: Literal["file", "link"]
    filename: str | None
    url: str | None
    size: int | None
    version: int | None
    issue: str | None


class Status(BaseModel):
    plan: Plan | None
    revision: int
    can_edit: bool
    can_report: bool
    can_download: bool
    ready: bool
    snapshot: Token
    members: list[UUID]
    checks: list[Check]
    candidates: list[Candidate]
    report: Report | None
