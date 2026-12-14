from uuid import UUID

from sqlalchemy import Column
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel


class SubmissionPlan(SQLModel, table=True):
    __tablename__ = "submission_plans"

    project_id: UUID = Field(primary_key=True, foreign_key="projects.id", ondelete="CASCADE")
    revision: int = Field(default=1)
    plan: dict = Field(sa_column=Column(JSONB, nullable=False))
    confirmations: dict = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    report: dict | None = Field(default=None, sa_column=Column(JSONB))
