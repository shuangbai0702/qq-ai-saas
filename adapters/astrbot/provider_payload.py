"""Project a prepared request onto the owned Journal and final provider wire."""
import asyncio,copy,hashlib,inspect
from contextlib import nullcontext
import autonomy,message_provenance
from context_protocol import EVENT_CONTEXT_CURRENT,READONLY_CURRENT,model_json


def install_payload_hook(bind,ProviderOpenAIOfficial,current_message_event,*,delivery_current,stores,
                         preparation_phase,setting,metrics,model_journal_pending):
    prepare=ProviderOpenAIOfficial._prepare_chat_payload
    async def prepare_chat_payload(self,*args,**kwargs):
        image_owner=current_message_event.get()
        if image_owner and image_owner.get_extra('_hosted_lease') is not None:
            from semantic_media import collect_protocol_originals
            if not delivery_current(image_owner):raise asyncio.CancelledError('stale_model_image_request')
            media_store=stores.get(image_owner.get_platform_id())
            async with preparation_phase(image_owner,'protocol_images'):
                await collect_protocol_originals(image_owner,lambda:delivery_current(image_owner),
                                                 media_store.db if media_store else None,shared=bool(media_store and media_store.shared_context))
        from model_cache import auxiliary_model,is_foreground_event,routing_key,observe_payload
        model=auxiliary_model(current_message_event.get(),self)
        bound=inspect.signature(prepare).bind_partial(self,*args,**kwargs)
        if model is not None:
            bound.arguments['model']=model
        owned=stores.get(image_owner.get_platform_id()) if image_owner else None
        work=image_owner.get_extra('_hosted_pipeline') if image_owner else None
        if is_foreground_event(image_owner) and owned and owned.shared_context:
            import shared_context
            contexts=self._ensure_message_to_dicts(bound.arguments.get('contexts'))
            prompt=bound.arguments.get('prompt')
            # Projection precedes SDK deep-copy/media resolution. A lightweight
            # current prompt marks the boundary; the SDK still builds its real
            # image/audio/content parts exactly once afterwards.
            if prompt is not None:
                marker={'role':'user','content':prompt}
                contexts=shared_context.current_view(contexts+[marker],work.scope,work.event_id,service=work.source not in ('message','deferred_group'),system_prompt=bound.arguments.get('system_prompt'))
                if not contexts or contexts[-1]!=marker:raise ValueError('shared_context_current_prompt_changed')
                contexts=contexts[:-1]
            else:
                contexts=shared_context.current_view(contexts,work.scope,work.event_id,service=work.source not in ('message','deferred_group'),system_prompt=bound.arguments.get('system_prompt'))
            bound.arguments['contexts']=contexts
        from model_images import preparation_budget
        async with preparation_phase(image_owner,'sdk_payload'):
            with preparation_budget() if is_foreground_event(image_owner) else nullcontext():
                payload,query=await prepare(*bound.args,**bound.kwargs)
        journal_reason=None
        from context_transport import model_messages
        projected=model_messages(payload.get('messages'))
        from model_images import constrain_messages,request_memo
        image_event=current_message_event.get()
        from summary_material import source,digest,snapshots
        owned=stores.get(image_event.get_platform_id()) if image_event else None
        work=image_event.get_extra('_hosted_pipeline') if image_event else None
        foreground=is_foreground_event(image_event)
        if foreground and owned is None:
            from context_protocol import ContextRecoveryUnavailable
            raise ContextRecoveryUnavailable('A foreground request has no bot-owned append-only journal.')
        memory_capture=bool(foreground and not owned.shared_context and (setting(image_event)['config'].get('behavior') or {}).get('memory',True))
        signatures={};native_view=None
        if memory_capture:
            native_view=projected
            signatures={str(origin['event_id']):digest(m) for m in projected if (origin:=source(m)) and origin['scope']==work.scope}
        image_memo=request_memo(image_event)
        retained_media=None
        if foreground and owned and not owned.shared_context:
            existing=owned.model_journals.get(work.scope)
            if existing is not None and existing.last is not None:retained_media=existing.last.base
            elif owned.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fishbot_readonly_journals'").fetchone():
                from journal_storage import read_snapshot
                saved=read_snapshot(owned.db,model_json(work.scope))
                retained_media=saved.get('base',[]) if saved else None
        if owned and (memory_capture or foreground and owned.shared_context):
            if not delivery_current(image_event):raise asyncio.CancelledError('stale_model_image_request')
            if owned.db.in_transaction:raise ValueError('media_admission_requires_idle_transaction')
            from semantic_media import register_event
            staged_originals=list(image_event.get_extra('_hosted_media_originals') or [])
            with owned.db:register_event(owned.db,image_event,snapshots(projected,'bot_shared' if owned.shared_context else work.scope))
            image_event.set_extra('_hosted_media_originals',staged_originals)
        projected=await constrain_messages(projected,image_memo,retained_media)
        unprojected_for_journal=None
        if memory_capture and native_view is not None and len(native_view)>len(projected):
            unprojected_for_journal=await constrain_messages(native_view,image_memo,retained_media)
        fence=image_event.get_extra('_hosted_context_fence') if foreground else None
        if fence:
            owner,context_epoch,ids,scope,dependency=fence
            if (owner is not owned or owned.reflection.epoch()!=context_epoch or
                owned.reflection.context_dependency(ids,scope)!=dependency):
                from readonly_journal import ContextReconstructionDenied
                raise ContextReconstructionDenied('Memory dependency changed while preparing this request; stale context was not sent.')
        if image_event and image_event.get_extra('_hosted_lease') is not None and not delivery_current(image_event):
            raise asyncio.CancelledError('stale_model_image_request')
        if memory_capture:
            captured=snapshots(projected,work.scope,signatures)
            if owned and not (foreground and owned.shared_context):
                from semantic_media import register_event
                register_event(owned.db,image_event,captured)
                owned.db.commit()
                image_event.set_extra('_hosted_media_originals',[])
            image_event.set_extra('_hosted_summary_materials',captured)
            materials_acc=getattr(work,'summary_materials',None)
            if isinstance(materials_acc,list):materials_acc.extend(captured)
        internal_identity=image_event.get_extra('_hosted_internal_work') if image_event else None
        main_activation=bool(image_event and image_event.get_extra('_hosted_main_activation'))
        internal=bool(not main_activation and owned and work and work.source=='autonomous' and isinstance(internal_identity,dict) and internal_identity.get('id')==work.event_id)
        shared_mode=bool(foreground and owned)
        from web_cognition import read as read_cognition_edit
        cognition_edit=read_cognition_edit(owned.db) if shared_mode else None
        if shared_mode and setting(image_event).get('characterCardsEdit'):
            cognition_edit={**(cognition_edit or {}),'character_cards':{'cards':setting(image_event)['config'].get('characterCards',[]),'proof':setting(image_event)['characterCardsEdit'],'persona':setting(image_event)['config'].get('systemPrompt',''),'persona_proof':setting(image_event).get('personaEdit')}}
        if shared_mode:
            import shared_context
            image_event.set_extra('_hosted_journal_scope',shared_context.main_journal_scope(owned.db))
        if (foreground or internal) and isinstance(projected,list):
            from readonly_journal import ReadonlyJournal,visible_summary_ids,capacity_evidence
            from context_protocol import request_identity,system_head,ContextRecoveryUnavailable
            import shared_context
            key=shared_context.main_journal_scope(owned.db) if foreground or main_activation else ('autonomous',work.event_id)
            journal=owned.model_journals.pop(key,None)
            if journal is None:journal=ReadonlyJournal(owned.db,key if isinstance(key,str) else None)
            owned.model_journals[key]=journal
            if shared_mode:
                normalized={'messages':copy.deepcopy(projected)}
                self._sanitize_assistant_messages(normalized)
                projected=normalized['messages']
                current_native=shared_context.native_tail(projected,work.scope,work.event_id)[0] if work.source in ('message','deferred_group') else None
                already_current=bool(journal.last and any((o:=source(m)) and o['scope']==work.scope and str(o['event_id'])==str(work.event_id) for m in journal.last.base))
                additions=shared_context.queued(owned.db,setting(image_event)['config'],journal,owned.shared_group_limit,current=(work.scope,str(work.event_id),current_native) if current_native else None) if owned.shared_context else ([current_native] if current_native and not already_current else [])
                additions=await constrain_messages(additions,image_memo)
                projected=shared_context.refresh_deliveries(projected,owned.db,journal)
                if journal.last and setting(image_event).get('systemChangePermitId') and setting(image_event).get('personaEdit'):
                    from web_base import persona_view
                    projected=persona_view(journal.last.base,projected,setting(image_event)['personaEdit'],setting(image_event)['config'].get('systemPrompt',''))
                    if setting(image_event).get('characterCardsEdit'):
                        from character_cards import layout
                        projected=layout(projected,setting(image_event)['config'].get('characterCards',[]),origins=setting(image_event)['characterCardsEdit']['origins'],persona=setting(image_event)['config'].get('systemPrompt',''))
                system_adoption=bool(setting(image_event).get('personaEdit')) and owned.system_contract.transition_available(
                    projected,setting(image_event).get('systemChangePermitId'),request_identity(),scope=key)
                projected,tools_seen=shared_context.compose(journal,projected,work.scope,work.event_id,additions,image_event.get_extra('_hosted_shared_tools'),service=work.source not in ('message','deferred_group'),self_id=image_event.get_self_id(),input_digest=image_event.get_extra('_hosted_shared_input_digest'),system_transition_authorized=system_adoption,web_base_authorized=bool(setting(image_event).get('personaEdit')),cognition_edit=cognition_edit,regeneration=bool(image_event.get_extra('_hosted_output_regeneration',False)))
                image_event.set_extra('_hosted_shared_tools',tools_seen)
                native_shared=[m for m in projected if not (m.get('role')=='user' and isinstance(m.get('content'),str) and m['content'].startswith((READONLY_CURRENT+'\n',EVENT_CONTEXT_CURRENT+'\n')))]
                new_tools=shared_context.native_tail(projected,work.scope,work.event_id)[1:] if work.source in ('message','deferred_group') else []
                for index,message in enumerate(native_shared):
                    if index>=len(journal.last.base if journal.last else []) and message.get('role') in ('assistant','tool') and message in new_tools:
                        message_provenance.bind_model_output(owned.db,key,work.scope,work.event_id,work.subject,native_shared,index)
                signatures={shared_context.event_key(o):digest(m) for m in native_shared if (o:=source(m))}
                captured=snapshots(native_shared,key,signatures,db=owned.db)
                from semantic_media import register_event
                register_event(owned.db,image_event,captured)
                image_event.set_extra('_hosted_media_originals',[])
                work.summary_materials.extend(captured)
                for item in captured:
                    original=source({'role':'user','content':item['text']})
                    if original:
                        at=original.get('at')
                        if type(at) not in (int,float) or not 0<at<float('inf'):
                            owned.reflection.checkpoint_issue(key,0,'input_timestamp_missing',{'event':item['event'],'source_scope':original['scope']})
                            continue
                        owned.db.execute('INSERT OR IGNORE INTO memory_pending VALUES(?,?,?,?,?,?)',(key,item['subject'],item['event'],item['text'],'',float(at)))
                        message_provenance.put(owned.db,key,item['event'],'incoming',{'sender_id':item['subject'],'source_scope':original['scope']})
                owned.db.commit()
                unprojected_for_journal=projected
                native_view=None
            chat_keys=[k for k in owned.model_journals if isinstance(k,str)]
            for old_key in chat_keys[:-8]:owned.model_journals.pop(old_key)
            epoch=owned.reflection.epoch()
            dependency=owned.reflection.context_dependency(visible_summary_ids(projected),key if foreground else None)
            stamp=(id(self),setting(image_event).get('generation'),setting(image_event).get('revision'),epoch,
                   hashlib.sha256(model_json({k:payload.get(k) for k in ('model','tools','tool_choice','reasoning_effort')}).encode()).hexdigest())
            group_turn=(work.scope,str(work.event_id),str(work.subject)) if foreground and image_event.get_extra('_hosted_group_round_history') and work.scope.startswith('group:') else None
            lease=setting(image_event)
            try:
                from memory_scope import retained_context_visible
                system_transition_authorized=False
                if foreground and journal.last is not None:
                    system_transition_authorized=bool(lease.get('personaEdit') or lease.get('characterCardsEdit')) and owned.system_contract.transition_available(projected,lease.get('systemChangePermitId'),request_identity(),scope=key)
                    if not system_transition_authorized:
                        from web_cognition import project as project_base
                        fixed=project_base(journal.last,cognition_edit)
                        fixed_system=fixed.base[:system_head(fixed.base)]
                        projected=fixed_system+projected[system_head(projected):]
                        if isinstance(unprojected_for_journal,list):
                            unprojected_for_journal=fixed_system+unprojected_for_journal[system_head(unprojected_for_journal):]
                if image_event.get_extra('_hosted_output_regeneration',False):
                    from public_output import REGENERATE
                    correction=image_event.get_extra('_hosted_output_correction') or REGENERATE
                    projected=[*projected,{'role':'user','content':correction}]
                    if isinstance(unprojected_for_journal,list):unprojected_for_journal=[*unprojected_for_journal,{'role':'user','content':correction}]
                prepared=journal.prepare(projected,stamp,group_turn=group_turn,
                                         reconstruction_authority=owned.reflection,reconstruction_scope=key,
                                         retirement=owned.reflection.reconstruction_stamp(key) if foreground else dependency,
                                         strict=foreground,compact_policy=foreground,guarded=foreground,
                                         retained_validator=(lambda wire:retained_context_visible(owned.db,wire,work.scope,str((lease['config'].get('behavior') or {}).get('ownerUin') or ''))) if foreground else None,
                                         unprojected=unprojected_for_journal,
                                         system_transition_authorized=system_transition_authorized,web_base_authorized=bool(lease.get('personaEdit')),cognition_edit=cognition_edit)
                if prepared:prepared.validation_dependency=dependency
                if prepared and main_activation:
                    from activity_context import tail_service
                    tail_service(prepared,journal,work)
                if prepared:
                    metrics.setdefault(image_event.get_platform_id(),{})['contextCapacity']={**capacity_evidence(prepared.usage),'candidate':True}
            except BaseException as error:
                if foreground and journal.last is None:owned.model_journals.pop(key,None)
                from model_cache import record_diagnostic
                evidence=model_json(owned.reflection and journal.refusal_evidence() or {})[:1024]
                record_diagnostic(image_event.get_extra('_hosted_lease'),{'kind':'context','phase':'foreground',
                    'workId':work.event_id,'resetReason':'journal_prepare_refused','resetDetail':type(error).__name__,
                    'diagnosticDetail':evidence})
                raise
            if prepared:
                journal_reason=prepared.reason or 'append'
                projected=prepared.wire
                if foreground:
                    seen={}
                    for m in prepared.base:
                        origin=source(m)
                        if origin:seen.setdefault(origin['scope'],set()).add(str(origin['event_id']))
                    image_event.set_extra('_hosted_model_seen_events',seen)
                model_journal_pending.set((owned,key,journal,prepared,epoch))
                if foreground:
                    from model_cache import expect_append_only_messages
                    expect_append_only_messages(projected)
                def stage_activation():
                    action=image_event.get_extra('_hosted_autonomous_action') or {}
                    if main_activation and action.get('autonomousMoment') is True and not action.get('continuation'):
                        from activation_rounds import record as record_activation
                        from activity_context import event_key as activation_event
                        record_activation(owned.db,key,activation_event(work,key),work.event_id,source_scope=work.scope,subject=str(image_event.get_self_id()),at=work.source_at)
                if main_activation:prepared.main_conversation=True
                if not journal.stage_candidate(prepared,on_stage=stage_activation):
                    from model_cache import record_diagnostic
                    record_diagnostic(image_event.get_extra('_hosted_lease'),{'kind':'context','phase':'inner_execution' if internal else 'foreground',
                        'workId':work.event_id,'resetReason':'candidate_stage_failed','resetDetail':journal.recovery_error or 'stage_refused'})
                    if prepared.reconstruction_permit and not prepared.reconstruction_consumed:
                        try:owned.reflection.settle_context_reconstruction(prepared.reconstruction_permit,False)
                        except Exception:pass
                    raise ContextRecoveryUnavailable('The exact request journal could not be persisted; no model request was submitted.')
                if main_activation:
                    image_event.set_extra('_hosted_main_request_staged',True)
                    if (image_event.get_extra('_hosted_autonomous_action') or {}).get('autonomousMoment'):
                        image_event.set_extra('_hosted_activation_admitted',True)
                if foreground and shared_mode:
                    owned.pipeline.request_inputs(work,prepared.base)
                from model_cache import record_diagnostic
                record_diagnostic(image_event.get_extra('_hosted_lease'),{'kind':'context','phase':'inner_execution' if internal else 'foreground',
                    'workId':work.event_id,'resetReason':prepared.reason or None,'resetDetail':prepared.detail or None,
                    'diagnosticDetail':prepared.retirement_deferred or None,
                    'baseChars':prepared.base_chars,
                    'layoutVersion':1,'journalScopeKind':'foreground' if foreground else 'inner_work',
                    'committedPrefixMessages':len(prepared.base),
                    'committedPrefixSha':hashlib.sha256(model_json(prepared.base).encode()).hexdigest()[:16],
                    'permitKind':'context_reconstruction' if prepared.reconstruction_permit else None,
                    'candidateAppendChars':(prepared.usage or {}).get('wireChars',0)-prepared.base_chars,
                    **prepared.usage})
        if isinstance(projected,list):payload['messages']=projected;query=projected
        cache_key=routing_key(image_event,self,payload.get('model'))
        if cache_key and 'prompt_cache_key' not in payload:payload['prompt_cache_key']=cache_key
        limit=autonomy.decision_token_limit.get()
        if limit is not None:payload['max_tokens']=limit
        if foreground and work:work.request_prepared=True
        observe_payload(payload,journal_reason)
        return payload,query

    bind(ProviderOpenAIOfficial,'_prepare_chat_payload',prepare_chat_payload)
