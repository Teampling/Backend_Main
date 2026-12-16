from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.member.models import Member
from app.modules.project.models import Project, ProjectMember
from app.modules.revisions.models import pending_required
from app.modules.work.models import Work, WorkAttachment, WorkEvent

from .models import SubmissionPlan
from .rules import MAX_ZIP_BYTES, MAX_ZIP_FILES, Evidence, Review, evidence_issue, fingerprint, safe_url
from .schemas import Candidate, Check, Plan, Report, Status


def stale() -> AppError:
    return AppError(409, "STALE_SUBMISSION", "제출 정보나 작업 결과가 변경되었습니다. 새로고침 후 다시 확인하세요.")


async def load_evidence(session: AsyncSession, project_id: UUID, blocked: set[UUID]) -> dict[
    tuple[str, str], tuple[Candidate, Evidence]
]:
    latest = (select(WorkEvent.id.label("event_id"), func.row_number().over(
        partition_by=(WorkEvent.work_id, WorkEvent.kind),
        order_by=(WorkEvent.created_at.desc(), WorkEvent.id.desc()),
    ).label("rank")).join(Work, Work.id == WorkEvent.work_id)
        .where(Work.project_id == project_id, Work.is_deleted.is_(False),
               WorkEvent.kind.in_(("attachment", "result", "request", "approve", "changes"))).subquery())
    query = (select(Work.id, Work.title, Work.review_status, Work.reviewer_id, WorkEvent,
                    func.octet_length(WorkAttachment.data).label("file_size"))
             .select_from(Work)
             .join(WorkEvent, WorkEvent.work_id == Work.id)
             .join(latest, and_(latest.c.event_id == WorkEvent.id, latest.c.rank == 1))
             .outerjoin(WorkAttachment, and_(WorkEvent.kind == "attachment",
                                            WorkAttachment.id == WorkEvent.attachment_id,
                                            WorkAttachment.work_id == Work.id))
             .order_by(Work.title, Work.id))
    grouped = {}
    for row in (await session.execute(query)).all():
        grouped.setdefault(row.id, {})[row.WorkEvent.kind] = row

    def order(event):
        return event.created_at, event.id

    entries = {}
    for rows in grouped.values():
        result_row = rows.get("result")
        result = result_row.WorkEvent if result_row else None
        version = result.version if result else None
        request_row, approval_row, change_row = (rows.get(kind) for kind in ("request", "approve", "changes"))
        review = None
        if request_row and approval_row and approval_row.review_status == "approved" and approval_row.id not in blocked:
            request, approval = request_row.WorkEvent, approval_row.WorkEvent
            if (order(approval) > order(request) and approval.version == request.version
                    and request.reviewer_id == approval.actor_id == approval_row.reviewer_id
                    and (not change_row or order(approval) > order(change_row.WorkEvent))):
                review = Review(str(request.id), str(approval.id), request.version,
                                str(request.attachment_id) if request.attachment_id else None, request.url)

        for event_kind, kind in (("attachment", "file"), ("result", "link")):
            row = rows.get(event_kind)
            if not row:
                continue
            event = row.WorkEvent
            url = event.url if kind == "link" else None
            if kind == "link" and not safe_url(url):
                continue
            evidence = Evidence(str(event.id), kind, str(event.actor_id), str(event.id), version,
                                str(event.attachment_id) if event.attachment_id else None,
                                event.filename, event.content_type, row.file_size, url, review)
            candidate = Candidate(work_id=row.id, title=row.title, event_id=event.id, kind=kind,
                                  filename=event.filename, url=url, size=row.file_size,
                                  version=version, issue=evidence_issue(evidence, {}))
            entries[(str(row.id), kind)] = (candidate, evidence)
    return entries


@dataclass
class Evaluation:
    status: Status
    valid_confirmations: dict
    files: dict[UUID, Evidence]


