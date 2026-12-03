"""Collect one bot's exact hot inventory into its existing shared batch.

The caller owns the transaction and the 30 completed-round anchor. Mirrored
pending/material rows are inputs, never new rounds or permission assertions.
"""
import copy,hashlib,json,math,re
from context_protocol import model_json,source
from semantic_batch import event_key,origin,discard_failed_service_inputs,retired_members
from summary_material import snapshots,valid_material,remember,material_storage_view
from input_reconciliation import ambient_retirement_candidates,unresolved_retirement_inputs,checkpoint_inputs
from activation_rounds import material_subject

# Disposable observations can outlive their old pending row. They are still
# real batch input, rather than a second memory authority or a new round.
OBSERVATION_POOLS=(('social_samples','subject','text','created'),
    ('relation_evidence','subject','quote','at'),('relation_events','subject',None,'at'),
    ('dialogue_feedback','subject',None,'at'),('companion_seen',None,None,'at'),
    ('companion_signals',None,'quote','at'))


def _channel(value):
    return value=='self' or isinstance(value,str) and re.fullmatch(r'(?:private:\d{5,20}|group:\d{4,20})',value) is not None


def _time(value):
    return type(value) in (int,float) and math.isfinite(value) and value>0


def previous_summaries(db,scope=None):
    """Full bot-local semantic products, with no original event ID indexes."""
    from memory_scope import valid_scope
    from summary_material import summary_claims,claim_view
    result=[]
    for identifier,product_scope,text,level in db.execute("SELECT s.id,s.scope,s.text,coalesce(l.kind,'small') FROM memory_summaries s LEFT JOIN memory_summary_levels l ON l.id=s.id WHERE (? IS NULL OR s.scope=?) ORDER BY s.id",(scope,scope)):
        if not valid_scope(product_scope):continue
        origins=[r[0] for r in db.execute('SELECT scope FROM memory_summary_origins WHERE summary_id=? ORDER BY scope',(identifier,))] or [product_scope]
        if not all(valid_scope(x) for x in origins):raise ValueError('semantic_collection_summary_origin_unknown')
        people=[r[0] for r in db.execute('SELECT subject FROM memory_summary_people WHERE summary_id=? ORDER BY subject',(identifier,))]
        claims=[]
        for claim in summary_claims(db,identifier):
            view=claim_view(claim)
            for key in ('delivery','protected'):
                if key in claim:view[key]=claim[key]
            claims.append(view)
        result.append({'id':identifier,'scope':product_scope,'text':text,'level':level,'source_scopes':origins,'subjects':people,'claims':claims})
    return result


def _journals(db,tables):
    """Validate transport containers before exposing their original blocks."""
    import journal_storage
    rows=[]
    for table in ('fishbot_readonly_journals','memory_checkpoint_archives'):
        if table not in tables:continue
        columns={r[1] for r in db.execute('PRAGMA table_info('+table+')')}
        if not {'scope','version','payload','sha'}<=columns:
            if db.execute('SELECT 1 FROM '+table+' LIMIT 1').fetchone():raise ValueError('semantic_collection_journal_integrity')
            continue
        rows.extend(db.execute('SELECT scope,version,payload,sha FROM '+table+' WHERE payload IS NOT NULL'))
    if 'fishbot_operator_session_archives' in tables:
        for key,raw,sha in db.execute('SELECT scope,archive,sha FROM fishbot_operator_session_archives'):
            if not isinstance(raw,str) or hashlib.sha256(raw.encode()).hexdigest()!=sha:raise ValueError('semantic_collection_archive_integrity')
            value=json.loads(raw)['journal']
            if value is None:continue
            if not isinstance(value,dict):raise ValueError('semantic_collection_archive_shape')
            if value.get('scope')!=key:raise ValueError('semantic_collection_archive_scope')
            rows.append((key,value['version'],value['payload'],value['sha']))
    for key,version,payload,sha in rows:
        channel=json.loads(key)
        if channel!='bot_shared' and not _channel(channel):continue
        value=journal_storage.read_snapshot_payload(db,key,version,payload,sha,integrity='semantic_collection_journal_integrity',version_error='semantic_collection_journal_version',scope_error='semantic_collection_journal_scope')
        for field in ('base','wire'):
            messages=value.get(field)
            if not isinstance(messages,list):raise ValueError('semantic_collection_journal_messages')
            # A private/group container cannot assert another channel's input.
            for message in messages:
                o=source(message)
                if o and channel!='bot_shared' and o['scope']!=channel:raise ValueError('semantic_collection_journal_source')
            yield messages,value.get('at')


