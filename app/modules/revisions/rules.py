from app.core.exceptions import AppError

REVIEWABLE_KINDS = ("request", "attachment", "result")
TRANSITIONS = {"respond": ("open", "responded"), "resolve": ("responded", "resolved"),
               "reopen": ("resolved", "open"), "transfer_owner": ("open", "open")}


def validate_transition(issue, actor, action, revision, *, current_reviewer, transfer_allowed: bool = False):
    if action == "respond":
        allowed = actor == issue.owner_id
    elif action == "transfer_owner":
        allowed = transfer_allowed
    elif action == "reopen":
        allowed = actor == current_reviewer == issue.reviewer_id
    else:
        # A successor can resolve prior issues, but cannot sign off on their own submitted correction.
        allowed = actor == current_reviewer and (actor == issue.reviewer_id or actor != issue.owner_id)
    if not allowed:
        raise AppError.forbidden("이 수정 요청을 처리할 권한이 없어요.")
    if issue.revision != revision or issue.status != TRANSITIONS[action][0]:
        raise AppError(409, "STALE_REVISION_ISSUE", "지적 상태가 변경됐어요. 목록을 새로고침해 주세요.")


def validate_evidence(previous, current, owner):
    if (current.kind not in ("result", "attachment") or current.actor_id != owner
            or (current.created_at, current.id) <= (previous.created_at, previous.id)
            or (current.kind == "attachment" and not current.attachment_id)):
        raise AppError.bad_request("담당자가 이전 버전 이후에 등록한 결과 또는 첨부파일을 선택해 주세요.")
