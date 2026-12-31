"""Provider wire hooks: Journal projection, SystemContract pinning, and unified chat/stream lifecycle."""
import asyncio,copy,hashlib,time
from contextlib import aclosing,asynccontextmanager,ExitStack
from contextvars import ContextVar
from pathlib import Path
import autonomy
import bot_pipeline
from context_protocol import model_json
from model_cache import DEFAULT_OUTPUT_TOKENS,FALLBACK_OUTPUT_TOKENS
from output_sanitize import sanitize_new_response,suppress_separate_reasoning


class CompressionAdministratorRequired(RuntimeError):pass


def install_provider_hooks(ProviderOpenAIOfficial,current_message_event,settings,stores,metrics,*,setting,current,delivery_current,provider_for,inject,bind=setattr):
    resolve_image=ProviderOpenAIOfficial._resolve_image_part
    model_journal_pending=ContextVar('fishbot_model_journal_pending',default=None)

    from model_cache import preparation_phase

    async def resolve_image_part(self,image_url,*,image_detail=None):
        from model_images import preparation_remaining
        remaining=preparation_remaining()
        if remaining is None:return await resolve_image(self,image_url,image_detail=image_detail)
        if remaining>0:
            try:return await asyncio.wait_for(resolve_image(self,image_url,image_detail=image_detail),remaining)
            except TimeoutError:pass
        return {'type':'text','text':'[图片未传入：本次图片准备超时；不要推测图片内容。]'}

    bind(ProviderOpenAIOfficial,'_resolve_image_part',resolve_image_part)

    def settle_journal(event,success):
        if not event:return
        pending=model_journal_pending.get()
        if not pending:return
        model_journal_pending.set(None)
        owned,key,journal,prepared,epoch=pending
        from readonly_journal import visible_summary_ids
        from model_cache import submission_stage,record_diagnostic
        stage=None if success else submission_stage()
        submitted_unknown=bool(stage and stage!='request_not_sent')
        retained=False;settled_state='abort'
        if event.get_extra('_hosted_internal_work') and not event.get_extra('_hosted_main_activation'):
            valid=(current(event) and delivery_current(event) and stores.get(event.get_platform_id()) is owned
                   and owned.model_journals.get(key) is journal and owned.reflection.epoch()==epoch)
            material_current=owned.reflection.context_dependency(visible_summary_ids(prepared.state))==prepared.retirement
            if success and valid:retained=journal.commit(prepared);settled_state='commit'
            elif valid and material_current and submitted_unknown:retained=journal.retain_submitted(prepared);settled_state='submitted_unknown_retained'
            elif valid and material_current:journal.abort_candidate(prepared)
            else:journal.retire_committed(prepared,'authority_changed');settled_state='retire'
        else:
            same_owner=(stores.get(event.get_platform_id()) is owned and owned.model_journals.get(key) is journal)
            latest=journal.serial==prepared.serial
            valid=False;material_current=True
            if same_owner:
                valid=current(event) and owned.reflection.epoch()==epoch
                material_current=owned.reflection.context_dependency(visible_summary_ids(prepared.state),key)==prepared.validation_dependency
            elif not owned.reflection.closed:
                if submitted_unknown:retained=journal.retain_submitted(prepared);settled_state='submitted_unknown_retained'
                else:journal.abort_candidate(prepared)
            if same_owner and latest:
                if owned.reflection.epoch()!=epoch:
                    journal.retire_committed(prepared,'memory_state_changed');settled_state='retire'
                elif submitted_unknown:
                    retained=journal.retain_submitted(prepared);settled_state='submitted_unknown_retained'
                elif success and valid:
                    retained=journal.commit(prepared);settled_state='commit'
                elif not material_current:
                    journal.abort_candidate(prepared)
                else:journal.abort_candidate(prepared)
        if success and retained and owned is not None:
            from compression_admin import clear_force_compress_offer
            clear_force_compress_offer(owned,key,reason='foreground_succeeded')
        record_diagnostic(event.get_extra('_hosted_lease'),{'kind':'context_result','phase':'inner_execution' if event.get_extra('_hosted_internal_work') else 'foreground',
            'status':settled_state if retained else ('not_retained' if success else settled_state),
            'reason':None if retained and success else 'request_submitted_unknown' if retained else 'candidate_or_size_boundary' if success and valid and material_current else 'request_failed' if valid and material_current else 'summary_changed_during_request' if valid else 'authority_changed',
            'resetDetail':prepared.detail,'diagnosticDetail':(getattr(journal,'recovery_error',None) or prepared.retirement_deferred or stage or None),**(prepared.usage or {})})

    from provider_payload import install_payload_hook
    install_payload_hook(bind,ProviderOpenAIOfficial,current_message_event,delivery_current=delivery_current,
                         stores=stores,preparation_phase=preparation_phase,setting=setting,
                         metrics=metrics,model_journal_pending=model_journal_pending)
    provider_overrides=ProviderOpenAIOfficial._apply_provider_specific_request_overrides

    def request_overrides(self,payload,extra_body):
        from model_cache import auxiliary_model,review_reasoning_effort,effective_output_tokens,output_limit_cap,record_output_limit
        model=auxiliary_model(current_message_event.get(),self)
        if model is not None:
            payload['model']=model
            extra_body.pop('model',None)
        active_model=payload.get('model')
        # Main dialogue and automatic/manual compression share upstream-max or 64K default,
        # auto-capped to 32K if the upstream deterministically rejects >32K.
        if not any(key in payload or key in extra_body for key in ('max_tokens','max_completion_tokens')):
            extra_body['max_tokens']=effective_output_tokens(self,active_model)
        else:
            cap=output_limit_cap(self,active_model)
            if cap is not None:
                for container in (payload,extra_body):
                    for key in ('max_tokens','max_completion_tokens'):
                        if type(container.get(key)) is int and container[key]>cap:
                            container[key]=cap
        provider_overrides(self,payload,extra_body)
        review,effort=review_reasoning_effort(self)
        if review:
            payload.pop('reasoning_effort',None);extra_body.pop('reasoning_effort',None)
            if effort is not None:extra_body['reasoning_effort']=effort
        limit=autonomy.decision_token_limit.get()
        if limit is not None:
            completion_limit='max_completion_tokens' in extra_body or 'max_completion_tokens' in payload
            for key in ('max_tokens','max_completion_tokens'):
                payload.pop(key,None);extra_body.pop(key,None)
            extra_body['max_completion_tokens' if completion_limit else 'max_tokens']=limit
        applied=next((container[k] for container in (extra_body,payload) for k in ('max_completion_tokens','max_tokens') if type(container.get(k)) is int),None)
        record_output_limit(applied)

    bind(ProviderOpenAIOfficial,'_apply_provider_specific_request_overrides',request_overrides)

    def active_query_model(provider,payloads):
        from model_cache import auxiliary_model
        return auxiliary_model(current_message_event.get(),provider) or payloads.get('model')

    def should_fallback_output_limit(provider,payloads,error):
        from model_cache import output_limit_rejected,current_output_limit,effective_output_tokens
        if not output_limit_rejected(error):return False
        sent=current_output_limit()
        if sent is None:
            explicit=payloads.get('max_completion_tokens',payloads.get('max_tokens'))
            sent=explicit if type(explicit) is int else effective_output_tokens(provider,active_query_model(provider,payloads))
        return type(sent) is int and sent>FALLBACK_OUTPUT_TOKENS

    # Keep AstrBot's ordinary tool runner and response settlement. Switch the
    # HTTP read only after the one authorized journal candidate was prepared.
    if hasattr(ProviderOpenAIOfficial,'_query'):
        original_query=ProviderOpenAIOfficial._query
        async def query_with_fallback(provider,payloads,tools,**options):
            from model_cache import remember_output_limit_fallback
            saved=dict(payloads)
            try:return await original_query(provider,dict(saved),tools,**options)
            except Exception as error:
                if not should_fallback_output_limit(provider,saved,error):raise
                remember_output_limit_fallback(provider,active_query_model(provider,saved))
                return await original_query(provider,dict(saved),tools,**options)
        async def query(self,payloads,tools,**options):
            from model_cache import main_attempt
            from main_model import query as main_query
            attempt=main_attempt(self)
            if attempt is None:return await query_with_fallback(self,payloads,tools,**options)
            event=current_message_event.get()
            return await main_query(self,query_with_fallback,payloads,tools,options,attempt,lambda:delivery_current(event))
        bind(ProviderOpenAIOfficial,'_query',query)

    if hasattr(ProviderOpenAIOfficial,'_query_stream'):
        original_query_stream=ProviderOpenAIOfficial._query_stream
        async def query_stream(self,payloads,tools,**options):
            from model_cache import remember_output_limit_fallback
            saved=dict(payloads);yielded=False
            try:
                async with aclosing(original_query_stream(self,dict(saved),tools,**options)) as responses:
                    async for item in responses:
                        yielded=True
                        yield item
                return
            except Exception as error:
                if yielded or not should_fallback_output_limit(self,saved,error):raise
                remember_output_limit_fallback(self,active_query_model(self,saved))
            async with aclosing(original_query_stream(self,dict(saved),tools,**options)) as responses:
                async for item in responses:
                    yield item
        bind(ProviderOpenAIOfficial,'_query_stream',query_stream)

    chat=ProviderOpenAIOfficial.text_chat;stream=ProviderOpenAIOfficial.text_chat_stream

    async def writer_enter(st,event,foreground):
        if st is None or not event:return None
        if foreground:
            from shared_context import main_journal_scope
            main_journal_scope(st.db)
        if not (foreground or (st.shared_context and event.get_extra('_hosted_internal_work'))):return None
        await st.model_writer.acquire()
        event.set_extra('_hosted_model_writer',st)
        try:
            from voice_inputs import ready
            await ready(st,lambda:current(event) and delivery_current(event))
        except BaseException:
            st.model_writer.release();raise
        if not current(event) or not delivery_current(event):
            st.model_writer.release();raise asyncio.CancelledError('stale_shared_context_writer')
        if st.shared_context and foreground:
            from shared_context import JOURNAL_SCOPE
            event.set_extra('_hosted_journal_scope',JOURNAL_SCOPE)
        return st.model_writer

    def record_shared_completion(provider,st,event,response):
        if not event:return
        event.set_extra('_hosted_model_tools_pending',bool(getattr(response,'tools_call_name',None)))
        if not st:return
        main_activation=event.get_extra('_hosted_main_activation')
        if not st.shared_context:return
        if event.get_extra('_hosted_internal_work') and not main_activation:return
        from shared_context import main_journal_scope,settle_inputs,event_key
        logical=main_journal_scope(st.db)
        journal=st.model_journals.get(logical)
        if journal and journal.last:
            work=event.get_extra('_hosted_pipeline')
            if not getattr(response,'tools_call_name',None) and response.completion_text:
                message={'role':'assistant','content':response.completion_text or ''}
                # Keep assistant history wire-compatible with reasoning providers
                # (e.g. DeepSeek V4 / MiMo) that require reasoning_content on Turn 2+.
                convert=getattr(provider,'_finally_convert_payload',None)
                if callable(convert):
                    try:
                        model_name=(getattr(provider,'model_name',None) or (getattr(provider,'provider_config',None) or {}).get('model') or '')
                        converted={'model':model_name,'messages':[copy.deepcopy(message)]}
                        convert(converted)
                        if isinstance(converted.get('messages'),list) and converted['messages'] and isinstance(converted['messages'][0],dict):
                            message=converted['messages'][0]
                    except Exception:pass
                journal.append_completion(message,model_origin=(work.scope,work.event_id,work.subject))
            if not main_activation:st.pipeline.seen_inputs(work,journal.last.base)
            from summary_material import snapshots,remember
            current_id=event_key({'scope':work.scope,'event_id':work.event_id})
            materials=snapshots(journal.last.base,logical,db=st.db)
            for item in materials:
                actual=st.db.execute('SELECT answer FROM memory_rounds WHERE scope=? AND event=?',(logical,item['event'])).fetchone()
                item['reply']=actual[0] if actual else ''
                if item['event']==current_id and getattr(response,'tools_call_name',None):item['complete']=False
            remember(st.db,logical,materials)
            work.summary_materials.extend(materials)
            if st.shared_context:settle_inputs(st.db,journal)

    def resolve_provider_attempt(provider):
        from model_cache import begin_attempt,current_lease,is_foreground_event
        event=current_message_event.get();lease=current_lease(event,provider)
        system_store=stores.get(event.get_platform_id()) if event else None
        if system_store is None and isinstance(lease,dict) and lease.get('root'):
            root=str(Path(lease['root']).resolve())
            system_store=next((candidate for candidate in stores.values() if str(candidate.root.resolve())==root),None)
        foreground=is_foreground_event(event)
        attempt_token=begin_attempt(event,provider,system_contract=getattr(system_store,'system_contract',None) if foreground else None,
                                    system_permit_id=lease.get('systemChangePermitId') if foreground and isinstance(lease,dict) else None)
        return event,lease,system_store,foreground,attempt_token

    async def prepare_foreground_turn(event,system_store,foreground):
        async with preparation_phase(event,'writer_wait'):
            writer=await writer_enter(system_store,event,foreground)
        config_token=None;pinned_lease=None
        try:
            work=event.get_extra('_hosted_pipeline') if event else None
            if foreground and system_store and getattr(work,'source',None)=='message' and not work.request_prepared:
                scope='bot_shared' if system_store.shared_context else work.scope
                failure=system_store.reflection.dialogue_failure(scope)
                if failure:
                    event.set_extra('_hosted_compression_failure',failure.get('category'))
                    raise CompressionAdministratorRequired('compression_requires_administrator')
            if foreground:
                from web_base import pin_request
                from model_cache import pin_request_configuration
                pinned_lease=settings.get(event.get_platform_id()) if event else None
                if pinned_lease is None:raise asyncio.CancelledError('stale_member_lease')
                config_token=pin_request(event,pinned_lease)
                pin_request_configuration(pinned_lease)
            if foreground and system_store:
                import periodic_guidance
                async with preparation_phase(event,'periodic_guidance'):
                    await periodic_guidance.prepare_goals(system_store,event,setting(event),lambda:current(event) and delivery_current(event))
            return writer,config_token,pinned_lease
        except BaseException:
            from web_base import release_request
            release_request(config_token)
            if writer:writer.release()
            raise

    def record_provider_failure(error):
        from model_cache import finish_attempt,record_error_site,context_rejection_category,AppendOnlyWireViolation
        from readonly_journal import ContextPrefixViolation,ContextReconstructionDenied,ContextRecoveryUnavailable
        from context_protocol import SystemContractViolation
        finish_attempt('failed',reason=type(error).__name__)
        record_error_site(error)
        e=current_message_event.get()
        if e and current(e) and e.get_platform_id() in metrics:
            metric=metrics[e.get_platform_id()];metric['failures']=metric.get('failures',0)+1
            metric['lastFailure']={'time':time.time(),'type':type(error).__name__}
            e.set_extra('_hosted_model_error',True)
            e.set_extra('_hosted_model_error_type',type(error).__name__)
            rejection=context_rejection_category(error)
            if rejection:
                e.set_extra('_hosted_model_error_category',rejection)
                owned=stores.get(e.get_platform_id())
                if owned is not None:
                    from compression_admin import record_force_compress_offer
                    jscope='bot_shared' if owned.shared_context else bot_pipeline.delivery_scope(e)
                    record_force_compress_offer(owned,jscope,rejection,work_id=getattr(e.get_extra('_hosted_pipeline'),'event_id',None))
            if isinstance(error,(ContextPrefixViolation,ContextReconstructionDenied,ContextRecoveryUnavailable,SystemContractViolation,AppendOnlyWireViolation)):
                e.set_extra('_hosted_context_guard_error',type(error).__name__)
                bot_pipeline.stop(e,'context_integrity:'+type(error).__name__,'error')

    def record_foreground_metrics(e,response,started,system_prompt):
        if e and current(e) and e.get_platform_id() in metrics:
            m=metrics[e.get_platform_id()];m['successes']=m.get('successes',0)+1
            raw=response.raw_completion
            m['lastCall']={'time':time.time(),'model':getattr(raw,'model',None),'responseId':getattr(raw,'id',None),'latencyMs':round((time.time()-started)*1000),'promptHash':hashlib.sha256(str(system_prompt or '').encode()).hexdigest(),'usageReportedTotal':getattr(getattr(raw,'usage',None),'total_tokens',None)}
            from model_cache import usage_evidence
            m['lastCall'].update(usage_evidence(response))
            if not e.get_extra('_hosted_internal_work'):
                from astrbot.core import logger
                logger.info('FISHBOT_MODEL_USAGE '+model_json({'botId':e.get_platform_id(),'phase':'foreground','eventId':str(getattr(e.message_obj,'message_id','')),'scope':bot_pipeline.delivery_scope(e),**m['lastCall']}))

    @asynccontextmanager
    async def provider_attempt(provider):
        # The writer may be released before yielding a committed final response.
        # Other resources remain owned until the SDK returns or closes the stream.
        from model_cache import finish_attempt,reset_attempt,record_error_site
        from web_base import release_request
        with ExitStack() as cleanup:
            cleanup.callback(model_journal_pending.reset,model_journal_pending.set(None))
            event,lease,store,foreground,token=resolve_provider_attempt(provider)
            cleanup.callback(reset_attempt,token)
            try:
                writer,config_token,pinned=await prepare_foreground_turn(event,store,foreground)
                cleanup.callback(release_request,config_token)
                writer_scope=cleanup.enter_context(ExitStack())
                if writer:writer_scope.callback(writer.release)
                yield store,foreground,pinned if pinned is not None else lease,writer_scope.close
            except Exception as error:
                record_provider_failure(error)
                raise
            except (asyncio.CancelledError,GeneratorExit) as error:
                finish_attempt('canceled',reason='cancelled' if isinstance(error,asyncio.CancelledError) else 'stream_not_exhausted')
                if isinstance(error,asyncio.CancelledError):record_error_site(error)
                raise
            finally:
                # A committed candidate has already been detached by settle_journal.
                settle_journal(event,False)

    async def text_chat(self,*args,**kwargs):
        from model_cache import finish_attempt,record_diagnostic
        started=time.time()
        async with provider_attempt(self) as (system_store,foreground,lease,_):
            b=inject(chat,self,args,kwargs)
            response=await chat(*b.args,**b.kwargs)
            e=current_message_event.get()
            if foreground:suppress_separate_reasoning(response,e)
            sanitize_new_response(response,e)
            finish_attempt('completed',response)
            response_finished=time.monotonic()
            settle_journal(e,True)
            record_shared_completion(self,system_store,e,response)
            record_foreground_metrics(e,response,started,b.arguments.get('system_prompt',''))
            if e:
                record_diagnostic(lease,{'kind':'provider_handoff','phase':'foreground' if foreground else 'inner_execution',
                    'workId':getattr(e.get_extra('_hosted_pipeline'),'event_id',None),
                    'durationMs':round((time.monotonic()-response_finished)*1000)})
                e.set_extra('_hosted_provider_return_at',time.monotonic())
            return response

    async def text_stream(self,*args,**kwargs):
        from model_cache import finish_attempt,first_response,observe_stream_chunk
        last_response=None;completion_done=False
        async with provider_attempt(self) as (system_store,foreground,_,release_writer):
            b=inject(stream,self,args,kwargs)
            async with aclosing(stream(*b.args,**b.kwargs)) as responses:
                async for response in responses:
                    first_response()
                    if getattr(response,'is_chunk',False):
                        observe_stream_chunk(response)
                        continue
                    last_response=response
                    event=current_message_event.get()
                    if foreground:suppress_separate_reasoning(response,event)
                    sanitize_new_response(response,event)
                    if event and event.get_extra('_hosted_lease') is not None and not delivery_current(event):
                        finish_attempt('canceled',reason='stream_not_exhausted')
                        return
                    if system_store and system_store.shared_context and foreground and not completion_done:
                        finish_attempt('completed',response)
                        settle_journal(event,True)
                        record_shared_completion(self,system_store,event,response)
                        completion_done=True
                        release_writer()
                    yield response
            if last_response is None:
                from model_cache import stream_finish_reason,current_attempt_phase
                if stream_finish_reason() in ('length','max_tokens'):
                    if current_attempt_phase() in ('small_summary','big_merge'):
                        from summary_response import SummaryValidationError
                        raise SummaryValidationError('summary_output_truncated_material_retained','$.finish_reason','transport')
                    raise RuntimeError('output_length_truncated')
                raise RuntimeError('incomplete_model_stream')
            if not completion_done:
                finish_attempt('completed',last_response)
                settle_journal(current_message_event.get(),True)
                record_shared_completion(self,system_store,current_message_event.get(),last_response)

    async def no_retry(self,error,*args,**kwargs):raise error
    bind(ProviderOpenAIOfficial,'_handle_api_error',no_retry)
    from model_request_capture import bind_provider
    bind(ProviderOpenAIOfficial,'text_chat',bind_provider(text_chat,settings,provider_for))
    bind(ProviderOpenAIOfficial,'text_chat_stream',bind_provider(text_stream,settings,provider_for))