def evaluate(*, project_id: UUID, plan: Plan | None, revision: int, confirmations: dict, report: dict | None,
             entries: dict, members: dict[str, str], actor: str, leader: str, required_pending: bool = False) -> Evaluation:
    checks = []
    snapshot_checks = []
    valid_confirmations = {}
    files = {}
    config = plan.model_dump(mode="json") if plan else {}
    for condition in config.get("conditions", []):
        key, kind = condition["id"], condition["kind"]
        entry = entries.get((condition["work_id"], kind))
        evidence = entry[1] if entry else None
        if kind in {"file", "link"}:
            issue = ("superseded" if evidence and evidence.id != condition["event_id"]
                     else evidence_issue(evidence, condition))
        else:
            issue = None
        token = fingerprint(condition, evidence)
        expected = len(members) if kind == "individual" else 1
        can_confirm = kind != "file" and issue is None and (kind != "link" or evidence.owner != actor)
        records = {}
        if kind != "file" and issue is None:
            records = {member: record for member, record in confirmations.get(key, {}).items()
                       if member in members and (kind != "link" or member != evidence.owner)
                       and record["proof"] == fingerprint(token, members[member])}
        if records:
            valid_confirmations[key] = records
        accepted = {member: record["version"] for member, record in records.items() if record["checked"]}
        snapshot_checks.append((token, accepted))
        count = int(issue is None) if kind == "file" else min(expected, len(accepted))
        checks.append(Check(id=key, issue=issue or ("confirmation" if count < expected else None),
                            token=fingerprint(str(project_id), token, actor, members[actor], records.get(actor)),
                            can_confirm=can_confirm, confirmed_by_me=actor in accepted,
                            confirmed_count=count, required_count=expected))
        if kind == "file" and issue is None:
            files[UUID(evidence.attachment_id)] = evidence

    roles = [config.get("submitter_id"), config.get("backup_id")]
    ready = bool(checks) and not required_pending and not any(check.issue for check in checks) and all(
        role in members for role in roles if role
    )
    snapshot = fingerprint(str(project_id), revision, config, members, snapshot_checks)
    current = bool(report and report["snapshot"] == snapshot and ready)
    status = Status(plan=plan, revision=revision, can_edit=actor == leader,
                    can_report=ready and actor in roles and not current,
                    can_download=bool(files) and not required_pending and all(check.issue is None for condition, check in
                        zip(config.get("conditions", []), checks) if condition["kind"] == "file")
                        and len(files) <= MAX_ZIP_FILES
                        and sum(item.size for item in files.values()) <= MAX_ZIP_BYTES,
                    ready=ready, snapshot=snapshot, members=list(members), checks=checks,
                    candidates=[entry[0] for entry in entries.values()],
                    report=Report(**report, current=current) if report else None)
    return Evaluation(status, valid_confirmations, files)


