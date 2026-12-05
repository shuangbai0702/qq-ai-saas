"""Shared custody for media preprocessing on the existing original-input row."""
import asyncio
import json
from context_protocol import protocol_input_scope

KINDS = frozenset(('voice', 'video'))


def staging_rows(st,kind,before=None):
    """Original inputs still preparing or awaiting SDK admission.

    A finished passive group input marked deferred already passed admission.
    Its observation window may have moved on without Journal adoption; that
    does not make it pending conversion again. Directed or unproven inputs stay required.
    """
    if kind not in KINDS:raise ValueError('unknown_input_preparation')
    staging='fishbot_shared_inputs' if st.shared_context else 'pipeline_events'
    return st.db.execute(f"""SELECT i.scope,i.event,i.subject,i.created,i.{kind}
      FROM pipeline_work_inputs i WHERE i.{kind} IS NOT NULL AND i.seen=0 AND i.payload IS NOT NULL
      AND i.status IN ('pending','queued','owned','deferred') AND (? IS NULL OR i.rowid<?)
      AND json_extract(i.{kind},'$.staging_error') IS NULL
      AND NOT (i.status='deferred' AND i.scope LIKE 'group:%' AND i.addressed_self IS 0
               AND coalesce(json_extract(i.{kind},'$.finished'),0)=1)
      AND (coalesce(json_extract(i.{kind},'$.finished'),0)=0 OR NOT EXISTS
           (SELECT 1 FROM {staging} q WHERE q.scope=i.scope AND q.event=i.event))""",(before,before)).fetchall()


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