def _select(items):
    """Compatible captures may extend an append-only block, never replace it."""
    complete=[m for m in items if m.get('complete') is True]
    if not complete:raise ValueError('semantic_collection_material_missing_or_incomplete')
    def raw_outputs(m):return [{k:v for k,v in x.items() if k!='owner'} for x in m.get('native_outputs',[])]
    best=max(complete,key=lambda m:(len(raw_outputs(m)),len(m.get('tools') or []),len(m.get('native_reply') or ''),m.get('version',0)))
    for m in items:
        if any(m.get(k)!=best.get(k) for k in ('text','images','subject','digest')):raise ValueError('semantic_collection_material_conflict')
        for field in ('reply','native_reply'):
            a=m.get(field) or '';b=best.get(field) or ''
            if a and b and not b.startswith(a):raise ValueError('semantic_collection_material_conflict')
        if (m.get('tools') or [])!=(best.get('tools') or [])[:len(m.get('tools') or [])]:raise ValueError('semantic_collection_material_conflict')
        outputs=raw_outputs(m)
        if outputs!=raw_outputs(best)[:len(outputs)]:raise ValueError('semantic_collection_material_conflict')
        if m.get('version',0)>=3 and best.get('version',0)>=3:
            if m.get('input_settlement') and best.get('input_settlement') and m['input_settlement']!=best['input_settlement']:raise ValueError('semantic_collection_settlement_conflict')
            for a,b in zip(m.get('native_outputs',[]),best.get('native_outputs',[])):
                if a.get('owner') and b.get('owner') and a['owner']!=b['owner']:raise ValueError('semantic_collection_owner_conflict')
    result=copy.deepcopy(best)
    if result.get('version',0)>=3:
        for m in items:
            if m.get('input_settlement') and not result.get('input_settlement'):result['input_settlement']=copy.deepcopy(m['input_settlement'])
            for old,new in zip(m.get('native_outputs',[]),result.get('native_outputs',[])):
                if old.get('owner') and not new.get('owner'):new['owner']=copy.deepcopy(old['owner'])
    replies={m['reply'] for m in items if m.get('reply')}
    if len(replies)>1:raise ValueError('semantic_collection_reply_conflict')
    if replies:result['reply']=replies.pop()
    return result


class Collected(list):
    def __init__(self,rows=(),discarded=()):
        super().__init__(rows);self.discarded=list(discarded)


def _completed_boundary(db,scope,tables):
    if not {'memory_semantic_batches','memory_reconstruction_checkpoints'}<=tables:return None
    return db.execute("""SELECT b.cutoff,c.through_round_id FROM memory_semantic_batches b
      JOIN memory_reconstruction_checkpoints c ON c.id=b.checkpoint_id AND c.scope=b.scope
      WHERE b.scope=? AND b.state='retired' AND c.state='consumed'
      ORDER BY c.through_round_id DESC,c.id DESC LIMIT 1""",(scope,)).fetchone()


