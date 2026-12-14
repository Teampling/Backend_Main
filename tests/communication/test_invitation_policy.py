from datetime import datetime, timedelta, timezone

import pytest

from app.modules.notification import repository
from app.modules.notification.schemas import InvitationNotification
from app.modules.project.models import ProjectInvitation
from app.shared.enums import InvitationStatus


@pytest.mark.parametrize("legacy", [False, True])
def test_rotated_invite_requires_a_matched_send_snapshot_to_show_token(legacy):
    now = datetime(2026, 12, 14, tzinfo=timezone.utc)
    earlier = now - timedelta(hours=1)
    invite = ProjectInvitation(
        token="fixture", created_at=earlier, updated_at=now,
        sent_at=now, expires_at=now + timedelta(days=1),
    )
    result = repository.invitation_for_notification(
        invite, now=now, notified_at=now, legacy=legacy, project_deleted=False, is_member=False,
    )
    expected = (InvitationNotification("unavailable") if legacy
                else InvitationNotification(InvitationStatus.PENDING, invite.token))
    assert result == expected
