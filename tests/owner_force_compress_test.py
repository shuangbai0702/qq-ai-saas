import asyncio
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'adapters/astrbot'))

import compression_admin
import memory_reflection
import model_cache
import qq_diagnostics
import summary_context
import summary_fallback
from context_protocol import SOURCE, model_json
from readonly_journal import ReadonlyJournal


class _FakeBadRequestError(Exception):
    def __init__(self, status_code=400, body=None):
        super().__init__('bad request')
        self.status_code = status_code
        self.body = body


class BadRequestError(_FakeBadRequestError):
    pass


class OwnerForceCompressTests(unittest.IsolatedAsyncioTestCase):
    def test_error_metadata_and_context_rejection_classification(self):
        sn_err = BadRequestError(
            400,
            {'error': {'message': 'Inappropriate input/output rejected for security reasons', 'type': 'invalid_request_error', 'code': '18'}},
        )
        meta = model_cache.error_site_metadata(sn_err)
        self.assertEqual(meta.get('httpStatus'), 400)
        self.assertEqual(meta.get('code'), '18')
        self.assertEqual(meta.get('type'), 'invalid_request_error')
        self.assertIn('content_filter', meta.get('categories', []))
        self.assertEqual(model_cache.context_rejection_category(sn_err), 'content_filter')

        cap_err = BadRequestError(
            400,
            {'error': {'message': 'This model maximum context length is 128000 tokens', 'type': 'invalid_request_error'}},
        )
        self.assertEqual(model_cache.context_rejection_category(cap_err), 'context_capacity')

        generic_400 = BadRequestError(400, {'error': {'message': 'malformed payload', 'type': 'invalid_request_error'}})
        self.assertEqual(model_cache.context_rejection_category(generic_400), 'bad_request')

        other_err = RuntimeError('network glitch')
        self.assertIsNone(model_cache.context_rejection_category(other_err))

    def test_failure_notice_offers_force_compress_only_when_authorized(self):
        owner_msg = qq_diagnostics.failure_notice(
            'BadRequestError',
            failure_category='content_filter',
            offer_force_compress=True,
            reference='secret-event-1',
        )
        self.assertIn('内容安全审核', owner_msg)
        self.assertIn('请帮我强制压缩', owner_msg)
        self.assertIn('排查编号：', owner_msg)
        self.assertNotIn('secret-event-1', owner_msg)

        stranger_msg = qq_diagnostics.failure_notice(
            'BadRequestError',
            failure_category='content_filter',
            offer_force_compress=False,
            reference='secret-event-1',
        )
        self.assertIn('内容安全审核', stranger_msg)
        self.assertNotIn('请帮我强制压缩', stranger_msg)

    def test_force_compress_phrase_matching(self):
        for valid in ('请帮我强制压缩', ' 请帮我强制压缩 ', '「请帮我强制压缩」', '‘请帮我强制压缩’', '请帮我强制压缩。'):
            self.assertTrue(compression_admin.is_force_compress_command(valid), valid)
        for invalid in ('', '帮我压缩', '请帮我强制压缩一下', '不要请帮我强制压缩', None):
            self.assertFalse(compression_admin.is_force_compress_command(invalid), repr(invalid))

    def test_redact_unreplied_tail_preserves_completed_turns_and_redacts_reply_to(self):
        m_user_ok = {
            'role': 'user',
            'content': [{'type': 'text', 'text': SOURCE + model_json({'scope': 'group:100', 'sender_id': '1', 'event_id': 'e1'}) + '\n你好呀'}],
        }
        m_asst = {'role': 'assistant', 'content': '你好！'}
        m_bad_1 = {
            'role': 'user',
            'content': [{'type': 'text', 'text': SOURCE + model_json({'scope': 'group:100', 'sender_id': '1', 'event_id': 'e2'}) + '\n敏感词A'}],
        }
        m_bad_2 = {
            'role': 'user',
            'content': [
                {'type': 'text', 'text': SOURCE + model_json({'scope': 'group:100', 'sender_id': '2', 'event_id': 'e3', 'reply_to': {'sender_id': '1', 'event_id': 'e2', 'text': '敏感词A'}}) + '\n别说了'},
                {'type': 'image_ref', 'position': 1},
            ],
        }
        original = [m_user_ok, m_asst, m_bad_1, m_bad_2]
        redacted, imgs, changed = summary_context.redact_unreplied_tail(original, ['data:image/png;base64,AAA'])
        self.assertTrue(changed)
        self.assertEqual(imgs, [])
        self.assertIn('你好呀', redacted[0]['content'][0]['text'])
        self.assertEqual(redacted[1]['content'], '你好！')
        self.assertNotIn('敏感词A', json.dumps(redacted, ensure_ascii=False))
        # Original must remain untouched
        self.assertIn('敏感词A', m_bad_1['content'][0]['text'])
        self.assertIn('敏感词A', m_bad_2['content'][0]['text'])

    async def test_owner_force_compress_stage1_redacts_tail_and_commits_real_summary(self):
        import tempfile
        from behavior_store import BehaviorStore
        with tempfile.TemporaryDirectory() as tmp:
            store = BehaviorStore(str(Path(tmp) / 'behavior.sqlite'))
            try:
                db = store.db
                reflection = store.reflection
                reflection.shared_context = True
                store.shared_context = True
                journal = ReadonlyJournal(db, 'bot_shared')
                store.model_journals['bot_shared'] = journal

                # Seed a committed Journal with 1 completed round + 2 unreplied sensitive messages
                ev1 = json.dumps(['private:100001', 'ev1'], separators=(',', ':'))
                msg_sys = {'role': 'system', 'content': 'System'}
                msg_u1 = {'role': 'user', 'content': [{'type': 'text', 'text': SOURCE + model_json({'scope': 'private:100001', 'sender_id': '100001', 'event_id': 'ev1', 'at': 100.0}) + '\n今天去吃了拉面'}]}
                msg_a1 = {'role': 'assistant', 'content': '听起来很香呀'}
                msg_bad = {'role': 'user', 'content': [{'type': 'text', 'text': SOURCE + model_json({'scope': 'group:200002', 'sender_id': '100001', 'event_id': 'ev2', 'at': 101.0}) + '\n敏感毒丸内容'}]}
                msg_bad_reply = {'role': 'user', 'content': [{'type': 'text', 'text': SOURCE + model_json({'scope': 'group:200002', 'sender_id': '100002', 'event_id': 'ev3', 'reply_to': {'sender_id': '100001', 'event_id': 'ev2', 'text': '敏感毒丸内容'}, 'at': 102.0}) + '\n回复'}]}
                wire = [msg_sys, msg_u1, msg_a1, msg_bad, msg_bad_reply]
                import hashlib, journal_storage
                snap = {'scope': '"bot_shared"', 'base': wire, 'wire': wire, 'state': {}, 'turns': 3, 'at': 102.0, 'group_turn': None, 'base_chars': 100, 'detail': '', 'usage': {}, 'authority': None, 'retirement': '', 'main_conversation': True}
                payload, _ = journal_storage.encode(snap)
                sha = hashlib.sha256(payload.encode()).hexdigest()
                db.execute("INSERT INTO fishbot_readonly_journals(scope,version,state,payload,sha,updated) VALUES(?,?,?,?,?,?)", ('"bot_shared"', 2, 'ready', payload, sha, 102.0))
                db.execute("INSERT INTO memory_rounds(scope,subject,event,question,answer,at) VALUES(?,?,?,?,?,?)", ('bot_shared', '100001', ev1, '今天去吃了拉面', '听起来很香呀', 100.0))
                db.commit()

                self.assertTrue(compression_admin.record_force_compress_offer(store, 'bot_shared', 'content_filter', work_id='w1'))
                self.assertTrue(compression_admin.has_force_compress_offer(store, 'bot_shared'))

                seen_prompts = []

                class FakeProvider:
                    async def text_chat_stream(self, **kwargs):
                        prompt_text = kwargs.get('prompt', '')
                        seen_prompts.append(prompt_text)
                        if '敏感毒丸内容' in prompt_text:
                            raise BadRequestError(
                                400,
                                {'error': {'message': 'Inappropriate input/output rejected for security reasons', 'type': 'invalid_request_error', 'code': '18'}},
                            )
                        out = json.dumps({'summary': '主人分享了今天去吃拉面的日常。'}, ensure_ascii=False)
                        yield NS(is_chunk=False, completion_text=out, reasoning_content='', raw_completion=NS(model='fake', id='r1', choices=[NS(finish_reason='stop')], usage={'total_tokens': 100}))

                cfg = {'memorySummary': True, 'ownerUin': '1001', 'selfDevelopment': False, 'styleLearning': False, '_persona': 'test'}
                metrics = {}
                from contextvars import ContextVar
                event_var = ContextVar('ev', default=None)
                reflection.binding = (cfg, FakeProvider(), lambda: True, metrics, event_var)

                care = NS(track=lambda st, t: None)
                job, task = compression_admin.start_owner_force_compress(store, '1001', care)
                self.assertTrue(job['started'])
                self.assertIsNotNone(task)

                # Duplicate trigger while running must be rejected as already_running
                dup_job, dup_task = compression_admin.start_owner_force_compress(store, '1001', care)
                self.assertFalse(dup_job['started'])
                self.assertEqual(dup_job['reason'], 'already_running')
                self.assertIsNone(dup_task)

                res = await task
                self.assertTrue(res['ok'], res)
                self.assertEqual(res['reason'], 'summary_committed')
                self.assertTrue(res['contentFilterRedactedTail'])
                # First call hit 400 on full wire, second call succeeded with redacted tail + intact completed round
                self.assertEqual(len(seen_prompts), 2)
                self.assertIn('敏感毒丸内容', seen_prompts[0])
                self.assertNotIn('敏感毒丸内容', seen_prompts[1])
                self.assertIn('今天去吃了拉面', seen_prompts[1])
                # Offer resolved automatically on commit
                self.assertFalse(compression_admin.has_force_compress_offer(store, 'bot_shared'))
                # Batch members must cover ev1, ev2, AND ev3 so poisoned tail is retired too
                members_row = db.execute("SELECT members FROM memory_semantic_batches ORDER BY checkpoint_id DESC LIMIT 1").fetchone()
                self.assertIsNotNone(members_row)
                self.assertEqual(len(json.loads(members_row[0])), 3)
            finally:
                store.close()

    async def test_owner_force_compress_stage2_authorized_lossy_when_prefix_also_blocked(self):
        self.assertFalse(summary_fallback.LOSSY_FALLBACK_ENABLED)
        import tempfile
        from behavior_store import BehaviorStore
        with tempfile.TemporaryDirectory() as tmp:
            store = BehaviorStore(str(Path(tmp) / 'behavior.sqlite'))
            try:
                db = store.db
                reflection = store.reflection
                reflection.shared_context = True
                store.shared_context = True
                store.model_journals['bot_shared'] = ReadonlyJournal(db, 'bot_shared')

                ev1 = json.dumps(['private:100001', 'ev1'], separators=(',', ':'))
                msg_sys = {'role': 'system', 'content': 'System'}
                msg_u1 = {'role': 'user', 'content': [{'type': 'text', 'text': SOURCE + model_json({'scope': 'private:100001', 'sender_id': '100001', 'event_id': 'ev1', 'at': 100.0}) + '\n历史敏感内容'}]}
                msg_a1 = {'role': 'assistant', 'content': '旧模型以前回复过'}
                wire = [msg_sys, msg_u1, msg_a1]
                import hashlib, journal_storage
                snap = {'scope': '"bot_shared"', 'base': wire, 'wire': wire, 'state': {}, 'turns': 1, 'at': 100.0, 'group_turn': None, 'base_chars': 100, 'detail': '', 'usage': {}, 'authority': None, 'retirement': '', 'main_conversation': True}
                payload, _ = journal_storage.encode(snap)
                sha = hashlib.sha256(payload.encode()).hexdigest()
                db.execute("INSERT INTO fishbot_readonly_journals(scope,version,state,payload,sha,updated) VALUES(?,?,?,?,?,?)", ('"bot_shared"', 2, 'ready', payload, sha, 100.0))
                db.execute("INSERT INTO memory_rounds(scope,subject,event,question,answer,at) VALUES(?,?,?,?,?,?)", ('bot_shared', '100001', ev1, '历史敏感内容', '旧模型以前回复过', 100.0))
                db.commit()

                class AlwaysFilteredProvider:
                    async def text_chat_stream(self, **kwargs):
                        raise BadRequestError(
                            400,
                            {'error': {'message': 'Inappropriate input/output rejected for security reasons', 'type': 'invalid_request_error', 'code': '18'}},
                        )
                        yield  # pragma: no cover

                cfg = {'memorySummary': True, 'ownerUin': '1001', 'selfDevelopment': False, 'styleLearning': False, '_persona': 'test'}
                metrics = {}
                from contextvars import ContextVar
                event_var = ContextVar('ev', default=None)
                reflection.binding = (cfg, AlwaysFilteredProvider(), lambda: True, metrics, event_var)

                care = NS(track=lambda st, t: None)
                job, task = compression_admin.start_owner_force_compress(store, '1001', care)
                self.assertTrue(job['started'])
                res = await task
                self.assertTrue(res['ok'], res)
                self.assertEqual(res['reason'], 'degraded_checkpoint')
                self.assertTrue(res['lossy'])
                self.assertTrue(res['contentFilterFallback'])
                self.assertIsInstance(res.get('checkpointId'), int)
                self.assertFalse(compression_admin.has_force_compress_offer(store, 'bot_shared'))
            finally:
                store.close()

    async def test_owner_force_compress_zero_completed_rounds_with_failed_self_rounds(self):
        import tempfile, hashlib, journal_storage, semantic_async
        from behavior_store import BehaviorStore
        with tempfile.TemporaryDirectory() as tmp:
            store = BehaviorStore(str(Path(tmp) / 'behavior.sqlite'))
            try:
                db = store.db
                reflection = store.reflection
                reflection.shared_context = True
                store.shared_context = True
                store.model_journals['bot_shared'] = ReadonlyJournal(db, 'bot_shared')

                ev_self = json.dumps(['self', 'act-1'], separators=(',', ':'))
                msg_sys = {'role': 'system', 'content': 'System'}
                msg_poison = {'role': 'user', 'content': [{'type': 'text', 'text': SOURCE + model_json({'scope': 'group:200002', 'sender_id': '300003', 'event_id': 'g99', 'at': 105.0}) + '\n触发审核词'}]}
                msg_self = {'role': 'user', 'content': [{'type': 'text', 'text': SOURCE + model_json({'scope': 'self', 'sender_id': '999999', 'event_id': 'act-1', 'at': 110.0, 'kind': 'platform_service_not_user'}) + '\n{"kind":"autonomous_activation"}'}]}
                wire = [msg_sys, msg_poison, msg_self]
                snap = {'scope': '"bot_shared"', 'base': wire, 'wire': wire, 'state': {}, 'turns': 1, 'at': 110.0, 'group_turn': None, 'base_chars': 100, 'detail': '', 'usage': {}, 'authority': None, 'retirement': '', 'main_conversation': True}
                payload, _ = journal_storage.encode(snap)
                sha = hashlib.sha256(payload.encode()).hexdigest()
                db.execute("INSERT INTO fishbot_readonly_journals(scope,version,state,payload,sha,updated) VALUES(?,?,?,?,?,?)", ('"bot_shared"', 2, 'ready', payload, sha, 110.0))
                db.execute("CREATE TABLE IF NOT EXISTS fishbot_shared_inputs(id INTEGER PRIMARY KEY AUTOINCREMENT,scope TEXT,event TEXT,message TEXT,created REAL,UNIQUE(scope,event))")
                db.execute("INSERT INTO fishbot_shared_inputs(scope,event,message,created) VALUES(?,?,?,?)", ('group:200002', 'g99', json.dumps(msg_poison, ensure_ascii=False), 105.0))
                # Record a failed autonomous activation round whose effective_count == 0
                db.execute("INSERT INTO pipeline_events(scope,event,source,subject,stage,status,reason,attempted,confirmed,result,at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           ('self', 'act-1', 'autonomous', '999999', 'commit', 'blocked', 'model_request_failed:BadRequestError', 0, 0, json.dumps({'usage': {'modelCalls': 1, 'toolCalls': 0}}), 110.0))
                import activation_rounds
                activation_rounds.record(db, 'bot_shared', ev_self, 'act-1', source_scope='self', subject='999999', at=110.0)
                db.commit()

                self.assertEqual(activation_rounds.effective_count(db, 'bot_shared', 0), 0)

                calls = []
                class ShouldNotCallProvider:
                    async def text_chat_stream(self, **kwargs):
                        calls.append(kwargs)
                        raise AssertionError('Should not call LLM for 0-round unreplied tail reset')
                        yield  # pragma: no cover

                cfg = {'memorySummary': True, 'ownerUin': '100001', 'selfDevelopment': False, 'styleLearning': False, '_persona': 'test'}
                metrics = {}
                from contextvars import ContextVar
                event_var = ContextVar('ev', default=None)
                reflection.binding = (cfg, ShouldNotCallProvider(), lambda: True, metrics, event_var)
                reflection.checkpoint_callback = lambda scope: semantic_async.finish(store, cfg, scope)

                care = NS(track=lambda st, t: None)
                job, task = compression_admin.start_owner_force_compress(store, '100001', care)
                self.assertTrue(job['started'], job)
                res = await task
                self.assertTrue(res['ok'], res)
                self.assertTrue(res.get('unrepliedTailOnly'))
                self.assertEqual(len(calls), 0)
                # Verify Journal rebuilt without poison and fishbot_shared_inputs cleaned
                self.assertEqual(db.execute("SELECT count(*) FROM fishbot_shared_inputs WHERE event='g99'").fetchone()[0], 0)
                rebuilt = journal_storage.read_snapshot(db, '"bot_shared"', ready=True)
                self.assertNotIn('触发审核词', json.dumps(rebuilt['wire'], ensure_ascii=False))
            finally:
                store.close()

    async def test_owner_force_compress_zero_rounds_at_all_resets_unreplied_tail(self):
        import tempfile, hashlib, journal_storage, semantic_async
        from behavior_store import BehaviorStore
        with tempfile.TemporaryDirectory() as tmp:
            store = BehaviorStore(str(Path(tmp) / 'behavior.sqlite'))
            try:
                db = store.db
                reflection = store.reflection
                reflection.shared_context = True
                store.shared_context = True
                store.model_journals['bot_shared'] = ReadonlyJournal(db, 'bot_shared')

                msg_sys = {'role': 'system', 'content': 'System'}
                msg_poison = {'role': 'user', 'content': [{'type': 'text', 'text': SOURCE + model_json({'scope': 'group:200002', 'sender_id': '300003', 'event_id': 'g100', 'at': 205.0}) + '\n空轮次触发审核词'}]}
                wire = [msg_sys, msg_poison]
                snap = {'scope': '"bot_shared"', 'base': wire, 'wire': wire, 'state': {}, 'turns': 1, 'at': 205.0, 'group_turn': None, 'base_chars': 100, 'detail': '', 'usage': {}, 'authority': None, 'retirement': '', 'main_conversation': True}
                payload, _ = journal_storage.encode(snap)
                sha = hashlib.sha256(payload.encode()).hexdigest()
                db.execute("INSERT INTO fishbot_readonly_journals(scope,version,state,payload,sha,updated) VALUES(?,?,?,?,?,?)", ('"bot_shared"', 2, 'ready', payload, sha, 205.0))
                db.execute("CREATE TABLE IF NOT EXISTS fishbot_shared_inputs(id INTEGER PRIMARY KEY AUTOINCREMENT,scope TEXT,event TEXT,message TEXT,created REAL,UNIQUE(scope,event))")
                db.execute("INSERT INTO fishbot_shared_inputs(scope,event,message,created) VALUES(?,?,?,?)", ('group:200002', 'g100', json.dumps(msg_poison, ensure_ascii=False), 205.0))
                db.commit()

                cfg = {'memorySummary': True, 'ownerUin': '100001', 'selfDevelopment': False, 'styleLearning': False, '_persona': 'test'}
                metrics = {}
                from contextvars import ContextVar
                event_var = ContextVar('ev', default=None)
                reflection.binding = (cfg, NS(), lambda: True, metrics, event_var)
                reflection.tail_reset_callback = lambda scope: semantic_async.reset_unreplied_tail(store, cfg, scope)

                care = NS(track=lambda st, t: None)
                job, task = compression_admin.start_owner_force_compress(store, '100001', care)
                self.assertTrue(job['started'], job)
                res = await task
                self.assertTrue(res['ok'], res)
                self.assertEqual(res['reason'], 'unreplied_tail_reset')
                self.assertTrue(res.get('unrepliedTailOnly'))
                self.assertEqual(db.execute("SELECT count(*) FROM fishbot_shared_inputs WHERE event='g100'").fetchone()[0], 0)
                rebuilt = journal_storage.read_snapshot(db, '"bot_shared"', ready=True)
                self.assertNotIn('空轮次触发审核词', json.dumps(rebuilt['wire'], ensure_ascii=False))
            finally:
                store.close()


if __name__ == '__main__':
    unittest.main()
