"""No-op material refreshes must preserve real provenance updates."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'references/astrbot'),str(ROOT/'adapters/astrbot')]
from behavior import BehaviorStore
from context_protocol import event_message
import summary_material as material
from message_provenance import settle_model_output


class MaterialRefresh(unittest.TestCase):
    def test_identical_refresh_does_not_write_but_real_settlement_does(self):
        with tempfile.TemporaryDirectory() as root:
            store=BehaviorStore(Path(root)/'behavior.sqlite')
            try:
                db=store.db;scope='bot_shared';source_scope='group:22222'
                message=event_message({'scope':source_scope,'sender_id':'12345','event_id':'1'},'hello')
                item=material.snapshots([message],scope,db=db)[0]
                db.execute('INSERT INTO memory_pending(scope,subject,event,question,answer,at) VALUES(?,?,?,?,?,?)',(scope,'12345',item['event'],'hello','',time.time()))
                material.remember(db,scope,[item]);db.commit()
                before=db.total_changes
                material.remember(db,scope,[item]);db.commit()
                self.assertEqual(db.total_changes,before)
                settle_model_output(db,NS(scope=source_scope,event_id='1',subject='12345',status='sent',
                    attempted=1,confirmed=1,planned_messages=1,confirmed_messages=1));db.commit()
                changed=material.snapshots([message],scope,db=db)[0]
                self.assertEqual(changed['input_settlement'],{'status':'sent','attempted':1,'confirmed':1,'planned':1,'confirmed_messages':1})
                before=db.total_changes
                material.remember(db,scope,[changed]);db.commit()
                saved=json.loads(db.execute('SELECT material FROM memory_round_material WHERE scope=? AND event=?',(scope,item['event'])).fetchone()[0])
                self.assertEqual(saved['input_settlement'],changed['input_settlement'])
                self.assertEqual(saved['digest'],item['digest']);self.assertEqual(saved['text'],item['text'])
                self.assertEqual(db.total_changes,before+1)
            finally:store.close()


if __name__=='__main__':unittest.main()
