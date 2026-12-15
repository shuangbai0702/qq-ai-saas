"""Bounded internal work on the pinned native AstrBot tool-loop runner.

No chat sender, database connection, timer or per-bot resident Agent lives here.
The caller supplies a current service identity, existing tools and effect fences.
"""
import asyncio,json,time,hashlib,uuid
import jsonschema
from dataclasses import dataclass,field
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolSet
from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.provider.entities import ProviderRequest
from mcp.types import CallToolResult,TextContent
from tool_outcome import WorkStopped,WorkBudgetExceeded


@dataclass
class RunControl:
    model_calls:int
    tool_calls:int
    tokens:int
    seconds:float
    current:object
    cancel:asyncio.Event=field(default_factory=asyncio.Event)
    used_models:int=0
    used_tools:int=0
    used_tokens:int=0
    estimated_usage:bool=False
    output_tokens:int=1536
    output_caps:list=field(default_factory=list)
    evidence:list=field(default_factory=list)
    tool_results:list=field(default_factory=list)
    checkpoints:list=field(default_factory=list)
    failure:str=''
    last_progress:float=field(default_factory=time.monotonic)
    main_read:asyncio.Timeout|None=field(default=None,init=False,repr=False)
    trace:dict=field(default_factory=dict)
    diagnostic_lease:dict=field(default_factory=dict,repr=False)
    model_budget:object=field(default=None,repr=False)
    tool_budget:object=field(default=None,repr=False)

    def progress(self):self.last_progress=time.monotonic()

    def check(self):
        if self.cancel.is_set() or not self.current():raise WorkStopped('internal_work_stale')
        if self.failure:
            if self.failure.endswith('_budget'):raise WorkBudgetExceeded(self.failure)
            raise WorkStopped(self.failure)
        if self.used_tokens>=self.tokens:raise WorkBudgetExceeded('token_budget')


class BoundedProvider:
    def __init__(self,provider,control):self.provider=provider;self.control=control
    def __getattr__(self,key):return getattr(self.provider,key)
    async def text_chat(self,*args,**kwargs):
        c=self.control;c.check()
        if c.used_models>=c.model_calls:c.failure='model_call_budget';raise WorkBudgetExceeded(c.failure)
        # Conservative preflight limits prompt growth without installing a
        # resident tokenizer. Provider-reported usage remains authoritative.
        input_estimate=(len(json.dumps(kwargs,ensure_ascii=False,default=str).encode())+1)//2
        output_cap=min(c.output_tokens,c.tokens-c.used_tokens-input_estimate)
        if output_cap<min(512,c.output_tokens):c.failure='request_token_budget';raise WorkBudgetExceeded(c.failure)
        estimated=input_estimate+output_cap
        request_id='main:'+str(uuid.uuid4())
        if c.model_budget:
            await c.model_budget(request_id,'reserve',estimated)
            try:c.check()
            except BaseException:
                await c.model_budget(request_id,'released',0)
                raise
        c.used_models+=1
        c.output_caps.append(output_cap)
        # The hosted pinned provider reads this context-local limit when it
        # builds the actual payload. A smaller remaining budget may still fit
        # a bounded reassessment; never increase the cycle's budget or lower
        # the conservative input estimate to make a request pass.
        from autonomy import decision_token_limit
        limit_token=decision_token_limit.set(output_cap)
        try:response=await self.provider.text_chat(*args,**kwargs)
        except BaseException as error:
            stage=getattr(error,'_fishbot_submission_stage',None)
            if stage=='request_not_sent':
                c.used_models-=1;c.output_caps.pop()
                c.failure='model_request_not_sent:'+type(error).__name__
            else:
                c.used_tokens+=estimated;c.estimated_usage=True
                c.failure=('model_request_failed:'+type(error).__name__ if stage in ('provider_response_received','provider_stream_started') else 'model_request_unconfirmed')
            if c.model_budget:
                try:await asyncio.shield(c.model_budget(request_id,'released' if stage=='request_not_sent' else 'unknown',0 if stage=='request_not_sent' else estimated))
                except Exception:c.failure='model_budget_settlement_unknown'
            if c.trace:
                from model_cache import record_diagnostic
                record_diagnostic(c.diagnostic_lease,{'kind':'request_disposition',**c.trace,'status':'failed',
                    'reason':c.failure,'diagnosticDetail':stage or 'submission_evidence_unavailable'})
            raise
        finally:decision_token_limit.reset(limit_token)
        usage=getattr(response,'usage',None)
        total=getattr(usage,'total',None)
        if c.trace:
            from astrbot.core import logger
            from model_cache import usage_evidence,record_diagnostic
            diagnostic={'systemSha':hashlib.sha256(str(kwargs['system_prompt']).encode()).hexdigest()[:16] if 'system_prompt' in kwargs else None,**c.trace,'requestIndex':c.used_models,
                        **usage_evidence(response)}
            record_diagnostic(c.diagnostic_lease,{'kind':'usage',**diagnostic})
            logger.info('FISHBOT_MODEL_USAGE '+json.dumps(diagnostic,ensure_ascii=False,separators=(',',':')))
        if type(total) is int and total>0:c.used_tokens+=total
        else:
            # Missing billing data cannot refund an unobserved model request.
            c.used_tokens+=estimated;c.estimated_usage=True
        if c.model_budget:
            await c.model_budget(request_id,'settled',total if type(total) is int and total>0 else estimated)
        c.progress();c.check();return response


