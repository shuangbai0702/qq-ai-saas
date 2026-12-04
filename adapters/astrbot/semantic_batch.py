"""A successful semantic batch replaces hot material, without per-event Coverage.

Members are opaque scoped hashes. They prove which transport blocks may leave,
not which facts a model must remember. No model-authored retirement whitelist.
"""
import copy,hashlib,json,time
from context_protocol import model_json,scoped_event_hash as event_key
from journal_storage import retired_members
from memory_policy import DEFAULT_SUMMARY_ROUNDS,origin

PURGE_VERSION=4


def initialize(db):
    db.execute('PRAGMA secure_delete=ON')
    db.execute('''CREATE TABLE IF NOT EXISTS memory_semantic_batches(
      checkpoint_id INTEGER PRIMARY KEY,scope TEXT NOT NULL,digest TEXT NOT NULL,
      members TEXT NOT NULL,cutoff REAL NOT NULL,state TEXT NOT NULL,
      created REAL NOT NULL,completed REAL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS memory_semantic_purges(
      checkpoint_id INTEGER PRIMARY KEY,completed REAL NOT NULL,cleanup_version INTEGER NOT NULL DEFAULT 0)''')
    if 'cleanup_version' not in {r[1] for r in db.execute('PRAGMA table_info(memory_semantic_purges)')}:
        db.execute('ALTER TABLE memory_semantic_purges ADD COLUMN cleanup_version INTEGER NOT NULL DEFAULT 0')


def owner_cleanup_stamp(db):
    from journal_storage import owner_members
    members=owner_members(db)
    return hashlib.sha256(model_json(sorted(members)).encode()).hexdigest() if members else None


def owner_cleanup_pending(db):
    stamp=owner_cleanup_stamp(db)
    if stamp is None:return False
    row=db.execute("SELECT detail FROM memory_checkpoint_issues WHERE scope='bot_shared' AND checkpoint_id=0 AND kind='owner_hot_cleanup' AND status='resolved'").fetchone()
    if not row:return True
    detail=json.loads(row[0])
    return detail.get('membersSha')!=stamp or detail.get('cleanupVersion',0)<PURGE_VERSION


def purge_owner_history(db):
    """Reuse proven owner retirement, without changing the active Journal."""
    import journal_storage
    members=journal_storage.owner_members(db)
    if not members:return
    if not db.in_transaction:db.execute('BEGIN')
    db.execute('SAVEPOINT owner_hot_cleanup')
    try:
        _purge_members(db,'bot_shared',members)
        journal_storage.retire_member_copies(db,'bot_shared',members)
        db.execute('RELEASE owner_hot_cleanup')
    except BaseException:
        db.execute('ROLLBACK TO owner_hot_cleanup');db.execute('RELEASE owner_hot_cleanup');raise


def permit(db,checkpoint_id):
    initialize(db)
    row=db.execute("SELECT digest,members,cutoff FROM memory_semantic_batches WHERE checkpoint_id=? AND state IN ('committed','retired')",(checkpoint_id,)).fetchone()
    return {'semanticBatch':True,'batchDigest':row[0],'batchMembers':json.loads(row[1]),'batchCutoff':row[2]} if row else {}