class Submission:
    def __init__(self, session: AsyncSession, project_id: UUID, actor_id: UUID):
        self.session = session
        self.project_id = project_id
        self.actor = str(actor_id)
        self.blocked: set[UUID] = set()

    async def load(self, extra_work_ids=()):
        # Project serializes checklist writes, and work rows serialize with work activity mutations.
        project = await self.session.scalar(select(Project).where(
            Project.id == self.project_id, Project.is_deleted.is_(False),
        ).with_for_update(key_share=True))
        if project is None:
            raise AppError.not_found("프로젝트")
        self.leader = str(project.leader_id)
        memberships = (await self.session.execute(select(ProjectMember.member_id, ProjectMember.joined_at)
            .where(ProjectMember.project_id == project.id)
            .order_by(ProjectMember.member_id).with_for_update(read=True))).all()
        joined_at = dict(memberships)
        # Shared locks block account updates while allowing foreign-key checks.
        active_members = (await self.session.execute(select(Member.id).where(
            Member.id.in_(sorted(joined_at.keys() | {project.leader_id})),
            Member.is_deleted.is_(False),
        ).order_by(Member.id).with_for_update(read=True))).scalars()
        self.members = {
            str(member): "leader" if member == project.leader_id else joined_at[member].isoformat()
            for member in active_members
        }
        if self.actor not in self.members:
            raise AppError.forbidden("프로젝트 참여자만 제출 체크리스트를 이용할 수 있습니다.")
        self.row = await self.session.get(SubmissionPlan, project.id)
        ids = set(extra_work_ids)
        if self.row:
            ids.update(UUID(item["work_id"]) for item in self.row.plan["conditions"] if item["work_id"])
        if ids:
            await self.session.execute(select(Work.id).where(
                Work.project_id == project.id, Work.id.in_(ids),
            ).order_by(Work.id).with_for_update())
        self.blocked = set(await self.session.scalars(select(Work.id).where(
            Work.project_id == project.id, Work.is_deleted.is_(False), pending_required(Work.id),
        )))
        self.entries = await load_evidence(self.session, project.id, self.blocked)
        return self

    def evaluate(self) -> Evaluation:
        row = self.row
        plan = Plan.model_validate(row.plan) if row else None
        # ZIPs can normally precede manual confirmations, but not outstanding corrections
        # for any linked work (including a different work linked as a URL).
        required_pending = bool(plan and any(item.work_id in self.blocked for item in plan.conditions))
        return evaluate(project_id=self.project_id, plan=plan, required_pending=required_pending,
                        revision=row.revision if row else 0, confirmations=row.confirmations if row else {},
                        report=row.report if row else None, entries=self.entries, members=self.members,
                        actor=self.actor, leader=self.leader)

    def save(self, data: Plan, revision: int):
        if self.actor != self.leader:
            raise AppError.forbidden("팀장만 제출 조건을 저장할 수 있습니다.")
        if revision != (self.row.revision if self.row else 0):
            raise stale()
        if any(str(role) not in self.members for role in (data.submitter_id, data.backup_id) if role):
            raise AppError.bad_request("현재 프로젝트 참여자를 제출 담당자로 선택하세요.")
        plan = data.model_dump(mode="json")
        if self.row and self.row.plan == plan:
            return
        previous = {item["id"]: (item["work_id"], item["event_id"], item["kind"])
                    for item in self.row.plan["conditions"]} if self.row else {}
        for item in plan["conditions"]:
            selection = (item["work_id"], item["event_id"], item["kind"])
            if item["event_id"] and previous.get(item["id"]) != selection:
                entry = self.entries.get((item["work_id"], item["kind"]))
                if not entry or entry[1].id != item["event_id"]:
                    raise AppError.bad_request("현재 프로젝트의 최신 작업 결과를 선택하세요.")
        if self.row is None:
            self.row = SubmissionPlan(project_id=self.project_id, plan=plan)
            self.session.add(self.row)
        else:
            self.row.plan = plan
            self.row.revision += 1
        self.row.confirmations = self.evaluate().valid_confirmations

    def confirm(self, condition_id: UUID, token: str, confirmed: bool):
        evaluation = self.evaluate()
        check = next((check for check in evaluation.status.checks if check.id == condition_id), None)
        if not check or check.token != token:
            raise stale()
        if not check.can_confirm:
            if check.issue not in {None, "confirmation"}:
                raise stale()
            raise AppError.forbidden("본인의 개별 조건이나 확인 가능한 팀 조건만 변경할 수 있습니다.")
        if confirmed == check.confirmed_by_me:
            return
        values = evaluation.valid_confirmations
        key = str(condition_id)
        condition = next(item for item in self.row.plan["conditions"] if item["id"] == key)
        entry = self.entries.get((condition["work_id"], condition["kind"]))
        proof = fingerprint(fingerprint(condition, entry[1] if entry else None), self.members[self.actor])
        values.setdefault(key, {})[self.actor] = {"proof": proof, "checked": confirmed, "version": str(uuid4())}
        self.row.confirmations = values

    def report(self, token: str, note: str):
        status = self.evaluate().status
        if status.snapshot != token or not status.ready:
            raise stale()
        if status.report and status.report.current:
            raise AppError(409, "SUBMISSION_REPORTED", "현재 체크리스트에 대한 제출 기록이 이미 있습니다.")
        if not status.can_report:
            raise AppError.forbidden("제출 담당자나 예비 담당자만 제출 결과를 기록할 수 있습니다.")
        self.row.report = {"snapshot": token, "actor_id": self.actor, "note": note,
                           "created_at": datetime.now(timezone.utc).isoformat()}

    async def zip_inputs(self, token: str):
        evaluation = self.evaluate()
        if evaluation.status.snapshot != token or not evaluation.status.can_download:
            raise stale()
        rows = dict((await self.session.execute(select(WorkAttachment.id, WorkAttachment.data)
                                                .where(WorkAttachment.id.in_(evaluation.files)))).all())
        files = []
        for file_id, evidence in evaluation.files.items():
            data = rows.get(file_id)
            if not data or len(data) != evidence.size:
                raise stale()
            files.append((evidence.filename, evidence.filename.rpartition(".")[2].lower(), data))
        return files
