"""Derive video text on the original durable QQ input, before SDK conversion.

This is preprocessing, not a foreground Work or a second conversation. Only
the original input owns the bounded attempt and its reusable result.
"""
import asyncio
import copy
import json
import time
import uuid
from input_preparation import singleflight,update as update_input,finish as finish_input,observe_task

HARD_TIMEOUT = 150
MAX_DESCRIPTION = 1600


def has_video(raw):
    return isinstance(raw.get('message'), list) and any(
        isinstance(part, dict) and part.get('type') == 'video' for part in raw['message'])


def disabled_reason(raw, settings):
    behavior = (settings.get('config') or {}).get('behavior') or {}
    if behavior.get('enabled') is False:return 'chat'
    if raw.get('group_id') and behavior.get('groupVideoAnalysisEnabled') is not True:return 'group'
    return None


def retain(db, scope, identifier, raw):
    if has_video(raw):
        db.execute('UPDATE pipeline_work_inputs SET video=? WHERE scope=? AND event=? AND video IS NULL AND payload IS NOT NULL AND seen=0',
                   (json.dumps({'finished': False}), scope, identifier))


def load(db, scope, identifier):
    row = db.execute('SELECT video FROM pipeline_work_inputs WHERE scope=? AND event=?', (scope, identifier)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def validate(st, settings, data):
    """Read-only IPC proof of the exact live input; never grants tool rights."""
    if getattr(st, 'closing', False):raise ValueError('video_input_closed')
    row = st.db.execute('SELECT payload,identity,video,seen FROM pipeline_work_inputs WHERE scope=? AND event=?',
                        (data.get('scope'), data.get('event'))).fetchone()
    if not row or not all(row[:3]) or row[3]:raise ValueError('video_input_missing')
    identity, value = json.loads(row[1]), json.loads(row[2])
    if any(identity.get(k) != settings.get(k) for k in ('tenantId', 'botId', 'generation')):
        raise ValueError('video_input_identity_changed')
    if (value.get('owner') != data.get('owner') or value.get('finished')
            or value.get('revision') != settings['revision'] or value.get('deadline', 0) <= time.time()):
        raise ValueError('video_input_owner_changed')
    raw = json.loads(row[0])
    from context_protocol import protocol_input_scope
    if (not has_video(raw) or protocol_input_scope(raw) != data.get('scope')
            or str(raw.get('message_id')) != data.get('event')):
        raise ValueError('video_input_content_changed')
    if reason:=disabled_reason(raw, settings):raise ValueError(reason+'_video_analysis_disabled')
    return raw


async def source(st, settings, data, call, current):
    """Resolve only videos belonging to an authenticated retained QQ input."""
    from qq_media_source import qq_media_url
    raw = validate(st, settings, data)
    if not data.get('resolve'):return {'valid': True}
    sources = []
    for segment in raw['message']:
        if segment.get('type') != 'video':continue
        media = segment.get('data') or {}
        url = next((media[k] for k in ('url', 'file') if qq_media_url(media.get(k))), None)
        if url is None and isinstance(media.get('file'), str) and media['file']:
            try:
                result = await asyncio.wait_for(call('get_video', file=media['file']), 12)
                if not current():raise asyncio.CancelledError('video_binding_changed')
                validate(st, settings, data)
                if isinstance(result, dict):
                    url = next((result[k] for k in ('url', 'file') if qq_media_url(result.get(k))), None)
            except (TimeoutError, OSError, ValueError):
                pass
        sources.append(url)
    if not current():raise asyncio.CancelledError('video_binding_changed')
    validate(st, settings, data)
    return {'sources': sources}


def finish(st, scope, identifier, owner, *, descriptions=None, reason=None, disabled=None):
    if getattr(st, 'storage_closed', False):return False
    value = {}
    if descriptions is not None:value['descriptions'] = descriptions
    if reason:value['reason'] = reason
    if disabled:value['disabled'] = disabled
    changed = finish_input(st.db, 'video', scope, identifier, owner, value)
    st.slot_changed.set()
    if changed and not disabled and not getattr(st,'closing',False) and getattr(st,'reflection',None):
        st.reflection.checkpoint_issue('bot_shared', 0, 'incoming_video',
            {'reason': reason, 'stage': 'incoming_video', 'external_replay': False} if reason else {},resolved=not reason)
    return bool(changed)


async def analyze(settings, data, deadline, current):
    import aiohttp
    from dsh_bridge import manifest, bridge_current
    bridge = manifest(settings)
    if bridge is None:raise ValueError('dsh_unavailable')
    url = bridge['url'].removesuffix('/delegate') + '/incoming-video'
    timeout = aiohttp.ClientTimeout(total=max(.01, deadline - time.time()))
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, allow_redirects=False, headers={'Authorization': 'Bearer ' + bridge['token']},
                json={'botId': settings['botId'], 'tenantId': settings['tenantId'],
                      'generation': settings['generation'], 'revision': settings['revision'], **data}) as response:
            if response.status != 200:raise ValueError('dsh_video_rejected')
            payload = bytearray()
            async for chunk in response.content.iter_chunked(8192):
                payload.extend(chunk)
                if len(payload) > 65536:raise ValueError('dsh_video_result_too_large')
    if not current() or not bridge_current(settings, bridge):raise asyncio.CancelledError('video_binding_changed')
    result = json.loads(payload)
    descriptions = result.get('descriptions')
    if not isinstance(descriptions, list) or any(v is not None and
            (not isinstance(v, str) or not v.strip() or len(v) > MAX_DESCRIPTION) for v in descriptions):
        raise ValueError('dsh_video_result_invalid')
    return descriptions