def discard_failed_service_inputs(db,scope):
    """Remove proven unsubmitted internal control inputs, never chat material.

    The caller owns the transaction. Missing or conflicting evidence protects
    the row; no material, round, checkpoint or delivery ledger is fabricated.
    """
    from context_protocol import source
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required={'memory_pending','memory_message_sources','pipeline_events','memory_rounds',
              'memory_round_material','pipeline_scope_work','pipeline_work_inputs'}
    if not required<=tables:return 0
    removed=0
    for event,subject,question,answer in db.execute('SELECT event,subject,question,answer FROM memory_pending WHERE scope=?',(scope,)).fetchall():
        if answer:continue
        origin_source=source({'role':'user','content':question})
        channel,identifier=origin(scope,event)
        if not origin_source or origin_source.get('kind')!='platform_service_not_user' or any(
            str(origin_source.get(key,''))!=str(value) for key,value in
            (('scope',channel),('event_id',identifier),('sender_id',subject))):continue
        shared=model_json([channel,identifier]);identities={(channel,identifier),('bot_shared',shared)}
        if (scope,str(event)) not in identities:continue
        # The service input speaks as the bot; the owner-contact Work is
        # addressed to the contact. Those principals need not be identical.
        ledgers=db.execute('SELECT subject,source,status,attempted,confirmed FROM pipeline_events WHERE scope=? AND event=?',(channel,identifier)).fetchall()
        if len(ledgers)!=1 or ledgers[0][1:]!=('owner_contact','error',0,0):continue
        work_subject=str(ledgers[0][0])
        bindings=db.execute("SELECT data FROM memory_message_sources WHERE scope=? AND event=? AND direction='model'",(scope,event)).fetchall()
        if len(bindings)!=1:continue
        try:binding=json.loads(bindings[0][0])
        except (TypeError,ValueError):continue
        if not isinstance(binding,dict) or 'input_digest' in binding or binding.get('outputs')!=[]:continue
        if any(str(binding.get(key,''))!=str(value) for key,value in
               (('source_scope',channel),('event_id',identifier))):continue
        if str(binding.get('sender_id','')) not in (str(subject),work_subject):continue
        settlement=binding.get('settlement')
        if not isinstance(settlement,dict) or settlement.get('status')!='error' or any(
            type(settlement.get(key)) is not int or settlement[key]!=0
            for key in ('planned','attempted','confirmed','confirmed_messages')):continue
        protected=False
        for logical,key in identities:
            for other_binding, in db.execute("SELECT data FROM memory_message_sources WHERE scope=? AND event=? AND direction='model'",(logical,key)):
                try:
                    if json.loads(other_binding)!=binding:protected=True
                except (TypeError,ValueError):protected=True
            for table in ('memory_rounds','memory_round_material','memory_pending_rounds','pipeline_scope_work'):
                if table in tables and db.execute('SELECT 1 FROM '+table+' WHERE scope=? AND event=?',(logical,key)).fetchone():protected=True
            if db.execute("SELECT 1 FROM pipeline_work_inputs WHERE scope=? AND event=? AND status='owned'",(logical,key)).fetchone():protected=True
            # A real input at either identity must never be removed along with
            # a service duplicate that happens to reuse its transport key.
            for other_subject,other_question,other_answer in db.execute('SELECT subject,question,answer FROM memory_pending WHERE scope=? AND event=?',(logical,key)):
                other=source({'role':'user','content':other_question})
                if other_answer or str(other_subject)!=str(subject) or not other or other.get('kind')!='platform_service_not_user' or any(
                    str(other.get(field,''))!=str(value) for field,value in
                    (('scope',channel),('event_id',identifier),('sender_id',subject))):protected=True
        if protected:continue
        import message_provenance
        for logical,key in identities:
            removed+=db.execute('DELETE FROM memory_pending WHERE scope=? AND event=?',(logical,key)).rowcount
            message_provenance.delete_event_directions(db,logical,key,('model','incoming'))
    return removed


def load(db,scope,payload,*,allow_empty=False):
    """Complete exact material, all images in the SAME summary model request."""
    from summary_material import valid_material
    materials={};images={};bindings={}
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for row in payload:
        event=str(row['event'])
        origin_scope,origin_event=origin(scope,event)
        if 'pipeline_scope_work' in tables and db.execute('SELECT 1 FROM pipeline_scope_work WHERE scope=? AND event=?',(origin_scope,origin_event)).fetchone():
            raise ValueError('semantic_batch_work_still_active')
        if 'pipeline_work_inputs' in tables and db.execute("SELECT 1 FROM pipeline_work_inputs WHERE scope=? AND event=? AND status='owned'",(origin_scope,origin_event)).fetchone():
            raise ValueError('semantic_batch_input_still_owned')
        saved=db.execute('SELECT material FROM memory_round_material WHERE scope=? AND event=?',(scope,event)).fetchone()
        if not saved:raise ValueError('semantic_batch_material_missing')
        item=json.loads(saved[0])
        if not valid_material(item,scope) or str(item['event'])!=event or not item.get('complete'):
            raise ValueError('semantic_batch_material_incomplete')
        materials[event]=item
        for image in item.get('images',[]):
            key=hashlib.sha256(image.encode()).hexdigest();images.setdefault(key,image);bindings.setdefault(key,[]).append(event)
    if not materials and not allow_empty:raise ValueError('semantic_batch_empty')
    return materials,list(images.values()),[{'id':key,'position':i+1,'events':bindings[key]} for i,key in enumerate(images)]


