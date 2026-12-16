import pytest

from app.modules.notification.constants import NOTIFICATION_GROUP_NAME as GROUP
from app.modules.notification.cutover import classify_backlog


@pytest.mark.parametrize(('outbox', 'stream', 'groups', 'drained'), [
    (0, 0, [], True),
    (0, 9, [], False),
    (1, 15, [{'name': GROUP, 'pending': 0, 'lag': 0}], False),
    (0, 15, [{'name': GROUP, 'pending': 1, 'lag': 0}], False),
    (0, 15, [{'name': GROUP, 'pending': 0, 'lag': 1}], False),
    (0, 15, [{'name': GROUP, 'pending': 0, 'lag': None}], False),
    (0, 15, [{'name': GROUP, 'pending': 0, 'lag': 0}], True),
])
def test_cutover_refuses_a_backlog_or_unknown_lag(outbox, stream, groups, drained):
    assert classify_backlog(outbox, stream, groups).drained is drained
