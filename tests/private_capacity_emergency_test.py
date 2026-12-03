"""Old local text/wire thresholds cannot reject or rewrite a valid Journal."""
import json,sqlite3,sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'adapters/astrbot'))
from context_protocol import READONLY_CURRENT,model_json
from decision_history import history_usage
from readonly_journal import ReadonlyJournal,ContextReconstructionDenied,capacity_evidence

class PrivateCapacityEmergencyTests(unittest.TestCase):
 def test_growth_past_old_limit_preserves_every_committed_boundary(self):
  journal=ReadonlyJournal();base=[{'role':'system','content':'stable identity'}]
  for number in range(34):
   base.append({'role':'user','content':'round '+str(number)+'x'*25000})
   candidate=journal.prepare(base+[{'role':'user','content':READONLY_CURRENT+'\n'+model_json({'state':{'round':number}})}],1,now=number+1)
   if journal.last:self.assertEqual(candidate.wire[:len(journal.last.wire)],journal.last.wire)
   self.assertIsNone(candidate.reconstruction_permit);self.assertTrue(journal.commit(candidate))
   base.append({'role':'assistant','content':'real response'})
  before=model_json(journal.last.wire)
  usage=capacity_evidence(history_usage(journal.last.wire))
  self.assertEqual(usage['state'],'unknown');self.assertEqual(usage['limitSource'],'provider')
  self.assertNotIn('textLimit',usage);self.assertFalse(usage['historyRewriteAllowed'])
  candidate=journal.prepare(base+[{'role':'user','content':'y'*600000},{'role':'user','content':READONLY_CURRENT+'\n'+model_json({'state':{}})}],1,now=35)
  self.assertEqual(model_json(journal.last.wire),before)
  self.assertEqual(candidate.wire[:len(journal.last.wire)],journal.last.wire)
  self.assertIsNone(candidate.reconstruction_permit);self.assertTrue(journal.commit(candidate))
  self.assertEqual(journal.last.turns,35)

 def test_large_history_appends_and_recovers_without_a_reconstruction_permit(self):
  with sqlite3.connect(':memory:') as db:
   journal=ReadonlyJournal(db,'private:12345678');base=[{'role':'system','content':'trusted system'},{'role':'user','content':'x'*1100000}]
   packet={'role':'user','content':READONLY_CURRENT+'\n'+model_json({'state':{}})}
   first=journal.prepare(base+[packet],1,now=1);self.assertTrue(journal.commit(first))
   incoming=base+[{'role':'assistant','content':'reply'},{'role':'user','content':'new user '+'y'*140000},packet]
   second=journal.prepare(incoming,1,now=2)
   self.assertGreater(history_usage(second.wire)['textChars'],1024000)
   self.assertEqual(second.wire[:len(first.wire)],first.wire);self.assertIsNone(second.reconstruction_permit)
   self.assertTrue(journal.commit(second));restored=ReadonlyJournal(db,'private:12345678')
   self.assertEqual(restored.last.wire,second.wire);self.assertEqual(restored.last.turns,2)
   self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_reconstruction_checkpoints'").fetchone())
   changed=[dict(m) for m in incoming];changed[1]={'role':'user','content':'rewritten old history'}
   with self.assertRaises(ContextReconstructionDenied):restored.prepare(changed,1,now=3)

 def test_new_text_and_media_are_preserved_beyond_old_local_limits(self):
  for message in ({'role':'user','content':'x'*1100000},{'role':'user','content':[{'type':'image_url','image_url':{'url':'data:image/png;base64,'+'A'*(4*1024*1024)}}]}):
   with self.subTest(kind='text' if isinstance(message['content'],str) else 'wire'):
    packet={'role':'user','content':READONLY_CURRENT+'\n'+model_json({'state':{}})}
    candidate=ReadonlyJournal().prepare([message,packet],1)
    self.assertIn(message,candidate.wire)

if __name__=='__main__':unittest.main()