def verify(db,scope,materials,*,journal_proof=None):
    if journal_proof is not None:
        from summary_context import verify as verify_journal
        if journal_proof.get('scope')!=model_json(scope):raise ValueError('semantic_journal_scope_changed')
        verify_journal(db,journal_proof)
        return
    for event,item in materials.items():
        row=db.execute('SELECT material FROM memory_round_material WHERE scope=? AND event=?',(scope,event)).fetchone()
        if not row or json.loads(row[0])!=item:raise ValueError('semantic_batch_material_changed')


def semantic_claims(claims):
    """Selected semantic memory may retain scope/speaker, never original IDs."""
    result=copy.deepcopy(claims)
    for claim in result:
        for ref in claim.get('sourceRefs',[]):
            if ref.get('scope')=='bot_shared':
                try:
                    source_scope,original=json.loads(ref['event'])
                    if isinstance(source_scope,str) and source_scope.startswith(('private:','group:')):ref['scope']=source_scope
                except (ValueError,TypeError,KeyError):pass
            if not str(ref['event']).startswith('semantic:'):ref['event']='semantic:'+hashlib.sha256(str(ref['event']).encode()).hexdigest()
    return result


def cleanup_inputs(db,scope,cutoff,known=()):
    """Unadopted hot-copy identities, never model text or new business rounds.

    Read only identity/time columns. Existing Work/input/effect ownership is
    checked here and again by commit/purge; cleanup needs no model coverage.
    """
    discard_failed_service_inputs(db,scope)
    from memory_scope import valid_scope
    from input_reconciliation import checkpoint_inputs,ambient_retirement_candidates,unresolved_retirement_inputs
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    ambient=ambient_retirement_candidates(db,tables)
    unresolved=unresolved_retirement_inputs(db,tables,ambient)
    candidates={}
    def add(channel,event,person,at):
        if not valid_scope(channel) or scope!='bot_shared' and channel!=scope:return
        if type(at) not in (int,float) or not 0<=at<=cutoff:return
        identifier=model_json([channel,str(event)]) if scope=='bot_shared' and channel!=scope else str(event)
        if identifier in known or (channel,str(event)) in unresolved or (scope,identifier) in unresolved:return
        if 'pipeline_scope_work' in tables and db.execute('SELECT 1 FROM pipeline_scope_work WHERE scope=?',(channel,)).fetchone():return
        if 'pipeline_work_inputs' in tables and db.execute("SELECT 1 FROM pipeline_work_inputs WHERE scope=? AND event=? AND status='owned'",(channel,str(event))).fetchone():return
        item=candidates.setdefault(identifier,{'event':identifier,'source_scope':channel,'sender_ids':[],
            'missing':'not_adopted','available_text':[],'available_reply':[],
            'available_observations':[],'images':[]})
        if person and str(person) not in item['sender_ids']:item['sender_ids'].append(str(person))
    for channel,event,person,_,at,_,_ in checkpoint_inputs(db,tables,cutoff,ambient=ambient,include_payload=False):
        add(channel,event,person,at)
    pools=(('memory_pending','subject','at'),('social_samples','subject','created'),
           ('relation_evidence','subject','at'),('relation_events','subject','at'),
           ('dialogue_feedback','subject','at'),('companion_seen',None,'at'),('companion_signals',None,'at'))
    for table,person,clock in pools:
        if table not in tables:continue
        for channel,event,subject,at in db.execute('SELECT scope,event,'+(person or 'NULL')+','+clock+' FROM '+table+' WHERE '+clock+'<=?',(cutoff,)):
            add(channel,event,subject,at)
    return [candidates[key] for key in sorted(candidates)]