def collect_local(db,scope,payload):
    """Offer unrecoverable local originals honestly at a legal checkpoint.

    The caller has already attempted Journal recapture. Keep complete captures
    on the normal load/verify path; offer remaining fragments without inventing
    a complete material row. No retirement occurs here.
    """
    if not _channel(scope):raise ValueError('semantic_collection_local_scope')
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    unresolved=unresolved_retirement_inputs(db,tables,ambient_retirement_candidates(db,tables))
    batch_floor=_completed_boundary(db,scope,tables)
    output=Collected()
    payload=list(payload)
    for row in payload:
        event=str(row['event'])
        if (scope,event) in unresolved:continue
        if 'pipeline_scope_work' in tables and db.execute('SELECT 1 FROM pipeline_scope_work WHERE scope=? AND event=?',(scope,event)).fetchone():
            raise ValueError('semantic_batch_work_still_active')
        if 'pipeline_work_inputs' in tables and db.execute("SELECT 1 FROM pipeline_work_inputs WHERE scope=? AND event=? AND status='owned'",(scope,event)).fetchone():
            raise ValueError('semantic_batch_input_still_owned')
        saved=db.execute('SELECT material FROM memory_round_material WHERE scope=? AND event=?',(scope,event)).fetchone()
        item=None
        if saved:
            try:item=json.loads(saved[0])
            except (TypeError,ValueError):pass
        # An unreadable format is a material gap; an explicit identity
        # disagreement is not. Check identity before schema/version fallback.
        if isinstance(item,dict):
            for key,expected in (('scope',scope),('event',event),('subject',str(row['sender_id']))):
                if key in item and (item[key] if key=='scope' else str(item[key]))!=expected:
                    raise ValueError('semantic_collection_sender_conflict' if key=='subject' else 'semantic_collection_identity_conflict')
            origin=source({'role':'user','content':item.get('text')})
            if origin and (origin['scope'],str(origin['event_id']),str(origin['sender_id']))!=(scope,event,str(row['sender_id'])):
                raise ValueError('semantic_collection_identity_conflict')
        valid=valid_material(item,scope) and str(item['event'])==event if isinstance(item,dict) else False
        if batch_floor and row['at']<=batch_floor[0] and not db.execute(
            'SELECT 1 FROM memory_rounds WHERE scope=? AND event=? AND subject=? AND at=? AND id>?',
            (scope,event,str(row['sender_id']),row['at'],batch_floor[1])).fetchone():
            output.discarded.append({'event':event,'source_scope':scope,'sender_ids':[str(row['sender_id'])],
                'missing':'previous_checkpoint','available_text':[],'available_reply':[],
                'available_observations':[],'images':list(item.get('images',[])) if valid else []})
            continue
        if valid and item.get('complete'):
            output.append(row);continue
        images=item.get('images',[]) if valid else []
        # Pending/round rows already carry the scope-bound source and reply.
        # Invalid capture metadata must not assert another sender or media.
        output.discarded.append({'event':event,'source_scope':scope,
            'sender_ids':[str(row['sender_id'])],
            'missing':'incomplete_original' if saved else 'full_original',
            'available_text':[row['user']] if row.get('user') else [],
            'available_reply':[row['bot']] if row.get('bot') else [],
            'available_observations':[],'images':list(images)})
    return output


def unavailable_stamp(db,discarded,scope='bot_shared'):
    """CAS actual raw evidence; this hash is not model memory or coverage."""
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    values=[]
    for item in discarded:
        pair=origin(scope,item['event'])
        for logical,event in sorted({pair,(scope,item['event'])}):
            for table in ('memory_pending','memory_rounds','memory_round_material','memory_message_sources','pipeline_scope_work','pipeline_work_inputs',*(p[0] for p in OBSERVATION_POOLS)):
                if table in tables:values.append([table,logical,event,list(db.execute('SELECT * FROM '+table+' WHERE scope=? AND event=?',(logical,event)))])
    # Only the selected physical blocks are dependencies. Appending an unrelated
    # event or replacing an unrelated base region cannot change these originals.
    selected={origin(scope,item['event']) for item in discarded}
    blocks=set()
    for messages,_ in _journals(db,tables):
        for index,message in enumerate(messages):
            o=source(message)
            if not o or (o['scope'],str(o['event_id'])) not in selected:continue
            end=next((j for j in range(index+1,len(messages)) if messages[j].get('role')=='user'),len(messages))
            blocks.add(model_json(messages[index:end]))
    values.append(['journal_blocks',sorted(blocks)])
    return hashlib.sha256(model_json(values).encode()).hexdigest()


def collect(db,scope,cutoff,payload,recapture=None,*,discard_unavailable=False,source_events=None):
    """Return complete canonical inputs through cutoff; never commit or mint rounds.

    Every candidate needs real material. Unknown chronology/ownership or
    conflicting physical captures abort instead of silently losing a pool.
    Already retired source/shared identities cannot be resurrected by archives.
    """
    if scope!='bot_shared':return payload
    if not _time(cutoff):raise ValueError('semantic_collection_cutoff')
    # Releasing the outermost SQLite savepoint commits it. Keep an explicit
    # caller-owned transaction even when invoked on an otherwise idle store.
    if not db.in_transaction:db.execute('BEGIN')
    db.execute('SAVEPOINT semantic_collection')
    try:
        result=_collect(db,cutoff,payload,recapture,discard_unavailable,source_events)
        db.execute('RELEASE semantic_collection')
        return result
    except BaseException:
        db.execute('ROLLBACK TO semantic_collection');db.execute('RELEASE semantic_collection');raise


