from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import TYPE_CHECKING, TypeVar
from uuid import UUID

if TYPE_CHECKING:
    from app.modules.coordination.models import CoordinationRequest
    from app.modules.work.models import Work

Id = TypeVar("Id")


def upstream_by_work(edges: list[tuple[Id, Id]]) -> dict[Id, list[Id]]:
    graph = defaultdict(list)
    for downstream, upstream in edges:
        graph[downstream].append(upstream)
    return graph


def would_cycle(edges: list[tuple[Id, Id]], downstream: Id, upstream: Id) -> bool:
    graph = upstream_by_work(edges)
    pending = [upstream]
    visited = set()
    while pending:
        current = pending.pop()
        if current == downstream:
            return True
        if current not in visited:
            visited.add(current)
            pending.extend(graph.get(current, ()))
    return False


def dependency_status(edges: list[tuple[Id, Id]], works: dict[Id, tuple[str, datetime]], now: datetime):
    graph = upstream_by_work([(work, upstream) for work, upstream in edges if work in works and upstream in works])
    # Propagate unfinished ancestors through completed intermediates as well.
    downstreams = defaultdict(list)
    for work, upstreams in graph.items():
        for upstream in upstreams:
            downstreams[upstream].append(work)
    pending = [work for work in downstreams if works[work][0] != "done"]
    blocked = set()
    while pending:
        for child in downstreams[pending.pop()]:
            if child not in blocked:
                blocked.add(child)
                pending.append(child)
    return {
        work: {"blocked": work in blocked, "overdue": works[work][1] < now}
        for work in graph if works[work][0] != "done"
    }


def stale_transfer(request: CoordinationRequest, work: Work, assignments: dict[UUID, datetime]) -> bool:
    return (
        work.state == "done"
        or work.updated_at != request.work_updated_at
        or request.sender_id not in assignments
        or assignments[request.sender_id] != request.sender_assigned_at
        or request.recipient_id in assignments
    )


def stale_membership(item: CoordinationRequest, memberships: dict[UUID, datetime | None]) -> bool:
    return (item.sender_id not in memberships or item.recipient_id not in memberships
            or memberships[item.sender_id] != item.sender_membership
            or memberships[item.recipient_id] != item.recipient_membership)