def commit(db,scope,checkpoint_id,materials,cutoff,*,discarded=(),administrator=None,request_id=None,journal_proof=None):
    """Called in the successful memory transaction; failures roll back all rows."""
    initialize(db);verify(db,scope,materials,journal_proof=journal_proof)
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    from input_reconciliation import ambient_retirement_candidates,unresolved_retirement_inputs
    unresolved=unresolved_retirement_inputs(db,tables,ambient_retirement_candidates(db,tables))
    events=set(materials)|{item['event'] for item in discarded}
    if any((scope,event) in unresolved or origin(scope,event) in unresolved for event in events):
        raise ValueError('semantic_batch_input_responsibility_pending')
    if discarded and (not administrator or not request_id):
        # Ordinary recovery is licensed only by this real complete checkpoint.
        # A partial checkpoint still requires its explicit administrator permit.
        checkpoint=db.execute('SELECT scope,round_count FROM memory_reconstruction_checkpoints WHERE id=?',(checkpoint_id,)).fetchone() if 'memory_reconstruction_checkpoints' in tables else None
        if not checkpoint or checkpoint[0]!=scope or checkpoint[1]<DEFAULT_SUMMARY_ROUNDS:raise PermissionError('administrator_authorization_required')
        administrator=f'automatic:{DEFAULT_SUMMARY_ROUNDS}_round_checkpoint';request_id='checkpoint:'+str(checkpoint_id)
    members=sorted(event_key(scope,event) for event in events)
    signature=hashlib.sha256(model_json({'scope':scope,'members':members,'materials':[materials[e]['digest'] for e in sorted(materials)]}).encode()).hexdigest()
    db.execute('INSERT INTO memory_semantic_batches VALUES(?,?,?,?,?,?,?,NULL)',(checkpoint_id,scope,signature,model_json(members),cutoff,'committed',time.time()))
    if discarded:
        db.execute('CREATE TABLE IF NOT EXISTS memory_semantic_discard_audit(checkpoint_id INTEGER PRIMARY KEY,administrator TEXT NOT NULL,request_id TEXT NOT NULL,missing_count INTEGER NOT NULL,incomplete_count INTEGER NOT NULL,conflict_count INTEGER NOT NULL,created REAL NOT NULL)')
        db.execute('INSERT INTO memory_semantic_discard_audit VALUES(?,?,?,?,?,?,?)',(checkpoint_id,administrator,request_id,sum(x['missing']=='full_original' for x in discarded),sum(x['missing']=='incomplete_original' for x in discarded),sum(x['missing']=='conflicting_originals' for x in discarded),time.time()))
    import semantic_media
    media=semantic_media.retire_batch(db,[image for m in [*materials.values(),*discarded] for image in m.get('images',[])],checkpoint_id,members,scope=scope)
    return media


def purge(db,checkpoint_id,*,preview=False):
    """After the replacement Journal commits, release exact batch rows."""
    # Keep transaction ownership with the caller even when this is its first
    # mutation: releasing an outermost SQLite savepoint would otherwise commit.
    if preview and not db.in_transaction:raise ValueError('semantic_preview_transaction_required')
    initialize(db)
    if not db.in_transaction:db.execute('BEGIN')
    db.execute('SAVEPOINT semantic_batch_purge')
    try:
        if not preview and db.execute('SELECT 1 FROM memory_semantic_purges WHERE checkpoint_id=? AND cleanup_version>=?',(checkpoint_id,PURGE_VERSION)).fetchone():
            db.execute('RELEASE semantic_batch_purge');return True
        result=_purge(db,checkpoint_id,preview=preview)
        if result and not preview:
            # The receipt and every cleanup (including archive verification)
            # commit or roll back together under the caller's transaction.
            db.execute('INSERT INTO memory_semantic_purges VALUES(?,?,?) ON CONFLICT(checkpoint_id) DO UPDATE SET completed=excluded.completed,cleanup_version=excluded.cleanup_version',(checkpoint_id,time.time(),PURGE_VERSION))
        db.execute('RELEASE semantic_batch_purge')
        return result
    except BaseException:
        db.execute('ROLLBACK TO semantic_batch_purge');db.execute('RELEASE semantic_batch_purge');raise


