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
