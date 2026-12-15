"""JSON-line transport over the real original SQLite Pipeline, test only."""
import json,sqlite3,sys,time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'adapters/astrbot'))
from bot_pipeline import BotPipeline
import pipeline_tools
sys.stdout.reconfigure(encoding='utf-8');sys.stdin.reconfigure(encoding='utf-8')
db=sqlite3.connect(sys.argv[1]);pipeline=BotPipeline(db);settings=None
for line in sys.stdin:
    request=json.loads(line)
    try:
        if request['operation']=='initialize':
            settings=request['settings'];identity={**settings,'id':request['workId'],'cycleId':request['workId'],'epoch':request['epoch'],'kind':'research','expiresAt':(time.time()+300)*1000}
            pipeline.bind_internal(SimpleNamespace(get_self_id=lambda:'12345',set_extra=lambda *args:None),settings,identity,'self','自由选择')
            result=True
        elif request['operation']=='fixture_receive':
            from context_protocol import SOURCE,model_json
            from summary_stream_fixture import commit_journal
            job=pipeline_tools.row(db,request['data']['id'])
            scope=job['scope']
            origin={'scope':scope,'sender_id':job['subject'],'event_id':pipeline_tools.completion_event(job)}
            commit_journal(SimpleNamespace(db=db,model_journals={}),scope,[
                {'role':'system','content':'test'},
                {'role':'user','content':SOURCE+model_json(origin)+'\n'+model_json(job['result'])}])
            result=True
        elif request['operation']=='fixture_sql':
            with db:
                cursor=db.execute(request['data']['sql'],request['data'].get('params',[]))
                result=[dict(zip([c[0] for c in cursor.description],row)) for row in cursor.fetchall()] if cursor.description else []
        else:result=pipeline_tools.handle(pipeline,settings,request['operation'],request.get('data',{}))
        print(json.dumps({'id':request['id'],'result':result},ensure_ascii=False),flush=True)
    except Exception as error:print(json.dumps({'id':request['id'],'error':type(error).__name__+':'+str(error)}),flush=True)
db.close()