def _purge(db,checkpoint_id,*,preview=False):
    row=db.execute("SELECT scope,members,cutoff FROM memory_semantic_batches WHERE checkpoint_id=? AND state='retired'",(checkpoint_id,)).fetchone()
    if not row:return False
    scope,members=row[0],set(json.loads(row[1]))
    _purge_members(db,scope,members)
    if scope=='bot_shared':
        import hosted_memory,companion_state
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        counts={'researchTaskCopies':hosted_memory.retire_legacy_results(db,row[2]) if {'facts','fact_metadata'}<=tables else 0,
                'personaInterestCopies':companion_state.retire_persona_seeds(db,row[2]) if 'companion_interests' in tables else 0,
                'expiredTopics':companion_state.retire_expired_topics(db,row[2]) if 'companion_motives' in tables else 0}
        if any(counts.values()):
            # Content-free evidence shares the existing checkpoint receipt.
            db.execute("INSERT INTO memory_checkpoint_issues VALUES(?,?,?,'resolved',?,?,?) ON CONFLICT(scope,checkpoint_id,kind) DO UPDATE SET detail=excluded.detail,updated=excluded.updated",(scope,checkpoint_id,'legacy_cognitive_copy_cleanup',model_json(counts),time.time(),time.time()))
    import journal_storage
    journal_storage.retire_archived_members(db,checkpoint_id,verify_active=not preview)
    return True