async def run(provider,control,prompt,system,tools=(),handlers=None,context=None,contexts=None):
    """Return actual native feedback; cancellation settles the owned computation."""
    # Borrow the current budget owner for trusted nested model requests.
    if context is not None:context.hosted_run_control=control
    from tool_outcome import RECEIPT_GUIDANCE
    event=getattr(context,'event',None) if context is not None else None
    if event is not None and event.get_extra('_hosted_main_activation'):
        # Keep main_activation System head identical to foreground turns; deliver
        # receipt guidance in per-turn currentGuidance instead of system_prompt.
        event.set_extra('_hosted_receipt_guidance',RECEIPT_GUIDANCE)
    else:
        system=(system+'\n'+RECEIPT_GUIDANCE) if system else RECEIPT_GUIDANCE
    handlers=handlers or {};allowed={tool.name:tool for tool in tools}
    tool_set=ToolSet(tools=list(tools)) if tools else None
    cooling={}
    class Executor(BaseFunctionToolExecutor):
        @classmethod
        async def execute(cls,tool,run_context,**arguments):
            control.check()
            if tool.name not in allowed:raise WorkStopped('unavailable_tool')
            if control.used_tools>=control.tool_calls:control.failure='tool_call_budget';raise WorkBudgetExceeded(control.failure)
            if control.tool_budget:
                await control.tool_budget('main-tool:'+str(uuid.uuid4()))
                control.check()
            control.used_tools+=1
            try:jsonschema.validate(arguments,tool.parameters)
            except jsonschema.ValidationError as error:
                yield CallToolResult(isError=True,content=[TextContent(type='text',text=json.dumps({'status':'rejected','reason':'invalid_tool_arguments','tool':tool.name,'path':list(error.absolute_path),'detail':error.message,'parameters':tool.parameters},ensure_ascii=False))])
                control.progress()
                return
            handler=handlers.get(tool.name)
            try:
                if tool.name in cooling:value=cooling[tool.name]
                elif handler is not None:value=await handler(arguments,run_context)
                else:value=await tool.call(run_context,**arguments)
            except BaseException:
                control.tool_results.append({'tool':tool.name,'status':'failed'});control.progress();raise
            parsed=None
            try:parsed=json.loads(value) if isinstance(value,str) else value
            except (TypeError,ValueError):pass
            unavailable=isinstance(parsed,dict) and parsed.get('available') is False
            item={'tool':tool.name,'status':'unavailable' if unavailable else 'failed' if isinstance(value,CallToolResult) and value.isError else 'returned'}
            from tool_outcome import project,writes
            outcome=project(parsed if isinstance(parsed,dict) else value,write=writes(tool,arguments))
            item['receipt']=outcome['receipt']
            item['execution']=outcome['execution']
            if outcome['execution'] in ('failed','canceled'):item['status']='unavailable' if unavailable else 'failed'
            if outcome.get('code'):item['code']=str(outcome['code'])[:80]
            if isinstance(outcome.get('actionId'),str):item['actionId']=outcome['actionId'][:128]
            if control.trace.get('workId'):item['workId']=control.trace['workId']
            item['evidence']=outcome.get('evidence',[])
            if unavailable:
                item.update(code=str(parsed.get('code') or 'unavailable')[:80],scope=str(parsed.get('scope') or 'tool')[:40])
            # Producers explicitly declare bounded status details. Arbitrary
            # read bodies (notably group chat) are not diagnostic summaries.
            if getattr(tool,'hosted_result_detail',False) and isinstance(value,str):
                detail=parsed.get('data',{}).get('message') if isinstance(parsed,dict) and isinstance(parsed.get('data'),dict) else None
                item['detail']=(detail if isinstance(detail,str) else value)[:400]
            if unavailable and parsed.get('scope')=='service' and type(parsed.get('retryAfterSeconds')) in (int,float) and parsed['retryAfterSeconds']>0:
                # The service rejected all queries for this period. Withdraw
                # only this tool from this work; other useful tools still run.
                # Repeated calls already queued by the same model response
                # receive the real failure, without repeating network work.
                cooling[tool.name]=parsed
                if tool_set:tool_set.remove_tool(tool.name)
                item['retryAfterSeconds']=parsed['retryAfterSeconds']
            control.tool_results.append(item)
            control.progress()
            control.check()
            if isinstance(value,CallToolResult):yield value
            else:yield CallToolResult(content=[TextContent(type='text',text=value if isinstance(value,str) else json.dumps(value,ensure_ascii=False))])
    runner=ToolLoopAgentRunner();started=time.monotonic()
    await runner.reset(provider=BoundedProvider(provider,control),request=ProviderRequest(prompt=prompt,system_prompt=system,contexts=contexts or [],func_tool=tool_set),run_context=ContextWrapper(context=context,tool_call_timeout=min(30,max(1,int(control.seconds)))),tool_executor=Executor(),agent_hooks=BaseAgentRunHooks(),request_max_retries=1)
    async def drive():
        # step_until_done() adds an extra forced-final request. Count our own
        # steps so its courtesy final response cannot exceed the caller budget.
        try:
            while not runner.done():
                control.check()
                if control.used_models>=control.model_calls:raise WorkBudgetExceeded('model_call_budget')
                async for _ in runner.step():pass
                # Provider failures may be converted into a native response.
                control.check()
            return runner.get_final_llm_resp()
        finally:
            event=getattr(context,'event',None)
            if event and event.get_extra('_hosted_main_activation'):
                owner=event.get_extra('_hosted_model_writer')
                if owner:owner.model_writer.release()
    task=asyncio.create_task(drive());canceled=asyncio.create_task(control.cancel.wait())
    result=None;status='completed';reason=''
    try:
        control.progress()
        while True:
            # An active main read owns its first-output and idle timers. A
            # shorter generic watchdog must not turn a provider outage into
            # an unrelated work cancellation. Lease and stop still preempt.
            remaining=control.seconds if control.main_read else max(0,control.last_progress+control.seconds-time.monotonic())
            done,_=await asyncio.wait((task,canceled),timeout=remaining,return_when=asyncio.FIRST_COMPLETED)
            if done:break
            if control.main_read and not control.main_read.expired():continue
            if time.monotonic()-control.last_progress>=control.seconds:break
        if task not in done:
            status='canceled' if canceled in done else 'budget_exhausted';reason='interrupted' if canceled in done else 'idle_timeout'
            runner.request_stop();task.cancel()
        else:
            result=await task
            if runner.was_aborted():status='canceled';reason='native_runner_aborted'
            elif getattr(result,'role',None)=='err':status='blocked';reason='native_model_error'
    except WorkBudgetExceeded as error:status='budget_exhausted';reason=str(error)
    except (WorkStopped,asyncio.CancelledError) as error:status='blocked' if control.failure else 'canceled';reason=control.failure or str(error);runner.request_stop();task.cancel()
    except Exception as error:status='blocked';reason=control.failure or type(error).__name__
    finally:
        canceled.cancel()
        if not task.done():task.cancel()
        await asyncio.gather(task,canceled,return_exceptions=True)
    raw=getattr(result,'raw_completion',None);choices=getattr(raw,'choices',None) or []
    return {'status':status,'text':getattr(result,'completion_text','') if result else '',
            'modelFinishReason':getattr(choices[0],'finish_reason',None) if choices else None,
            'reason':reason,'usage':{'modelCalls':control.used_models,'toolCalls':control.used_tools,'tokens':control.used_tokens,'estimated':control.estimated_usage,'outputTokenCaps':control.output_caps},
            'seconds':round(time.monotonic()-started,3),'evidence':control.evidence,'toolResults':control.tool_results,'checkpoints':control.checkpoints[-4:]}
