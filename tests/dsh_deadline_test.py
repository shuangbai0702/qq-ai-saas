"""The real SDK executor borrows Work lifetime only for ordinary delegation."""
import asyncio,sys,unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
sys.path[:0]=[str(Path('adapters/astrbot').resolve()),str(Path('references/astrbot').resolve())]
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from tenant_tools import _install_tool_catalog

class Tests(unittest.IsolatedAsyncioTestCase):
 async def test_per_call_lifetime_preserves_other_deadlines_and_cancellation_cleanup(self):
  event=NS();context=ContextWrapper(context=NS(event=event));entered=asyncio.Event();released=[]
  class Delegate(FunctionTool):
   hosted_work_lifetime=True
   async def call(self,context,**arguments):
    if arguments.get('wait'):
     try:entered.set();await asyncio.Event().wait()
     finally:released.append(True)
    return 'real result'
  tool=Delegate(name='dsh_delegate',description='fixture',parameters={'type':'object','properties':{}})
  original_wait=asyncio.wait_for;deadlines=[]
  async def observe(awaitable,timeout):
   deadlines.append(timeout);return await original_wait(awaitable,timeout)
  with patch.object(ToolLoopAgentRunner,'reset',ToolLoopAgentRunner.reset),patch.object(ToolLoopAgentRunner,'_handle_function_tools',ToolLoopAgentRunner._handle_function_tools),patch.object(FunctionToolExecutor,'_execute_local',FunctionToolExecutor.__dict__['_execute_local']):
   _install_tool_catalog(lambda current:current is event)
   with patch('asyncio.wait_for',observe):
    for arguments,expected in [({},None),({'image':{}},120)]:
     deadlines.clear();result=[row async for row in FunctionToolExecutor._execute_local(tool,context,**arguments)]
     self.assertEqual(result[0].content[0].text,'real result');self.assertEqual(set(deadlines),{expected})
     self.assertEqual(context.tool_call_timeout,120)
    iterator=FunctionToolExecutor._execute_local(tool,context,wait=True)
    task=asyncio.create_task(anext(iterator));await entered.wait();task.cancel()
    with self.assertRaises(asyncio.CancelledError):await task
    await iterator.aclose();self.assertEqual(released,[True]);self.assertEqual(context.tool_call_timeout,120)

if __name__=='__main__':unittest.main()
