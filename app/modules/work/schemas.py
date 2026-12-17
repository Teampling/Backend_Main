from datetime import datetime, time, timezone
from typing import Literal
from zoneinfo import ZoneInfo
from uuid import UUID

from pydantic import BaseModel, ConfigDict, HttpUrl, PrivateAttr, StrictBool, field_validator, model_validator
from pydantic_core import PydanticCustomError
from sqlmodel import SQLModel, Field
from app.shared.enums import WorkState
from app.shared.utils.datetime_utils import to_utc


KST = ZoneInfo("Asia/Seoul")


def day_boundary(value: datetime, *, end: bool) -> datetime:
    local = value.astimezone(KST) if value.tzinfo else value
    return datetime.combine(local.date(), time.max if end else time.min, KST).astimezone(timezone.utc)


def timed_date(value: datetime, explicit_mode: bool) -> datetime:
    # Older clients omit all_day and submit UTC-naive datetimes.
    if explicit_mode and value.tzinfo is None:
        return value.replace(tzinfo=KST).astimezone(timezone.utc)
    return to_utc(value)


class WorkInput(SQLModel):
    model_config = {"extra": "forbid"}

    @field_validator("start_date", "end_date", check_fields=False)
    @classmethod
    def valid_date(cls, value):
        if value is None or not 2 <= value.year <= 9998:
            raise PydanticCustomError("invalid_work", "날짜 범위를 확인해 주세요.")
        return value

    @field_validator("title", "detail", check_fields=False)
    @classmethod
    def valid_text(cls, text, info):
        if text is None or "\x00" in text or (info.field_name == "title" and not text.strip()):
            raise PydanticCustomError("invalid_work", "유효한 내용을 입력해 주세요.")
        return text


class WorkCreateIn(WorkInput):
    all_day: StrictBool = False
    source_message_id: UUID | None = None
    project_id: UUID = Field(description="프로젝트 고유키")
    title: str = Field(max_length=300, description="작업 제목")
    detail: str = Field(max_length=20000, description="작업 내용")
    start_date: datetime = Field(description="작업 시작 일자")
    end_date: datetime = Field(description="작업 종료 일자")
    state: WorkState = Field(default=WorkState.PLANNED, description="작업 상태(planned, doing, done)")
    assignee_ids: list[UUID] = Field(default_factory=list, max_length=100, description="담당자 회원 ID 목록")

    @model_validator(mode="after")
    def validate_dates(self) -> "WorkCreateIn":
        if self.all_day:
            self.start_date = day_boundary(self.start_date, end=False)
            self.end_date = day_boundary(self.end_date, end=True)
        else:
            explicit = "all_day" in self.model_fields_set
            self.start_date = timed_date(self.start_date, explicit)
            self.end_date = timed_date(self.end_date, explicit)
        if self.start_date > self.end_date:
            raise PydanticCustomError("invalid_work", "시작일은 종료일보다 빨라야 해요.")
        return self

    model_config = {
        "json_schema_extra": {
            "example": {
                "project_id": "3e1672cf-8d99-4b1c-9b5e-9c3ece11b089",
                "title": "작업1",
                "detail": "작업1 이에요.",
                "start_date": "2026-02-02T00:00:00",
                "end_date": "2026-02-07T23:59:59",
                "state": "planned"
            }
        }
    }

class WorkUpdateIn(WorkInput):
    # A date-only PATCH may not specify whether the stored work is all-day.
    _local_dates: dict[str, datetime] = PrivateAttr(default_factory=dict)

    def calendar_patch(self, stored_all_day: bool) -> dict:
        patch = self.model_dump(exclude_unset=True)
        if stored_all_day and self.all_day is None:
            patch.update(self._local_dates)
        return patch

    all_day: StrictBool | None = None
    title: str | None = Field(default=None, max_length=300, description="작업 제목")
    detail: str | None = Field(default=None, max_length=20000, description="작업 내용")
    start_date: datetime | None = Field(default=None, description="작업 시작 일자")
    end_date: datetime | None = Field(default=None, description="작업 종료 일자")
    state: WorkState | None = Field(default=None, description="작업 상태(planned, doing, done)")
    assignee_ids: list[UUID] | None = Field(default=None, max_length=100, description="담당자 회원 ID 목록")

    @model_validator(mode="after")
    def validate_dates(self) -> "WorkUpdateIn":
        if not self.model_fields_set or any(getattr(self, k) is None for k in self.model_fields_set):
            raise PydanticCustomError("invalid_work", "변경할 값을 입력해 주세요.")
        for field in ("start_date", "end_date"):
            if field not in self.model_fields_set:
                continue
            value = getattr(self, field)
            if self.all_day is None and value.tzinfo is None:
                self._local_dates[field] = value.replace(tzinfo=KST)
            normalized = (day_boundary(value, end=field == "end_date") if self.all_day
                          else timed_date(value, self.all_day is not None))
            setattr(self, field, normalized)
        if self.start_date and self.end_date:
            if self.start_date > self.end_date:
                raise PydanticCustomError("invalid_work", "시작일은 종료일보다 빨라야 해요.")
        return self

    model_config = {
        "json_schema_extra": {
            "example": {
                "title": "수정된 작업 제목",
                "detail": "수정된 작업 내용",
                "state": "doing"
            }
        }
    }