def _collect(db,cutoff,payload,recapture,discard_unavailable=False,source_events=None):
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    unresolved=unresolved_retirement_inputs(db,tables,ambient_retirement_candidates(db,tables))
    retired=retired_members(db)
    # The consumed checkpoint is the batch boundary, not the age of a cache.
    # Stranded old observations acquire cleanup responsibility at the next
    # legal cut, but their originals must not be replayed to the model.
    batch_floor=_completed_boundary(db,'bot_shared',tables) if source_events is None else None
    def identity(scope,event):
        channel,identifier=origin(scope,str(event))
        if not _channel(channel):return None
        return channel,str(identifier)
    def eligible(pair):
        channel,event=pair;key=model_json([channel,event])
        if source_events is not None and key not in source_events:return False
        if event_key(channel,event) in retired.get(channel,()) or event_key('bot_shared',key) in retired.get('bot_shared',()):return False
        for logical,identifier in ((channel,event),('bot_shared',key)):
            if (logical,identifier) in unresolved:return False
            if 'pipeline_scope_work' in tables and db.execute('SELECT 1 FROM pipeline_scope_work WHERE scope=? AND event=?',(logical,identifier)).fetchone():return False
            if 'pipeline_work_inputs' in tables and db.execute("SELECT 1 FROM pipeline_work_inputs WHERE scope=? AND event=? AND status='owned'",(logical,identifier)).fetchone():return False
        return True
    scopes={'bot_shared'}
    for table in ('memory_rounds','memory_pending','memory_round_material'):
        if table in tables:scopes.update(r[0] for r in db.execute('SELECT DISTINCT scope FROM '+table) if _channel(r[0]))
    if source_events is None:
        for scope in sorted(scopes):discard_failed_service_inputs(db,scope)
    candidates={};materials={};anchors={};provided={};snippets={};raw_observations={};completed_anchors=set();blocked={}
    def register(pair,person=None,at=None):
        if not pair or not eligible(pair):return
        if person is not None and str(person).strip():person=material_subject(db,'bot_shared',model_json(list(pair)),person)
        scopes.add(pair[0])
        item=candidates.setdefault(pair,{'people':set(),'times':set(),'bounds':set()})
        # Legacy/service feedback may have no author (subject=''). That is
        # missing metadata, not a second sender contradicting the actual input.
        if person is not None and (not isinstance(person,str) or person.strip()):item['people'].add(str(person))
        if _time(at):item['times'].add(at)
    for row in payload:
        pair=identity('bot_shared',row['event'])
        register(pair,row['sender_id'],row['at'])
        if pair:
            provided[pair]=copy.deepcopy(row)
            provided[pair]['sender_id']=material_subject(db,'bot_shared',row['event'],row['sender_id'])
    for table in ('memory_rounds','memory_pending'):
        if table not in tables:continue
        for rowid,scope,person,event,question,answer,at in db.execute('SELECT rowid,scope,subject,event,question,answer,at FROM '+table):
            pair=identity(scope,event);register(pair,person,at)
            # Shared completed-round identities selected by the caller are the
            # authoritative batch anchors. Service activation is counted before
            # its SDK input is built; SOURCE/capture timestamps may legitimately
            # fall just after the final round's timestamp. Do not reinterpret
            # that latency as a different event or widen the batch cutoff.
            supplied=provided.get(pair)
            if (table=='memory_rounds' and scope=='bot_shared' and supplied
                and supplied['sender_id']==person and supplied['at']==at and _time(at) and at<=cutoff
                and (batch_floor is None or rowid>batch_floor[1])):
                completed_anchors.add(pair)
            if pair and eligible(pair):snippets.setdefault(pair,set()).add(question)
            if pair and answer:anchors.setdefault(pair,set()).add(answer)
    for table,person_column,text_column,time_column in OBSERVATION_POOLS:
        if table not in tables:continue
        columns=[r[1] for r in db.execute('PRAGMA table_info('+table+')')]
        for values in db.execute('SELECT * FROM '+table):
            row=dict(zip(columns,values));pair=identity(row['scope'],row['event'])
            register(pair,row.get(person_column),row.get(time_column))
            if not pair or not eligible(pair):continue
            if text_column and isinstance(row.get(text_column),str) and row[text_column]:
                snippets.setdefault(pair,set()).add(row[text_column])
            if table=='dialogue_feedback' and row.get('reply'):
                anchors.setdefault(pair,set()).add(row['reply'])
    # Unadopted ambient/failed rows can be the last surviving original. The
    # Journal no longer adopts every queued observation into each Work. Offer
    # those originals once here, without minting rounds or replaying a Work.
    if discard_unavailable and source_events is None:
        from context_protocol import event_message,protocol_input_scope
        from credential_redaction import redact
        for channel,event,person,raw,at,digest,status in checkpoint_inputs(db,tables,cutoff):
            pair=identity(channel,event)
            if not pair or not _time(at) or at>cutoff or not eligible(pair):continue
            register(pair,person,at)
            try:
                value=json.loads(raw)
                canonical=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))
                if (not isinstance(value,dict) or protocol_input_scope(value)!=channel
                    or str(value.get('message_id',''))!=str(event) or str(value.get('user_id',''))!=str(person)
                    or not digest or hashlib.sha256(canonical.encode()).hexdigest()!=digest):continue
            except (TypeError,ValueError):continue
            # Keep the protocol content typed as data; unavailable URLs are not
            # downloaded or presented as decoded images. Unknown receipt stays
            # unknown and cannot become a publishing/retry instruction.
            content={key:value[key] for key in ('message','notice_type','request_type','sub_type') if key in value}
            if not content:continue
            blocked[pair]=event_message({'scope':channel,'event_id':str(event),'sender_id':str(person),'at':at},
                redact(model_json({'protocol_input':content,'input_status':status})))
    def capture(item,logical,upper_bound=None):
        if source_events is not None and isinstance(item,dict) and 'event' in item:
            selected=identity(logical,item['event'])
            if not selected or not eligible(selected):return
        if not valid_material(item,logical):raise ValueError('semantic_collection_material_invalid')
        pair=identity(logical,item['event'])
        if not pair or not eligible(pair):return
        o=source({'role':'user','content':item['text']})
        register(pair,item['subject'],o.get('at'))
        if _time(upper_bound):candidates[pair]['bounds'].add(upper_bound)
        # Journals retain the original wire while saved captures have already
        # crossed the credential-removal boundary. Compare and offer the same
        # representation that remember persists, keeping immutable digests.
        mapped=material_storage_view(item);mapped.update(scope='bot_shared',event=model_json(list(pair)))
        materials.setdefault(pair,[]).append(mapped)
    def saved_materials():
        for logical,event,raw in db.execute('SELECT scope,event,material FROM memory_round_material'):
            if logical=='bot_shared' or _channel(logical):capture(json.loads(raw),logical)
    saved_materials()
    # Operator resets may archive only evidence, with no Journal at all.
    # This is real material, not a missing checksum or coverage certificate.
    if 'fishbot_operator_session_archives' in tables:
        for key,raw,sha in db.execute('SELECT scope,archive,sha FROM fishbot_operator_session_archives'):
            if hashlib.sha256(raw.encode()).hexdigest()!=sha:raise ValueError('semantic_collection_archive_integrity')
            channel=json.loads(key)
            if channel!='bot_shared' and not _channel(channel):continue
            for name,entry in json.loads(raw).get('evidence',{}).items():
                if name not in ('memory_rounds','memory_pending','memory_hold_rounds','memory_round_material'):continue
                columns=entry['columns']
                for values in entry['rows']:
                    if len(values)!=len(columns):raise ValueError('semantic_collection_archive_evidence_shape')
                    row=dict(zip(columns,values));logical=row.get('scope',channel)
                    if logical!=channel:raise ValueError('semantic_collection_archive_scope')
                    if name=='memory_round_material':capture(json.loads(row['material']),logical);continue
                    pair=identity(logical,row['event']);register(pair,row.get('subject'),row.get('at'))
                    if pair and eligible(pair) and row.get('question'):snippets.setdefault(pair,set()).add(row['question'])
                    if pair and row.get('answer'):anchors.setdefault(pair,set()).add(row['answer'])
    # Exact model bindings are platform metadata. Mirror only positively bound
    # native identities so shared recapture retains their real receipts/owners.
    if 'memory_message_sources' in tables:
        for logical,event,raw in db.execute("SELECT scope,event,data FROM memory_message_sources WHERE direction='model'").fetchall():
            if not _channel(logical):continue
            pair=identity(logical,event)
            if not pair or pair not in candidates or not eligible(pair):continue
            value=json.loads(raw)
            if (value.get('source_scope'),str(value.get('event_id')))!=(pair[0],pair[1]):raise ValueError('semantic_collection_binding_conflict')
            if material_subject(db,'bot_shared',model_json(list(pair)),value.get('sender_id')) not in candidates[pair]['people']:raise ValueError('semantic_collection_binding_conflict')
            key=model_json(list(pair))
            old=db.execute("SELECT data FROM memory_message_sources WHERE scope='bot_shared' AND event=? AND direction='model'",(key,)).fetchone()
            if old and json.loads(old[0])!=value:raise ValueError('semantic_collection_binding_conflict')
            if not old:
                import message_provenance
                message_provenance.put_model_if_missing(db,key,raw)
    # Discover material-only/archive-only inputs too, including silent images.
    for messages,container_at in _journals(db,tables):
        # A later timestamped input bounds preceding blocks without inventing
        # their original occurrence time. Container capture time is also real.
        upper=container_at if _time(container_at) else None;bounds={}
        for message in reversed(messages):
            o=source(message)
            if not o:continue
            if _time(o.get('at')):upper=o['at']
            if _time(upper):bounds[model_json([o['scope'],str(o['event_id'])])]=upper
        for item in snapshots(messages,'bot_shared',db=db):
            if source_events is not None and item['event'] not in source_events:continue
            if valid_material(item,'bot_shared'):
                capture(item,'bot_shared',bounds.get(item['event']))
                if item.get('complete') or not discard_unavailable:continue
            elif not discard_unavailable:raise ValueError('semantic_collection_material_invalid')
            # The verified Journal is real original material even when its
            # input or tool result exceeds the bounded capture schema. Offer the
            # exact physical blocks, never truncate them to pass validation.
            pair=identity('bot_shared',item['event'])
            if not pair or not eligible(pair):continue
            register(pair,item['subject'])
            if _time(bounds.get(item['event'])):candidates[pair]['bounds'].add(bounds[item['event']])
            for index,message in enumerate(messages):
                o=source(message)
                if not o or (o['scope'],str(o['event_id']))!=pair:continue
                register(pair,str(o['sender_id']),o.get('at'))
                end=next((j for j in range(index+1,len(messages)) if messages[j].get('role')=='user'),len(messages))
                block=copy.deepcopy(messages[index:end])
                if block not in raw_observations.setdefault(pair,[]):raw_observations[pair].append(block)
    for pair,message in blocked.items():
        if pair not in raw_observations and not any(m.get('complete') is True for m in materials.get(pair,[])):
            raw_observations[pair]=[[message]]
    wanted=[]
    for pair,item in candidates.items():
        if not item['times'] and not item['bounds']:raise ValueError('semantic_collection_time_missing')
        if pair not in completed_anchors and item['times'] and min(item['times'])<=cutoff<max(item['times']):raise ValueError('semantic_collection_time_conflict')
        if min(item['times'] or item['bounds'])<=cutoff:wanted.append(pair)
    if callable(recapture):
        for logical in sorted(scopes):
            events=[model_json(list(pair)) if logical=='bot_shared' else pair[1] for pair in wanted
                if (logical=='bot_shared' or pair[0]==logical) and not (discard_unavailable and batch_floor and pair not in completed_anchors
                    and min(candidates[pair]['times'] or candidates[pair]['bounds'])<=batch_floor[0])]
            if events:recapture(logical,events)
        saved_materials()
    missing=sum(not materials.get(pair) for pair in wanted)
    incomplete=sum(bool(materials.get(pair)) and not any(m.get('complete') is True for m in materials[pair]) for pair in wanted)
    if (missing or incomplete) and not discard_unavailable:raise ValueError('semantic_collection_material_missing_or_incomplete:missing='+str(missing)+',incomplete='+str(incomplete))
    output=Collected()
    def offer_unavailable(pair,captures,reason):
        texts=set(snippets.get(pair,set()))
        texts.update(m['text'] for m in captures if m.get('text'))
        raw=raw_observations.get(pair,[])
        images={image for m in captures for image in m.get('images',[])}
        for block in raw:
            for message in block:
                for part in message.get('content') if isinstance(message.get('content'),list) else []:
                    if isinstance(part,dict) and part.get('type')=='image_url':
                        url=(part.get('image_url') or {}).get('url')
                        if isinstance(url,str) and url.startswith('data:image/'):images.add(url)
        excluded=reason=='previous_checkpoint'
        output.discarded.append({'event':model_json(list(pair)),'source_scope':pair[0],
            'sender_ids':sorted(candidates[pair]['people']),'missing':reason,
            'available_text':[] if excluded else sorted(texts),'available_reply':[] if excluded else sorted(anchors.get(pair,set())),
            'available_observations':[] if excluded else raw,'images':sorted(images)})
    for pair in sorted(wanted,key=lambda p:(min(candidates[p]['times'] or candidates[p]['bounds']),p)):
        captures=materials.get(pair,[])
        if discard_unavailable and batch_floor and pair not in completed_anchors and min(candidates[pair]['times'] or candidates[pair]['bounds'])<=batch_floor[0]:
            offer_unavailable(pair,captures,'previous_checkpoint');continue
        if pair in raw_observations:
            offer_unavailable(pair,captures,'incomplete_original');continue
        if not any(m.get('complete') is True for m in captures):
            # Explicitly incomplete evidence never acquires a forged complete
            # material/coverage row. It is offered as available fragments only.
            offer_unavailable(pair,captures,'full_original' if not captures else 'incomplete_original')
            continue
        meta=candidates[pair]
        try:item=_select(captures)
        except ValueError:
            if not discard_unavailable:raise
            offer_unavailable(pair,captures,'conflicting_originals');continue
        if meta['people']!={item['subject']}:raise ValueError('semantic_collection_sender_conflict')
        replies={material_storage_view({'reply':reply})['reply'] for reply in anchors.get(pair,set())}
        if len(replies)>1:
            if not discard_unavailable:raise ValueError('semantic_collection_reply_conflict')
            offer_unavailable(pair,captures,'conflicting_originals');continue
        if replies:
            reply=next(iter(replies))
            if item.get('reply') and item['reply']!=reply:
                if not discard_unavailable:raise ValueError('semantic_collection_reply_conflict')
                offer_unavailable(pair,captures,'conflicting_originals');continue
            item['reply']=reply
        key=item['event'];at=min(meta['times'] or meta['bounds']);o=source({'role':'user','content':item['text']})
        row={'sender_id':item['subject'],'event':key,'user':item['text'],'bot':item.get('reply',''),'at':o.get('at') if _time(o.get('at')) else None,'observed_before':at,
             'source':{**o,'source_scope':pair[0]}}
        if row['at'] is not None:row.pop('observed_before')
        if pair in provided and str(provided[pair]['sender_id'])!=item['subject']:raise ValueError('semantic_collection_sender_conflict')
        db.execute('INSERT OR IGNORE INTO memory_pending(scope,subject,event,question,answer,at) VALUES(?,?,?,?,?,?)',
                   ('bot_shared',item['subject'],key,item['text'],item.get('reply',''),at))
        previous=db.execute('SELECT subject FROM memory_pending WHERE scope=? AND event=?',('bot_shared',key)).fetchone()
        if material_subject(db,'bot_shared',key,previous[0])!=item['subject']:raise ValueError('semantic_collection_sender_conflict')
        remember(db,'bot_shared',[item])
        saved=db.execute('SELECT material FROM memory_round_material WHERE scope=? AND event=?',('bot_shared',key)).fetchone()
        if not saved or not valid_material(json.loads(saved[0]),'bot_shared') or not json.loads(saved[0]).get('complete'):raise ValueError('semantic_collection_material_store_failed')
        # remember refuses conflicting immutable captures. Verify rather than
        # silently accepting its earlier representation as the complete batch.
        stored=json.loads(saved[0])
        if any(stored.get(k)!=item.get(k) for k in ('text','images','digest','subject','tools','native_reply','native_outputs','input_settlement','reply')):raise ValueError('semantic_collection_material_store_conflict')
        output.append(row)
    return output
