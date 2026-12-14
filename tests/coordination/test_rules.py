from datetime import datetime, timezone

from app.modules.coordination.rules import dependency_status, would_cycle


def test_cycle_follows_transitive_edges_and_rejects_self():
    edges = [("c", "b"), ("b", "a")]
    assert would_cycle(edges, "a", "c")
    assert would_cycle(edges, "a", "a")
    assert not would_cycle(edges, "c", "a")


def test_active_dependencies_propagate_and_ignore_missing_work():
    past = datetime(2026, 1, 1, tzinfo=timezone.utc)
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    works = {"a": ("doing", past), "b": ("done", past), "c": ("planned", past)}
    assert dependency_status([("b", "a"), ("c", "b"), ("c", "deleted")], works, now) == {
        "c": {"blocked": True, "overdue": True}
    }
    assert dependency_status([("c", "b"), ("c", "deleted")], works, now) == {
        "c": {"blocked": False, "overdue": True}
    }


def test_transfer_is_stale_when_work_or_sender_slot_changes():
    from types import SimpleNamespace

    from app.modules.coordination.rules import stale_transfer

    before = datetime(2026, 1, 1, tzinfo=timezone.utc)
    after = datetime(2026, 1, 2, tzinfo=timezone.utc)
    offer = SimpleNamespace(sender_id="alice", recipient_id="bob", work_updated_at=before, sender_assigned_at=before)
    work = SimpleNamespace(state="doing", updated_at=before)
    assert not stale_transfer(offer, work, {"alice": before, "other": before})
    assert stale_transfer(offer, work, {})
    assert stale_transfer(offer, work, {"alice": after})
    assert stale_transfer(offer, work, {"alice": before, "bob": before})
    work.updated_at = after
    assert stale_transfer(offer, work, {"alice": before})


def test_request_cannot_be_accepted_again_after_team_member_rejoins():
    from types import SimpleNamespace

    from app.modules.coordination.rules import stale_membership

    before = datetime(2026, 1, 1, tzinfo=timezone.utc)
    after = datetime(2026, 1, 2, tzinfo=timezone.utc)
    offer = SimpleNamespace(sender_id="leader", recipient_id="peer", sender_membership=None, recipient_membership=before)
    assert not stale_membership(offer, {"leader": None, "peer": before})
    assert stale_membership(offer, {"leader": None})
    assert stale_membership(offer, {"leader": None, "peer": after})
