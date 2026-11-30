"""Real SQLite custody/settlement under a large deferred Scope backlog."""
import json
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'references/astrbot'),str(ROOT/'adapters/astrbot')]
from bot_pipeline import BotPipeline
from context_protocol import event_message,model_json
import shared_context
from relationships import SCHEMA,migrate

SCOPE='group:22222'
LEASE={'tenantId':'tenant','botId':'bot','generation':1,'revision':1}


def event(identifier,scope=SCOPE):
    extra={};group=scope.removeprefix('group:');at=time.time()
    raw={'message_id':identifier,'user_id':'12345','message_type':'group','group_id':group,'message':'hello','time':at}
    return NS(get_group_id=lambda:group,get_sender_id=lambda:'12345',get_self_id=lambda:'99999',get_platform_id=lambda:'qq',
        get_extra=lambda k,d=None:extra.get(k,d),set_extra=lambda k,v:extra.update({k:v}),
        message_obj=NS(message_id=identifier,timestamp=at,raw_message=raw))


class Custody(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        shared_context.activate_empty(self.db,{})
        self.p=BotPipeline(self.db)
        self.db.execute('CREATE TABLE '+SCHEMA);migrate(self.db)
        # The same provenance table owned by the BehaviorStore; release only
        # updates an existing model proof, never invents one for an input.
        self.db.execute('CREATE TABLE memory_message_sources(scope TEXT,event TEXT,direction TEXT,data TEXT,PRIMARY KEY(scope,event,direction))')
        self.db.commit()

    def tearDown(self):self.db.close()

    def backlog(self,count=4):
        rows=[]
        for n in range(count):
            e=event('old-'+str(n));payload=json.dumps(e.message_obj.raw_message,ensure_ascii=False)
            rows.append((SCOPE,e.message_obj.message_id,'12345','previous-work',payload,2,'deferred',time.time(),model_json(LEASE),0))
        self.db.executemany('INSERT INTO pipeline_work_inputs(scope,event,subject,owner,payload,seen,status,created,identity,addressed_self) VALUES(?,?,?,?,?,?,?,?,?,?)',rows)
        self.db.commit()

    def row(self,identifier,scope=SCOPE):
        return self.db.execute('SELECT status,owner,seen,payload FROM pipeline_work_inputs WHERE scope=? AND event=?',(scope,identifier)).fetchone()

    def message(self,identifier,scope=SCOPE):
        return event_message({'scope':scope,'event_id':identifier,'sender_id':'12345'},'hello')

    def finish(self,work,reason='group_waiting'):
        work.stage('admission');work.stop(reason,'waiting')
        self.p.finish(work,{});self.p.release_work(work)

    def test_ambient_work_does_not_rewrite_backlog_as_it_grows(self):
        changes=[]
        for count in (0,5000):
            if count:self.backlog(count)
            before=list(self.db.execute("SELECT * FROM pipeline_work_inputs WHERE event LIKE 'old-%' ORDER BY event"))
            watermark=self.db.total_changes
            work=self.p.bind(event('current-'+str(count)),LEASE)
            self.assertTrue(work.scope_owner)
            self.finish(work)
            changes.append(self.db.total_changes-watermark)
            self.assertEqual(list(self.db.execute("SELECT * FROM pipeline_work_inputs WHERE event LIKE 'old-%' ORDER BY event")),before)
            self.assertEqual(self.row(work.event_id)[:3],('deferred',None,0))
        self.assertEqual(changes[0],changes[1],'ambient write count must not scale with the unrelated backlog')

    def test_only_submitted_old_inputs_are_adopted_and_completed(self):
        self.backlog();untouched=self.row('old-3')
        work=self.p.bind(event('current'),LEASE)
        messages=[self.message('old-0'),self.message('old-1'),self.message('current')]
        physical=model_json(messages)
        self.p.request_inputs(work,messages)
        self.assertEqual(self.row('old-0')[:3],('owned','current',0))
        self.assertEqual(self.row('old-3'),untouched)
        self.p.seen_inputs(work,messages)
        self.p.sending(work);self.p.confirmed(work)
        work.planned_messages=work.confirmed_messages=1
        self.p.finish(work,{});self.p.release_work(work)
        for identifier in ('old-0','old-1'):
            self.assertEqual(self.row(identifier),('settled','current',1,None))
        self.assertEqual(self.row('old-3'),untouched)
        self.assertEqual(model_json(messages),physical,'custody must not mutate physical model messages')

    def test_explicit_coverage_requires_full_delivery_but_silence_does_not(self):
        self.backlog();work=self.p.bind(event('current'),LEASE)
        self.p.covered_inputs(work,['old-0']);self.p.ignored_inputs(work,['old-1'])
        self.p.sending(work);self.p.confirmed(work)
        work.planned_messages=2;work.confirmed_messages=1;work.status='sent'
        self.p.release_work(work)
        self.assertEqual(self.row('old-0')[:3],('pending','current',2))
        self.assertEqual(self.row('old-1')[:3],('settled','current',3))
        self.assertEqual(self.row('old-2')[0],'deferred')
        next_work=self.p.bind(event('next'),LEASE)
        self.p.covered_inputs(next_work,['old-0'])
        next_work.attempted=next_work.confirmed=1
        next_work.planned_messages=next_work.confirmed_messages=1;next_work.status='sent'
        self.p.release_work(next_work)
        self.assertEqual(self.row('old-0')[:3],('settled','next',2))

    def test_arrivals_during_request_still_join_and_require_continuation(self):
        self.backlog();work=self.p.bind(event('current'),LEASE)
        self.p.request_inputs(work,[self.message('current')])
        late=event('late');self.p.persist_input(late,LEASE)
        self.assertTrue(self.p.join_active(late))
        self.assertEqual(self.row('late')[:3],('owned','current',0))
        self.assertEqual(self.p.input_continuation(work),'continue_inputs')
        self.p.request_inputs(work,[self.message('current'),self.message('late')])
        self.p.seen_inputs(work,[self.message('current'),self.message('late')])
        self.assertEqual(self.p.input_continuation(work),'inputs_decided')
        self.assertEqual(self.row('old-0')[0],'deferred')

    def test_stale_runtime_cross_scope_and_settled_inputs_are_not_reclaimed(self):
        self.backlog();work=self.p.bind(event('current'),LEASE)
        other=event('other','group:33333');self.p.persist_input(other,LEASE)
        self.db.execute("UPDATE pipeline_work_inputs SET status='blocked_unknown' WHERE event='old-1'")
        self.db.execute("UPDATE pipeline_work_inputs SET status='settled' WHERE event='old-2'");self.db.commit()
        before=[self.row('old-1'),self.row('old-2'),self.row('other','group:33333')]
        self.p.request_inputs(work,[self.message('other','group:33333'),self.message('old-1'),self.message('old-2')])
        self.assertEqual([self.row('old-1'),self.row('old-2'),self.row('other','group:33333')],before)
        previous=self.row('old-0')
        self.db.execute("UPDATE pipeline_scope_work SET runtime='replacement'");self.db.commit()
        self.p.ignored_inputs(work,['old-0']);self.p.seen_inputs(work,[self.message('old-0')])
        self.assertEqual(self.row('old-0'),previous)

    def test_competing_work_cannot_take_custody_without_scope_lease(self):
        owner=self.p.bind(event('current'),LEASE)
        competitor=self.p.bind(event('competitor'),LEASE)
        self.assertTrue(owner.scope_owner);self.assertFalse(competitor.scope_owner)
        self.assertEqual(competitor.reason,'scope_work_owned_elsewhere')
        self.assertEqual(self.row('competitor')[:3],('pending',None,0))

    def test_selection_failure_rolls_back_all_transfers(self):
        self.backlog();work=self.p.bind(event('current'),LEASE)
        before=[self.row('old-0'),self.row('old-1')]
        self.db.execute("CREATE TRIGGER fail_selection BEFORE UPDATE ON pipeline_work_inputs WHEN NEW.event='old-1' BEGIN SELECT RAISE(ABORT,'storage_failure'); END")
        self.db.commit()
        with self.assertRaisesRegex(sqlite3.IntegrityError,'storage_failure'):
            self.p.ignored_inputs(work,['old-0','old-1'])
        self.assertEqual([self.row('old-0'),self.row('old-1')],before)
        self.assertEqual(self.db.execute('SELECT event,runtime FROM pipeline_scope_work').fetchone(),('current',self.p.runtime))


if __name__=='__main__':unittest.main()
