from app.core.exceptions import AppError

REVIEWABLE_KINDS = ("request", "attachment", "result")
TRANSITIONS = {"respond": ("open", "responded"), "resolve": ("responded", "resolved"),
               "reopen": ("resolved", "open")}


def validate_transition(issue, actor, action, revision):
    owner_action = action == "respond"
    if actor != (issue.owner_id if owner_action else issue.reviewer_id):
        raise AppError.forbidden("지정된 담당자 또는 최초 검토자만 처리할 수 있습니다.")
    if issue.revision != revision or issue.status != TRANSITIONS[action][0]:
        raise AppError(409, "STALE_REVISION_ISSUE", "지적 상태가 변경되었습니다. 목록을 새로고침하세요.")


def validate_evidence(previous, current, owner):
    if (current.kind not in ("result", "attachment") or current.actor_id != owner
            or (current.created_at, current.id) <= (previous.created_at, previous.id)
            or (current.kind == "attachment" and not current.attachment_id)):
        raise AppError.bad_request("담당자가 이전 버전 이후에 등록한 결과 또는 첨부파일을 선택하세요.")
