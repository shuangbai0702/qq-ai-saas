"""Shared custody for media preprocessing on the existing original-input row."""
import asyncio
import json
from context_protocol import protocol_input_scope

KINDS = frozenset(('voice', 'video'))


def observe_task(task):
    if not task.cancelled():task.exception()


async def singleflight(st, kind, raw, prepare):
    if kind not in KINDS:raise ValueError('unknown_input_preparation')
    if getattr(st, 'closing', False):raise asyncio.CancelledError('input_preparation_closed')
    key = (kind, protocol_input_scope(raw), str(raw['message_id']))
    tasks = getattr(st, 'input_preparations', None)
    if tasks is None:tasks = st.input_preparations = {}
    task = tasks.get(key)
    if task is None:
        task = asyncio.create_task(prepare())
        tasks[key] = task
        def release(done):
            if tasks.get(key) is done:tasks.pop(key, None)
            observe_task(done)
        task.add_done_callback(release)
    # One cancelled SDK consumer does not cancel another consumer's result.
    return await asyncio.shield(task)


def update(db, kind, scope, identifier, owner, changes):
    """Only the live original and its current preparation owner may change state."""
    if kind not in KINDS:raise ValueError('unknown_input_preparation')
    row = db.execute('SELECT '+kind+',payload,seen FROM pipeline_work_inputs WHERE scope=? AND event=?',
                     (scope, identifier)).fetchone()
    if not row or not row[0] or row[1] is None or row[2]:return False
    value = json.loads(row[0])
    if value.get('owner') != owner or value.get('finished'):return False
    value.update(changes)
    with db:
        return bool(db.execute('UPDATE pipeline_work_inputs SET '+kind+'=? WHERE scope=? AND event=? AND '+kind+'=? AND payload IS NOT NULL AND seen=0',
            (json.dumps(value, ensure_ascii=False), scope, identifier, row[0])).rowcount)


def finish(db, kind, scope, identifier, owner, changes):
    return update(db, kind, scope, identifier, owner, {**changes, 'finished': True})