async def prepare(st, raw, settings, current=lambda: True, analyzer=analyze):
    if not has_video(raw):return raw
    return await singleflight(st,'video',raw,lambda:_prepare(st,raw,settings,current,analyzer))


async def _prepare(st, raw, settings, current, analyzer):
    from context_protocol import protocol_input_scope
    if not current() or getattr(st, 'closing', False):raise asyncio.CancelledError('video_binding_changed')
    scope, identifier = protocol_input_scope(raw), str(raw['message_id'])
    value = load(st.db, scope, identifier)
    if value is None:
        # An authenticated, still-unprocessed original also owns initialization
        # after a cold update. Retired/observed rows cannot regain media state.
        with st.db:retain(st.db, scope, identifier, raw)
        value = load(st.db, scope, identifier)
    if value is None:raise ValueError('video_original_input_missing')
    if not value.get('finished'):
        if value.get('owner'):
            # Recovery reuses a verdict, never repeats an uncertain paid call.
            finish(st, scope, identifier, value['owner'], reason='analysis_interrupted')
        elif disabled:=disabled_reason(raw, settings):
            finish(st, scope, identifier, None, disabled=disabled)
        else:
            owner = str(uuid.uuid4())
            value.update(owner=owner, revision=settings['revision'], deadline=time.time() + HARD_TIMEOUT)
            if not update_input(st.db, 'video', scope, identifier, None, value):
                raise asyncio.CancelledError('video_input_owner_changed')
            data = {'scope': scope, 'event': identifier, 'owner': owner}
            task = asyncio.create_task(analyzer(settings, data, value['deadline'], current))
            try:
                descriptions = await asyncio.wait_for(asyncio.shield(task), max(.01, value['deadline'] - time.time()))
                if not current():raise asyncio.CancelledError('video_binding_changed')
                count = sum(s.get('type') == 'video' for s in raw['message'])
                if len(descriptions) != count:raise ValueError('video_result_count_changed')
                finish(st, scope, identifier, owner, descriptions=descriptions,
                       reason='analysis_failed' if any(v is None for v in descriptions) else None)
            except asyncio.CancelledError:
                finish(st, scope, identifier, owner, reason='analysis_canceled')
                raise
            except Exception as error:
                finish(st, scope, identifier, owner, reason='analysis_timeout' if isinstance(error, TimeoutError) else type(error).__name__)
            finally:
                if not task.done():
                    task.cancel()
                    task.add_done_callback(observe_task)
        value = load(st.db, scope, identifier)
    if not current() or value is None:raise asyncio.CancelledError('video_binding_changed')
    descriptions = iter(value.get('descriptions', []))
    derived = copy.deepcopy(raw)
    for i, segment in enumerate(derived['message']):
        if segment.get('type') != 'video':continue
        description = next(descriptions, None)
        text = ('[QQ视频分析] ' + description.strip() if description else
                '[QQ视频：聊天已关闭，未分析]' if value.get('disabled')=='chat' else
                '[QQ视频：群聊自动分析未开启]' if value.get('disabled')=='group' else '[QQ视频：内容未能分析]')
        derived['message'][i] = {'type': 'text', 'data': {'text': text}}
    return derived


async def ready(st, event, current):
    """Earlier retained videos must reach staging before later input judgment.

    Native FIFO supplies this order normally. This also covers recovery after
    a process exits between durable retention and SDK queue admission.
    """
    from shared_context import committed_origins
    from context_protocol import protocol_input_scope
    task = asyncio.current_task()
    task._hosted_video_waiting = True
    identifier = str(getattr(event.message_obj, 'message_id', ''))
    cutoff = st.db.execute('SELECT rowid FROM pipeline_work_inputs WHERE scope=? AND event=?',
                           (protocol_input_scope(getattr(event.message_obj, 'raw_message', {}) or {}), identifier)).fetchone()
    deadline = asyncio.get_running_loop().time() + HARD_TIMEOUT + 15
    staging = 'fishbot_shared_inputs' if getattr(st, 'shared_context', False) else 'pipeline_events'
    try:
        while current() and not getattr(st, 'closing', False):
            st.slot_changed.clear()
            rows = st.db.execute("""SELECT scope,event,subject,video FROM pipeline_work_inputs i
              WHERE video IS NOT NULL AND seen=0 AND payload IS NOT NULL
              AND status IN ('pending','queued','owned','deferred') AND (? IS NULL OR rowid<?)
              AND json_extract(video,'$.staging_error') IS NULL AND NOT EXISTS
              (SELECT 1 FROM """ + staging + """ q WHERE q.scope=i.scope AND q.event=i.event)""",
              (cutoff[0] if cutoff else None, cutoff[0] if cutoff else None)).fetchall()
            committed = committed_origins(st) if rows else set()
            blocked = [row for row in rows if row[:3] not in committed]
            if not blocked:return
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                with st.db:
                    for scope, event_id, _, previous in blocked:
                        value = json.loads(previous)
                        value.update(finished=True, staging_error='timeout', reason='staging_timeout')
                        st.db.execute('UPDATE pipeline_work_inputs SET video=? WHERE scope=? AND event=? AND video=? AND payload IS NOT NULL AND seen=0',
                                      (json.dumps(value), scope, event_id, previous))
                st.slot_changed.set()
                if getattr(st, 'reflection', None):
                    st.reflection.checkpoint_issue('bot_shared', 0, 'incoming_video',
                        {'reason': 'staging_timeout', 'stage': 'incoming_video', 'external_replay': False})
                raise TimeoutError('qq_video_staging_timeout')
            try:await asyncio.wait_for(st.slot_changed.wait(), min(2, remaining))
            except asyncio.TimeoutError:pass
        raise asyncio.CancelledError('video_binding_changed')
    finally:
        task._hosted_video_waiting = False