def _purge_members(db,scope,members):
    """Exact hot-copy cleanup shared by checkpoint and owner retirements."""
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    from input_reconciliation import ambient_retirement_candidates,unresolved_retirement_inputs
    ambient=ambient_retirement_candidates(db,tables)
    unresolved=unresolved_retirement_inputs(db,tables,ambient)
    contact_columns={r[1] for r in db.execute('PRAGMA table_info(contacts)')} if 'contacts' in tables else set()
    events=set()
    targets=('memory_pending','memory_pending_rounds','memory_rounds')
    for table in (*targets,'memory_round_material','memory_message_sources','pipeline_scope_work','pipeline_work_inputs'):
        if table in tables:
            for channel,identifier in db.execute('SELECT scope,event FROM '+table+(' WHERE scope=?' if scope!='bot_shared' else ''),(scope,) if scope!='bot_shared' else ()):
                event=model_json([channel,str(identifier)]) if scope=='bot_shared' and channel!=scope else str(identifier)
                if event_key(scope,event) in members:events.add(event)
    # These exact source copies may outlive the hot memory rows (including a
    # retry after an older version purged them). Recover only hashed members.
    for table,column in (('social_samples','event'),('dialogue_feedback','event'),('relation_evidence','event'),('relation_events','event'),('companion_seen','event'),
                         ('companion_signals','event'),('pipeline_quote_sources','message'),('fishbot_shared_inputs','event')):
        if table not in tables:continue
        query='SELECT scope,'+column+' FROM '+table
        for channel,identifier in db.execute(query+(' WHERE scope=?' if scope!='bot_shared' else ''),(scope,) if scope!='bot_shared' else ()):
            event=model_json([channel,str(identifier)]) if scope=='bot_shared' and channel!=scope else str(identifier)
            if event_key(scope,event) in members:events.add(event)
    feedback_by_channel={}
    if 'companion_signals' in tables:
        for signal_event,quote,channel in db.execute("SELECT event,quote,scope FROM companion_signals WHERE kind='dialogue_feedback'"+(' AND scope=?' if scope!='bot_shared' else ''),(scope,) if scope!='bot_shared' else ()):
            try:feedback=json.loads(quote)
            except (ValueError,TypeError):continue
            if not isinstance(feedback,dict) or not feedback.get('reaction_event'):continue
            identifier=str(feedback['reaction_event'])
            feedback_by_channel.setdefault(channel,{}).setdefault(identifier,[]).append((signal_event,feedback))
            event=model_json([channel,identifier]) if scope=='bot_shared' and channel!=scope else identifier
            if event_key(scope,event) in members:events.add(event)
    for column in ('last_user_event','last_bot_event'):
        if column not in contact_columns:continue
        for channel,identifier in db.execute('SELECT scope,'+column+' FROM contacts WHERE '+column+' IS NOT NULL'+(' AND scope=?' if scope!='bot_shared' else ''),(scope,) if scope!='bot_shared' else ()):
            event=model_json([channel,str(identifier)]) if scope=='bot_shared' and channel!=scope else str(identifier)
            if event_key(scope,event) in members:events.add(event)
    # Recheck both identities under this cleanup transaction. A Work can have
    # acquired the source after summary loading; no subset may be erased then.
    for event in events:
        identities={(scope,event),origin(scope,event)}
        for channel,identifier in identities:
            if (channel,identifier) in unresolved:raise ValueError('semantic_batch_input_responsibility_pending')
            if 'pipeline_scope_work' in tables and db.execute('SELECT 1 FROM pipeline_scope_work WHERE scope=? AND event=?',(channel,identifier)).fetchone():
                raise ValueError('semantic_batch_work_still_active')
            if 'pipeline_work_inputs' in tables and db.execute("SELECT 1 FROM pipeline_work_inputs WHERE scope=? AND event=? AND status='owned'",(channel,identifier)).fetchone():
                raise ValueError('semantic_batch_input_still_owned')
    # Snapshot uniqueness before any pending rows leave; iteration order must
    # not turn an ambiguous shared timestamp into apparently unique evidence.
    legacy_contacts=set()
    if 'last_user_event' in contact_columns and 'memory_pending' in tables:
        legacy_contacts=set(db.execute('''SELECT c.scope,p.event FROM contacts c JOIN memory_pending p
          ON p.scope=c.scope AND p.subject=c.subject AND p.at=c.last_user
          WHERE c.last_user_event IS NULL AND
          (SELECT count(*) FROM memory_pending m WHERE m.scope=c.scope AND m.subject=c.subject AND m.at=c.last_user)=1'''))
    identities={identity for event in events for identity in ((scope,event),origin(scope,event))}
    if {'social_samples','social_patterns','expression_reinforcement'}<=tables:
        import social
        social.retire_sources(db,identities)
    if {'companion_interests','companion_motives'}<=tables:
        import companion_state
        companion_state.retire_sources(db,identities)
    if 'companion_mood' in tables:
        import emotion_state
        emotion_state.retire_sources(db,identities)
    semantic_sources={}
    for table,channel_column,event_column in (('facts','scope','event'),('memory_agreements','source_scope','source_event')):
        if table in tables and events:
            indexed={}
            for rowid,channel,identifier in db.execute('SELECT rowid,'+channel_column+','+event_column+' FROM '+table):
                indexed.setdefault((channel,identifier),[]).append(rowid)
            semantic_sources[table]=(event_column,indexed)
    for event in events:
        channel,identifier=origin(scope,event)
        identities={(scope,event),(channel,identifier)}
        if {'last_user_event','last_bot_event'}<=contact_columns:
            # Legacy incoming uses the same observation timestamp and author
            # as memory_pending. Never infer identity from matching text.
            if (channel,identifier) in legacy_contacts:
                db.execute('UPDATE contacts SET last_user_event=? WHERE scope=? AND last_user_event IS NULL',(identifier,channel))
            db.execute("UPDATE contacts SET last_text='',last_user_event=NULL WHERE scope=? AND last_user_event=?",(channel,identifier))
            db.execute("UPDATE contacts SET last_output='',last_bot_event=NULL WHERE scope=? AND last_bot_event=?",(channel,identifier))
        for table in targets:
            if table in tables:
                for logical,key in identities:
                    db.execute('DELETE FROM '+table+' WHERE scope=? AND event=?',(logical,key))
        if 'memory_round_material' in tables:
            import summary_material
            summary_material.delete_round_material_events(db,identities)
        if 'memory_message_sources' in tables:
            import message_provenance
            message_provenance.delete_event_rows(db,identities)
            message_provenance.delete_event_directions(db,scope,event)
        # Exact source and shared copies, never a TTL sweep.
        for table in ('dialogue_feedback','social_samples','memory_pending','relation_events','companion_seen'):
            if table in tables:
                db.executemany('DELETE FROM '+table+' WHERE scope=? AND event=?',identities)
        if 'relation_evidence' in tables:
            import relationships
            relationships.delete_relation_evidence_events(db,identities)
        if 'pipeline_quote_sources' in tables:
            db.executemany('DELETE FROM pipeline_quote_sources WHERE scope=? AND message=?',identities)
        active=bool('pipeline_work_inputs' in tables and db.execute("SELECT 1 FROM pipeline_work_inputs WHERE scope=? AND event=? AND status='owned'",(channel,identifier)).fetchone())
        active=active or bool('pipeline_scope_work' in tables and db.execute('SELECT 1 FROM pipeline_scope_work WHERE scope=? AND event=?',(channel,identifier)).fetchone())
        if 'fishbot_shared_inputs' in tables and not active:
            db.executemany('DELETE FROM fishbot_shared_inputs WHERE scope=? AND event=?',identities)
        if 'companion_signals' in tables:
            # Signals are quote evidence, not the derived companion state.
            db.executemany('DELETE FROM companion_signals WHERE scope=? AND event=?',identities)
            for logical,key in identities:
                semantic='semantic:'+event_key(logical,key)
                indexed=feedback_by_channel.get(logical,{})
                for signal_event,feedback in indexed.pop(key,[]):
                    feedback['reaction_event']=semantic
                    feedback.pop('quote',None)
                    db.execute("UPDATE companion_signals SET quote=? WHERE scope=? AND event=? AND kind='dialogue_feedback'",(model_json(feedback),logical,signal_event))
                    indexed.setdefault(semantic,[]).append((signal_event,feedback))
        if 'memory_message_sources' in tables:
            import message_provenance
            message_provenance.delete_event_directions(db,channel,identifier)
        if 'pipeline_work_inputs' in tables:
            # Minimal identity/status/receipt fencing remains a system ledger;
            # it is not model memory and no longer contains the raw request.
            for logical,key in identities:
                if (logical,key) in ambient:
                    db.execute("UPDATE pipeline_work_inputs SET status='settled_retired_observation' WHERE scope=? AND event=? AND status='deferred'",(logical,key))
            db.executemany("""UPDATE pipeline_work_inputs SET payload=NULL,
              status=CASE WHEN status='blocked_recovery' THEN 'settled_retired_observation' ELSE status END
              WHERE scope=? AND event=? AND status<>'owned'""",identities)
            if 'voice' in {r[1] for r in db.execute('PRAGMA table_info(pipeline_work_inputs)')}:
                db.executemany("UPDATE pipeline_work_inputs SET voice=NULL WHERE scope=? AND event=? AND payload IS NULL",identities)
            if 'video' in {r[1] for r in db.execute('PRAGMA table_info(pipeline_work_inputs)')}:
                db.executemany("UPDATE pipeline_work_inputs SET video=NULL WHERE scope=? AND event=? AND payload IS NULL",identities)
        for table,(column,indexed) in semantic_sources.items():
            matching=indexed.pop((channel,identifier),[])
            if matching:
                semantic='semantic:'+event_key(channel,identifier)
                if table=='memory_agreements':
                    import agreement_state
                    agreement_state.rebind_agreement_source_events(db,matching,semantic)
                else:
                    db.executemany('UPDATE '+table+' SET '+column+'=? WHERE rowid=?',((semantic,rowid) for rowid in matching))
                indexed.setdefault((channel,semantic),[]).extend(matching)
    # Original ID lists are no longer model memory or checkpoint dependencies.
    if 'memory_summaries' in tables:
        if scope=='bot_shared':db.execute("UPDATE memory_summaries SET sources='[]'")
        else:db.execute("UPDATE memory_summaries SET sources='[]' WHERE scope=?",(scope,))
    import core_note as core_note_store
    core_note_store.clear_sources(db)
    # Recovery archives obey the same successful exact-batch retirement.
    # They may keep uncompressed evidence and System, never a retired copy.
    if 'pipeline_events' in tables and 'request' in {r[1] for r in db.execute('PRAGMA table_info(pipeline_events)')}:
        import pipeline_tools
        pipeline_tools.retire_batch(db,scope,members)