class WorkOut(SQLModel):
    work_number: int = Field(description="작업 번호")
    review_status: Literal["none", "requested", "changes", "approved"] = "none"
    reviewer_id: UUID | None = None
    comment_count: int = 0
    attachment_count: int = 0
    preview_id: UUID | None = None
    checklist_done: int = 0
    checklist_total: int = 0
    all_day: bool = False
    source_message_id: UUID | None = None
    id: UUID = Field(description="작업 ID")
    project_id: UUID = Field(description="프로젝트 고유키")
    author_id: UUID = Field(description="작성자 고유키")
    title: str = Field(description="작업 제목")
    detail: str = Field(description="작업 내용")
    start_date: datetime = Field(description="작업 시작 일자")
    end_date: datetime = Field(description="작업 종료 일자")
    state: WorkState = Field(description="작업 상태(planned, doing, done)")
    assignee_ids: list[UUID] = Field(default_factory=list, description="담당자 회원 ID 목록")
    created_at: datetime = Field(description="생성 일시")
    updated_at: datetime | None = Field(default=None, description="수정 일시")

    model_config = {
        "json_schema_extra": {
            "example": {
                "id": "5f1672kf-8d99-4b1c-9b5e-9c3ece11b089",
                "project_id": "3e1672cf-8d99-4b1c-9b5e-9c3ece11b089",
                "author_id": "123e4567-e89b-12d3-a456-426614174000",
                "title": "작업1",
                "detail": "작업1 이에요.",
                "start_date": "2026-02-02T00:00:00",
                "end_date": "2026-02-07T23:59:59",
                "state": "planned",
                "created_at": "2026-04-23T10:00:00"
            }
        }
    }


class ReviewMaterial(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_event_id: UUID | None
    attachment_event_id: UUID | None


class ActivityIn(SQLModel):
    model_config = {"extra": "forbid", "str_strip_whitespace": True}
    kind: Literal["comment", "result", "request", "approve", "changes"]
    reviewer_id: UUID | None = None
    review_request_id: UUID | None = None
    expected_material: ReviewMaterial | None = None
    body: str = Field(max_length=4000)
    url: HttpUrl | None = None

    @model_validator(mode="after")
    def validate_event(self):
        if (self.kind == "request") != (self.reviewer_id is not None):
            raise PydanticCustomError("invalid_work", "검토 요청에만 검토자를 지정해 주세요.")
        if (self.kind in ("approve", "changes")) != (self.review_request_id is not None):
            raise PydanticCustomError("invalid_work", "검토 결정에는 검토 요청 ID가 필요해요.")
        if "expected_material" in self.model_fields_set and (self.kind != "request" or self.expected_material is None):
            raise PydanticCustomError("invalid_work", "검토 요청에만 확인한 결과와 첨부 활동을 지정해 주세요.")
        if "\x00" in self.body or not (self.body or self.url or self.kind == "approve"):
            raise PydanticCustomError("invalid_work", "내용 또는 링크가 필요해요.")
        if self.url and (self.url.username or self.url.password):
            raise PydanticCustomError("invalid_work", "인증 정보가 포함된 URL은 사용할 수 없어요.")
        return self


class EventOut(SQLModel):
    id: UUID
    kind: str
    actor_id: UUID
    created_at: datetime
    body: str
    url: str | None = None
    version: int | None = None
    reviewer_id: UUID | None = None
    attachment_id: UUID | None = None
    filename: str | None = None
    content_type: str | None = None


class ChecklistItem(SQLModel):
    model_config = {"extra": "forbid", "str_strip_whitespace": True}
    text: str = Field(min_length=1, max_length=300)
    done: StrictBool

    @field_validator("text")
    @classmethod
    def safe_text(cls, text):
        if "\x00" in text:
            raise PydanticCustomError("invalid_work", "유효하지 않은 내용이에요.")
        return text


class ChecklistOut(ChecklistItem):
    id: UUID


class ChecklistIn(SQLModel):
    model_config = {"extra": "forbid"}
    items: list[ChecklistItem] = Field(max_length=100)
    expected_items: list[ChecklistOut] | None = Field(default=None, max_length=100)


class ActivityOut(SQLModel):
    events: list[EventOut]
    checklist: list[ChecklistOut] = Field(default_factory=list)
    review_request_id: UUID | None = None


class WorkFileOut(SQLModel):
    work_id: UUID
    work_title: str
    attachment_id: UUID
    event_id: UUID
    upload_ordinal: int
    filename: str
    content_type: str
    size_bytes: int
    version: int | None
    created_at: datetime
    approved: bool
    latest: bool
    review_status: Literal["unreviewed", "requested", "changes", "approved", "invalidated"]
