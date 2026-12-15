"""Adapt deterministic complete responses to the pinned streaming contract."""
from types import SimpleNamespace

def commit_journal(store,scope,messages,state=None):
    """Persist the fixture's actual submitted message sequence, not memory rows."""
    import copy,time
    from readonly_journal import ReadonlyJournal,Prepared
    journal=store.model_journals.get(scope) or ReadonlyJournal(store.db,scope)
    journal.serial+=1
    prepared=Prepared(journal.serial,None,copy.deepcopy(messages),copy.deepcopy(messages),
                      copy.deepcopy(state or {}),1,time.time(),'fixture_submission')
    if not journal.commit(prepared):raise AssertionError('Fixture Journal did not commit')
    store.model_journals[scope]=journal
    return journal

def summary_provider(chat):
    async def stream(**kwargs):
        response=await chat(**kwargs)
        if getattr(response,'raw_completion',None) is None:
            response.raw_completion={'choices':[{'finish_reason':'stop'}]}
        yield response
    return SimpleNamespace(text_chat=chat,text_chat_stream=stream)

def record_checkpoint(store,scope,subject,rounds,*,sender_name=None,extra=()):
    """Commit the same attributed pairs to the test ledger and submitted Journal."""
    from context_protocol import SOURCE,model_json
    from summary_material import snapshots
    from semantic_runtime import finish_semantic_batches
    history=[{'role':'system','content':'fixture policy'}]
    for event,question,answer,at in rounds:
        source={'scope':scope,'sender_id':subject,'event_id':event}
        if sender_name:source['sender_name']=sender_name
        pair=[{'role':'user','content':SOURCE+model_json(source)+'\n'+question},{'role':'assistant','content':answer}]
        store.reflection.record(scope,subject,event,question,answer,at,materials=snapshots(pair,scope))
        history.extend(pair)
    commit_journal(store,scope,history+list(extra))
    store.reflection.checkpoint_callback=lambda scope:finish_semantic_batches(store,{'memorySummary':True},scope)
