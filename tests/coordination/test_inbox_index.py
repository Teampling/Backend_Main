import json
import runpy
from pathlib import Path
from uuid import UUID

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, text

from app.modules.coordination.inbox import member_inbox
from app.shared.enums import WorkState
from .test_api import team  # noqa: F401

pytestmark = pytest.mark.asyncio
INDEX = 'ix_coordination_open_recipient'


async def test_phase3_revision_adds_and_reverses_inbox_index_without_rewriting_requests(session):
    migration = runpy.run_path(str(Path(__file__).parents[2] / 'alembic/versions/71c0a1100011_coordination_inbox.py'))
    assert (migration['revision'], migration['down_revision']) == ('71c0a1100011', '71c0a1100010')

    def check(connection):
        connection.exec_driver_sql('SET LOCAL search_path = pg_temp')
        connection.exec_driver_sql('CREATE TEMP TABLE projects (id int PRIMARY KEY)')
        connection.exec_driver_sql('''CREATE TEMP TABLE coordination_requests (
            id int PRIMARY KEY, recipient_id int, kind text, status text, created_at timestamptz,
            sender_membership timestamptz, recipient_membership timestamptz, remaining text)''')
        connection.exec_driver_sql('INSERT INTO projects VALUES (1)')
        connection.exec_driver_sql("""INSERT INTO coordination_requests VALUES
            (1, 1, 'help', 'accepted', now(), NULL, now(), 'legacy private note'),
            (2, 1, 'transfer', 'pending', now(), now(), now(), 'current private note')""")
        original = connection.exec_driver_sql('SELECT * FROM coordination_requests ORDER BY id').all()
        with Operations.context(MigrationContext.configure(connection)):
            migration['upgrade']()
        assert connection.exec_driver_sql('SELECT leader_membership_epoch FROM projects WHERE id = 1').scalar_one()
        assert connection.exec_driver_sql(f"SELECT to_regclass('pg_temp.{INDEX}')").scalar_one() is not None
        assert connection.exec_driver_sql('SELECT * FROM coordination_requests ORDER BY id').all() == original
        with Operations.context(MigrationContext.configure(connection)):
            migration['downgrade']()
        assert connection.exec_driver_sql(f"SELECT to_regclass('pg_temp.{INDEX}')").scalar_one() is None
        assert connection.exec_driver_sql('SELECT * FROM coordination_requests ORDER BY id').all() == original
        assert connection.exec_driver_sql('SELECT * FROM projects').all() == [(1,)]

    await (await session.connection()).run_sync(check)


def plan_nodes(node):
    yield node
    for child in node.get('Plans', []):
        yield from plan_nodes(child)


async def test_inbox_query_uses_recipient_index_in_generic_plan(team, session):
    # Exercise the actual endpoint's query against a realistic backlog on the disposable test DB.
    await session.execute(text('''
        INSERT INTO coordination_requests (id, work_id, sender_id, recipient_id, kind, status,
            progress, working_material, remaining, next_availability, work_updated_at, created_at)
        SELECT md5(CAST(:seed AS text) || i)::uuid, :work, :sender,
            CASE WHEN i = 21000 THEN CAST(:target AS uuid) ELSE CAST(:other AS uuid) END,
            'help', CASE WHEN i <= 20000 THEN 'declined' ELSE 'accepted' END,
            '', '', '', '', now(), now()
        FROM generate_series(1, 21000) AS i
    '''), dict(seed=str(team.project.id), work=team.works[0].id, sender=team.members['worker'].id,
               target=team.members['peer'].id, other=team.members['other'].id))
    await session.execute(text('ANALYZE coordination_requests'))
    connection = await session.connection()
    statements = []

    def capture(conn, cursor, statement, parameters, *args):
        if 'FROM coordination_requests JOIN' in statement:
            statements.append((statement, parameters))

    event.listen(connection.sync_connection, 'before_cursor_execute', capture)
    try:
        await member_inbox(session, team.members['peer'].id)
    finally:
        event.remove(connection.sync_connection, 'before_cursor_execute', capture)
    [(sql, (joined, target, done, leader))] = statements
    assert done == WorkState.DONE.value
    await connection.exec_driver_sql('SET LOCAL plan_cache_mode = force_generic_plan')
    await connection.exec_driver_sql('PREPARE inbox_plan AS ' + sql)
    try:
        # Literal execution arguments are typed UUIDs (and the known enum fixture).
        args = f"'{UUID(str(joined))}', '{UUID(str(target))}', 'done', '{UUID(str(leader))}'"
        explain = (await connection.exec_driver_sql(f'EXPLAIN (FORMAT JSON) EXECUTE inbox_plan ({args})')).scalar_one()
    finally:
        await connection.exec_driver_sql('DEALLOCATE inbox_plan')
    [plan] = json.loads(explain) if isinstance(explain, str) else explain
    matching = [node for node in plan_nodes(plan['Plan']) if node.get('Index Name') == INDEX]
    assert matching, plan
    assert 'recipient_id = $' in matching[0]['Index Cond'], matching[0]
    print(f"Inbox generic plan: {matching[0]['Node Type']} using {INDEX}; {matching[0]['Index Cond']}")
