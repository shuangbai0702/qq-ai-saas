"""Bind native SDK tool admission, output channels and delivered history."""
import copy,inspect,time,autonomy
import bot_pipeline,initiative,group_freshness,message_provenance,reply_voice
from output_sanitize import sanitize_new_response


def install_runner_hooks(bind,current_message_event,*,current,delivery_current,setting,store,stores,metrics,brain,review_group):
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
    reset_original=ToolLoopAgentRunner.reset
    async def reset_runner(self,*args,**kwargs):
        bound=inspect.signature(reset_original).bind_partial(self,*args,**kwargs)
        context=bound.arguments.get('run_context');event=getattr(getattr(context,'context',None),'event',None)
        if event and current(event):
            s=setting(event);request=bound.arguments['request']
            if event.get_extra('_hosted_group_round_history'):
                request.contexts=[] # Shared attributed round history replaces duplicate native past turns.
            bot_pipeline.annotate_speaker(request,event.get_extra('_hosted_pipeline'),(s['config'].get('behavior') or {}).get('ownerUin') or '',message_provenance.capture(event))
            st=store(event.get_platform_id(),s)
            def group_sent(scope,text,subject):
                if not current(event) or stores.get(event.get_platform_id()) is not st:return
                now=time.time()
                event_id='tool:'+str(event.message_obj.message_id)
                remember=(s['config'].get('behavior') or {}).get('memory',True) and st.reflection.epoch()==memory_epoch
                result=next((r for r in reversed(event.get_extra('_hosted_tool_results') or []) if r.get('tool')=='hosted_qq_group_send' and r.get('scope')==scope),{})
                receipt=result.get('receipt')
                if remember and receipt:
                    st.participation.confirmed(scope,text,now,subject,event_id,{'sender_id':str(event.get_self_id()),'message_ids':result.get('receipts') or [str(receipt)],'receipt':'confirmed','complete':result.get('complete',True),'mentions':[subject] if subject else []})
                st.participation.outgoing(scope,text,subject=subject,event=event_id,persist=remember)
                autonomy.note_interaction(st.db,s['config'],scope,'',now)
                autonomy.note_reply(st.db,scope,subject,now)
                initiative.outgoing(st.db,scope,text,now,event=event_id)
                m=metrics.setdefault(event.get_platform_id(),{});m['ownerRequestedGroupSent']=m.get('ownerRequestedGroupSent',0)+1
            foreground=not event.get_extra('_hosted_internal_work')
            memory_scope=bot_pipeline.delivery_scope(event)
            memory_epoch=st.reflection.epoch()
            import inner_tools
            evidence=event.get_extra('_hosted_research_evidence')
            if evidence is None:
                evidence=[];event.set_extra('_hosted_research_evidence',evidence)
            if foreground:
                extra_tools=inner_tools.features(s,event,st.db,memory_scope,lambda:delivery_current(event),evidence=evidence,memory_current=lambda:delivery_current(event) and st.reflection.epoch()==memory_epoch,on_sent=group_sent,social=st.social,review=lambda scope,text,confirmed='':review_group(event,scope,text,confirmed))
                extra_tools+=brain.foreground_tools(event.get_platform_id(),event,lambda:delivery_current(event))
            else:
                # Internal requests already received task_tools from this same
                # registry; reset must not add a second, wider set of handles.
                extra_tools=[]
            if extra_tools:
                from astrbot.core.agent.tool import ToolSet
                previous=request.func_tool
                request.func_tool=ToolSet(tools=list(previous.tools) if previous else [])
                from tool_outcome import structured
                for tool in extra_tools:request.func_tool.add_tool(structured(tool))
            if foreground and reply_voice.load(s) and request.func_tool:
                # Voice replies use the same output plan as chat, not one model
                # tool step per bubble. Other bots retain the native send tool.
                from astrbot.core.agent.tool import ToolSet
                request.func_tool=ToolSet(tools=[tool for tool in request.func_tool.tools if tool.name!='send_message_to_user'])
            if request.func_tool:
                request.func_tool.tools=[inner_tools.completion_guard(tool,event) for tool in request.func_tool.tools]
                request.func_tool.tools.sort(key=lambda tool:tool.name)
        result=await reset_original(*bound.args,**bound.kwargs)
        if event and current(event):
            from native_history import bind_history_rounds
            bind_history_rounds(self)
        return result
    # Register on the Agent request before it builds the execution tool table;
    # provider-only injection advertises tools the Agent cannot execute.
    bind(ToolLoopAgentRunner,'reset',reset_runner)
    if not getattr(ToolLoopAgentRunner._iter_llm_responses_with_fallback,'_fishbot_output_boundary',False):
        original_responses=ToolLoopAgentRunner._iter_llm_responses_with_fallback
        async def model_responses(self,*args,**kwargs):
            from contextlib import aclosing
            async with aclosing(original_responses(self,*args,**kwargs)) as responses:
                async for response in responses:
                    if getattr(response,'is_chunk',False):continue
                    sanitize_new_response(response,current_message_event.get())
                    yield response
        model_responses._fishbot_output_boundary=True
        bind(ToolLoopAgentRunner,'_iter_llm_responses_with_fallback',model_responses)
    if not getattr(ToolLoopAgentRunner.step,'_fishbot_public_channels',False):
        original_step=ToolLoopAgentRunner.step
        async def public_step(self,*args,**kwargs):
            from contextlib import aclosing
            async with aclosing(original_step(self,*args,**kwargs)) as responses:
                async for response in responses:
                    data=getattr(response,'data',None)
                    chain=data.get('chain') if isinstance(data,dict) else getattr(data,'chain',None)
                    if getattr(chain,'type',None)=='reasoning':continue
                    yield response
        public_step._fishbot_public_channels=True
        bind(ToolLoopAgentRunner,'step',public_step)
    # Native history is saved after response delivery on the pinned runtime.
    # A replaced/dropped draft must not become an autobiographical "sent" turn.
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import InternalAgentSubStage
    save_history_original=InternalAgentSubStage._save_to_history
    async def save_history(self,event,req,llm_response,all_messages,runner_stats,user_aborted=False):
        if event.get_extra('_hosted_lease') is not None:
            st=stores.get(event.get_platform_id());epoch=event.get_extra('_hosted_memory_epoch')
            if not current(event) or epoch is not None and (st is None or st.reflection.epoch()!=epoch):return
        # First-save interception, never a rewrite of committed turns: a
        # platform failure notice is status, not a persona turn, and a
        # proactive anchor is an internal platform event, never the
        # recipient's own words. Neither becomes model conversation history.
        # Only messages after the final user turn of this request qualify, so
        # an already committed turn can never be dropped from the save.
        if isinstance(all_messages,list) and all_messages:
            last_user=max((i for i,m in enumerate(all_messages) if getattr(m,'role',None)=='user'),default=-1)
            if event.get_extra('_hosted_platform_notice',False):
                for message in all_messages[last_user+1:]:
                    if getattr(message,'role',None)=='assistant':message._no_save=True
            elif event.get_extra('_hosted_initiative',False) and not event.get_extra('_hosted_model_error',False):
                for message in all_messages[last_user+1:]:
                    if getattr(message,'role',None)=='user' and isinstance(getattr(message,'content',None),str) and message.content.startswith(initiative.PROACTIVE_ANCHOR):message._no_save=True
        replacement=event.get_extra('_hosted_freshness_history')
        if replacement is not None:
            updated=group_freshness.history_override(all_messages,replacement,event.get_extra('_hosted_freshness_history_original'))
            if updated is not all_messages and llm_response is not None:
                llm_response=copy.copy(llm_response);llm_response.completion_text=replacement or '[NO_REPLY]'
            all_messages=updated
        return await save_history_original(self,event,req,llm_response,all_messages,runner_stats,user_aborted=user_aborted)
    bind(InternalAgentSubStage,'_save_to_history',save_history)
