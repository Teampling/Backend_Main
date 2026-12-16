from enum import Enum


class WorkState(str, Enum):
    PLANNED = "planned"
    DOING = "doing"
    DONE = "done"

class ProviderType(str, Enum):
    LOCAL = "local"
    GOOGLE = "google"
    KAKAO = "kakao"
    NAVER = "naver"

class MemberRole(str, Enum):
    USER = "user"
    ADMIN = "admin"

class InvitationStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    EXPIRED = "expired"
    CANCELLED = "cancelled"

class ChatRoomType(str, Enum):
    GROUP = "group"
    DIRECT = "direct"

class NotificationEventType(str, Enum):
    # 공지
    NOTICE_CREATED = "notice_created"
    NOTICE_UPDATED = "notice_updated"
    NOTICE_REMINDER = "notice_reminder"
    WORK_UPDATED = "work_updated"
    WORK_UNASSIGNED = "work_unassigned"
    WORK_DELETED = "work_deleted"
    WORK_COMMENT = "work_comment"
    WORK_RESULT = "work_result"
    WORK_ATTACHMENT = "work_attachment"
    REVIEW_REQUESTED = "review_requested"
    REVIEW_APPROVED = "review_approved"
    REVIEW_CHANGES = "review_changes"
    REVIEW_INVALIDATED = "review_invalidated"
    REVISION_REQUESTED = "revision_requested"
    REVISION_RESPONDED = "revision_responded"
    REVISION_RESOLVED = "revision_resolved"
    DEPENDENCY_ADDED = "dependency_added"
    DEPENDENCY_REMOVED = "dependency_removed"
    DEPENDENCY_READY = "dependency_ready"
    HELP_REQUESTED = "help_requested"
    TRANSFER_REQUESTED = "transfer_requested"
    COORDINATION_ACCEPTED = "coordination_accepted"
    COORDINATION_DECLINED = "coordination_declined"
    COORDINATION_CANCELLED = "coordination_cancelled"
    CONTRIBUTION_REQUESTED = "contribution_requested"
    CONTRIBUTION_CONFIRMED = "contribution_confirmed"
    CONTRIBUTION_CORRECTION = "contribution_correction"
    SUBMISSION_UPDATED = "submission_updated"
    SUBMISSION_CONFIRMED = "submission_confirmed"
    SUBMISSION_REPORTED = "submission_reported"
    SUBMISSION_INVALIDATED = "submission_invalidated"
    WORK_DUE = "work_due"
    WORK_OVERDUE = "work_overdue"
    SUBMISSION_DUE = "submission_due"
    SUBMISSION_OVERDUE = "submission_overdue"
    PROJECT_UPDATED = "project_updated"
    PROJECT_MEMBER_LEFT = "project_member_left"
    INVITATION_CANCELLED = "invitation_cancelled"
    NOTICE_DELETED = "notice_deleted"
    PROJECT_DUE = "project_due"
    # 작업
    WORK_ASSIGNED = "work_assigned"
    WORK_STATUS_CHANGED = "work_status_changed"
    # 프로젝트
    PROJECT_INVITED = "project_invited"
    PROJECT_MEMBER_JOINED = "project_member_joined"
    PROJECT_INVITATION_DECLINED = "project_invitation_declined"
    PROJECT_MEMBER_REMOVED = "project_member_removed"
    PROJECT_LEADERSHIP_TRANSFERRED = "project_leadership_transferred"

class NotificationTargetType(int, Enum):
    PROJECT = 0
    WORK = 1
    NOTICE = 2
    INVITATION = 3
    OTHER = 4

class ChatEventType(str, Enum):
    MESSAGE = "message"
    TYPING = "typing"
    PRESENCE = "presence"