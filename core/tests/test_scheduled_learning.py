"""Сквозная проводка расписания: настоящие SQLite/FTS, контролируемые media/model.

Это синтетика, не доказательство интеллекта модели и не live-приёмка школы.
"""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import os
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch, Mock

from uchenik import capture, coursebook, loopback, program, store, webinar_plan as plan
from uchenik.kb.errors import KbError

METHOD = '''## Метод: Проверка карточки наблюдения
1. Проверь заголовок карточки.
2. Проверь источник карточки.
3. Проверь один тезис карточки.
Критерии: один основной тезис, источник не заполнять по догадке.
Условия: работай только с переданными карточками.
Ограничения: не публиковать и не выдумывать источник.
'''


class ScheduledLearningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-scheduled-')
        self.stack = ExitStack()
        self.stack.enter_context(patch.dict(os.environ, UCHENIK_HOME=self.temp.name, UCHENIK_VAULT='memory'))
        self.stack.enter_context(patch.object(plan, '_RUNTIME_HALT', __import__('threading').Event()))
        self.clock = datetime.now(timezone.utc) + timedelta(hours=1)
        self.stack.enter_context(patch.object(plan, '_when', side_effect=lambda value: datetime.fromisoformat(value) if value else self.clock))
        self.stack.enter_context(patch.object(plan, 'ZoneInfo', return_value=timezone.utc))
        for obj, attr, value in ((coursebook, '_ACTIVE_SESSION', None), (capture, '_lesson_binding', None),
                (capture, '_worker', None), (capture, '_session_terminal', True),
                (capture, '_selected_id', ''), (capture, '_selected_title', ''), (capture, '_selected_native', {}),
                (loopback, '_binding', None), (loopback, '_thread', None),
                (loopback, '_lines', []), (loopback, '_segments', []), (loopback, '_marks', [])):
            self.stack.enter_context(patch.object(obj, attr, value))
        capture._paused.clear()
        self.db = store.connect()
        self.origin = 'https://school.example/course'
        self.source = coursebook.create_source(self.db, {'type':'meeting','origin':self.origin}, str(uuid.uuid4()), 'human')['data']['id']
        self.rights = coursebook.grant_rights(self.db, {'source_scope':{'origin':self.origin},
            'effects':['read','retain','capture','infer','derived','external_model'],
            'purpose':'Синтетический урок', 'evidence_refs':['controlled-fixture']}, str(uuid.uuid4()), 'human')['data']['id']
        self.db.execute('INSERT INTO learning_lessons VALUES (?,?,?,?,?,?,?)',
            ('lesson-one',self.origin,'Проверка карточки',self.origin+'/lesson/1','available','{}',1))
        self.db.commit()
        self.native = {'hwnd':10,'pid':20,'created':30}
        self.stack.enter_context(patch.object(capture, '_catalog', [{'id':'window-one','title':'Своё окно','native':self.native}]))
        self.os_adapter = self.stack.enter_context(patch('uchenik.window_capture._native'))
        self.os_adapter.return_value.identity.return_value = self.native
        self.video = self.stack.enter_context(patch.object(capture,'start_recording', return_value={'status':'starting'}))
        self.audio = self.stack.enter_context(patch.object(loopback,'start_listen', return_value={'status':'starting'}))
        self.page = self.stack.enter_context(patch.object(plan, '_connect_execution_source', return_value=None))
        self.due = self.clock + timedelta(minutes=2)
        self.item = plan.add_lesson({'local':self.due.replace(tzinfo=None).isoformat(),'tz':'UTC',
            'minutes':1,'join_before':0,'join_after':1,'source_id':self.source})
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.db.close()
        self.stack.close()
        self.temp.cleanup()

    def authorize(self, **extra):
        payload = {'expected_version':plan.lessons()[0]['version'], 'lesson_id':'lesson-one',
            'window_id':'window-one','system_audio_consent':False,'understanding_consent':False,'confirmation':True, **extra}
        return plan.authorize_execution(self.db, self.item['id'], payload, 'human')['data']['lesson']

    def run_due(self):
        self.clock = self.due
        return plan.dispatch_due()

    def test_no_authorization_or_future_means_no_effect(self):
        self.run_due()
        self.video.assert_not_called(); self.page.assert_not_called()
        self.clock = self.due - timedelta(seconds=1)
        self.authorize()
        self.assertEqual(plan.dispatch_due(), [])
        self.video.assert_not_called()

    def test_machine_wrong_confirmation_stale_and_scopes_rejected(self):
        payload = {'expected_version':1,'lesson_id':'lesson-one','window_id':'window-one',
                   'system_audio_consent':False,'understanding_consent':False,'confirmation':True}
        for actor, extra in [('machine',{}),('human',{'confirmation':False}),
                             ('human',{'expected_version':2}),('human',{'lesson_id':'other'}),
                             ('human',{'system_audio_consent':'true'}),('human',{'window_id':'other'})]:
            before = plan._path().read_bytes()
            with self.subTest(actor=actor, extra=extra), self.assertRaises((KbError, ValueError)):
                plan.authorize_execution(self.db, self.item['id'], {**payload,**extra}, actor)
            self.assertEqual(before, plan._path().read_bytes())
        self.video.assert_not_called(); self.audio.assert_not_called()

    def test_due_runs_once_without_forging_human_actor(self):
        self.authorize()
        with patch.object(coursebook,'start_session',side_effect=AssertionError('human API not dispatcher')):
            self.assertEqual(len(self.run_due()),1)
            self.assertEqual(plan.dispatch_due(),[])
        self.video.assert_called_once(); self.audio.assert_not_called()
        row = plan.lessons()[0]
        self.assertTrue(row['joined'])
        binding = self.video.call_args.kwargs['binding']
        self.assertTrue(coursebook.trusted_session(binding))
        self.assertFalse(coursebook.trusted_session(dict(binding)))

    def test_cancel_before_due_and_revoke_before_due_no_capture(self):
        self.authorize()
        row = plan.lessons()[0]
        plan.cancel_lesson(row['id'],row['version'])
        self.run_due()
        self.video.assert_not_called(); self.page.assert_not_called()

    def test_revoked_rights_block_before_connect(self):
        self.authorize()
        coursebook.revoke_rights(self.db,self.rights,{'expected_version':1},str(uuid.uuid4()),'human')
        self.run_due()
        self.video.assert_not_called(); self.page.assert_not_called()

    def test_replaced_window_blocks_before_connect(self):
        self.authorize()
        self.os_adapter.return_value.identity.return_value = {**self.native,'pid':99}
        self.run_due()
        self.video.assert_not_called(); self.page.assert_not_called()

    def test_expired_or_late_authorization_is_not_used(self):
        self.authorize()
        self.clock = self.due + timedelta(hours=1)
        plan.dispatch_due()
        self.video.assert_not_called(); self.page.assert_not_called()

    def test_expiry_or_edited_plan_cannot_run_old_authorization(self):
        self.authorize()
        row = plan.lessons()[0]
        plan.change_lesson(row['id'],{'expected_version':row['version'],'local':(self.due+timedelta(minutes=10)).replace(tzinfo=None).isoformat()})
        self.clock = self.due+timedelta(minutes=10)
        plan.dispatch_due()
        self.video.assert_not_called(); self.page.assert_not_called()

    def test_late_due_and_source_failure_never_retry(self):
        self.authorize()
        self.page.side_effect = OSError('controlled source failure')
        self.run_due(); plan.dispatch_due()
        self.page.assert_called_once(); self.video.assert_not_called()
        self.assertEqual(plan.lessons()[0]['execution']['state'],'blocked')

    def test_durable_claim_failure_prevents_all_effects(self):
        self.authorize()
        before = plan._path().read_bytes()
        self.clock = self.due
        with patch.object(plan,'_save',side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                plan.dispatch_due()
        self.assertEqual(before,plan._path().read_bytes())
        self.video.assert_not_called();self.page.assert_not_called()

    def test_claim_is_durable_before_source_and_post_effect_crash_is_not_replayed(self):
        self.authorize()
        def source(_auth):
            self.assertEqual(plan.lessons()[0]['execution']['state'],'dispatching')
            return None
        self.page.side_effect = source
        original = plan._execution_update
        def write(identity, **fields):
            if fields.get('state') == 'running':
                raise OSError('controlled post-effect crash')
            return original(identity, **fields)
        with patch.object(plan,'_execution_update',side_effect=write):
            self.run_due()
        plan.dispatch_due()
        self.video.assert_called_once()
        self.assertEqual(plan.lessons()[0]['execution']['state'],'unknown')

    def test_running_cancel_invalidates_capability_and_skips_model(self):
        self.authorize(understanding_consent=True)
        self.run_due()
        binding = coursebook._ACTIVE_SESSION
        row = plan.lessons()[0]
        plan.cancel_lesson(row['id'], row['version'])
        self.assertFalse(coursebook.trusted_session(binding))
        with patch.object(program,'finish_webinar', return_value={'saved':True,'status':'partial'}) as finish:
            plan.dispatch_due()
        finish.assert_called_once_with(unittest.mock.ANY,'',allow_understanding=False)
        self.assertEqual(plan.lessons()[0]['execution']['state'],'stopped')

    def test_runtime_halt_and_duplicate_dispatch_are_noops(self):
        self.authorize()
        plan._RUNTIME_LOCK.acquire()
        try:
            self.assertEqual(self.run_due(),[])
        finally:
            plan._RUNTIME_LOCK.release()
        plan._RUNTIME_HALT.set()
        self.assertEqual(plan.dispatch_due(),[])
        self.video.assert_not_called()

    def test_waiting_room_is_not_automatic_admission(self):
        self.authorize()
        plan.claim(self.item['id'],'wait',self.due.isoformat())
        self.run_due()
        self.video.assert_not_called(); self.page.assert_not_called()
        self.assertFalse(plan.lessons()[0]['joined'])

    def test_manual_claim_does_not_get_second_automatic_entry(self):
        self.authorize()
        plan.claim(self.item['id'],'admit',self.due.isoformat())
        self.run_due()
        self.video.assert_not_called(); self.page.assert_not_called()
        self.assertEqual(plan.lessons()[0]['admission'],'admitted')

    def test_completed_history_does_not_require_stopping_media(self):
        self.authorize()
        self.run_due()
        self.clock = self.due + timedelta(minutes=1)
        with patch.object(program,'finish_webinar',return_value={'saved':True,'status':'partial'}):
            plan.dispatch_due()
        row = plan.lessons()[0]
        self.assertEqual(row['state'],'completed')
        cancelled = plan.cancel_lesson(row['id'],row['version'])
        self.assertTrue(cancelled['joined'])
        self.assertFalse(cancelled['stop_required'])

    def test_unknown_outcome_requires_stop_even_without_join_receipt(self):
        self.authorize()
        self.video.return_value = {'status':'blocked'}
        self.run_due()
        row = plan.lessons()[0]
        self.assertFalse(row['joined'])
        self.assertEqual(row['execution']['state'],'unknown')
        self.assertTrue(plan.cancel_lesson(row['id'],row['version'])['stop_required'])

    def test_restart_marks_unknown_and_does_not_replay(self):
        self.authorize()
        self.run_due()
        with patch.object(plan,'_RUNTIME_OWNER','another-process'):
            plan.recover_schedule_runs()
            self.assertEqual(plan.lessons()[0]['execution']['state'],'unknown')
            self.assertEqual(plan.dispatch_due(),[])
        self.video.assert_called_once()

    def test_capture_blocked_is_not_joined(self):
        self.authorize()
        self.video.return_value = {'status':'blocked'}
        self.run_due()
        row = plan.lessons()[0]
        self.assertFalse(row['joined'])
        self.assertEqual(row['execution']['state'],'unknown')

    def test_audio_requires_own_consent_and_failure_stops_the_run(self):
        self.authorize(system_audio_consent=True)
        self.audio.return_value = {'status':'blocked'}
        with patch.object(capture,'stop_recording') as stop_video, patch.object(loopback,'stop_capture') as stop_audio:
            self.run_due()
        self.audio.assert_called_once()
        stop_video.assert_called_once(); stop_audio.assert_called_once()
        self.assertFalse(plan.lessons()[0]['joined'])

    def test_worker_dispatches_at_due_without_explicit_tick(self):
        self.authorize()
        with patch.object(plan,'_RUNTIME_THREAD',None):
            plan.start_schedule_worker()
            try:
                self.clock = self.due
                deadline = time.monotonic()+4
                while not self.video.called and time.monotonic()<deadline:
                    time.sleep(.02)
                self.video.assert_called_once()
            finally:
                self.assertTrue(plan.stop_schedule_worker())

    def test_cancellation_between_source_read_and_start_prevents_capture(self):
        self.authorize()
        def changed(_auth):
            row = plan.lessons()[0]
            plan.cancel_lesson(row['id'],row['version'])
        self.page.side_effect = changed
        self.run_due()
        self.video.assert_not_called()

    def test_audio_segment_after_cancellation_is_not_committed(self):
        self.authorize()
        self.run_due()
        row = plan.lessons()[0]
        plan.cancel_lesson(row['id'],row['version'])
        with self.assertRaises(OSError):
            loopback._persist_segment({'text':'Поздний сегмент'})
        self.assertIsNone(self.db.execute("SELECT 1 FROM schema_events WHERE kind='lesson.audio.segment'").fetchone())

    def test_audio_tail_finalization_is_bounded_by_schedule_and_permissions(self):
        import threading
        self.authorize(system_audio_consent=True)
        self.run_due()
        binding = coursebook._ACTIVE_SESSION
        self.clock = self.due + timedelta(minutes=1)
        started = self.due.isoformat()
        self.assertFalse(coursebook.trusted_session(binding))
        self.assertTrue(plan.audio_tail_finalization_allowed(self.db,binding,started,55,59.9))
        for end in (60.1, float('nan'), float('inf'), -1):
            self.assertFalse(plan.audio_tail_finalization_allowed(self.db,binding,started,55,end))
        with patch.object(loopback,'_finish',threading.Event()), patch.object(loopback,'_started',started):
            loopback._finish.set()
            segment = {'started_utc':started,'start_seconds':55,'end_seconds':59.9,'text':'Последний разрешённый фрагмент'}
            loopback._persist_segment(segment,finalizing=True)
            with self.assertRaises(OSError):
                loopback._persist_segment({**segment,'end_seconds':60.1},finalizing=True)
            loopback._finish.clear()
            with self.assertRaises(OSError):
                loopback._persist_segment(segment,finalizing=True)
        self.assertEqual(self.db.execute("SELECT count(*) FROM schema_events WHERE kind='lesson.audio.segment'").fetchone()[0],1)
        coursebook.revoke_rights(self.db,self.rights,{'expected_version':1},str(uuid.uuid4()),'human')
        self.assertFalse(plan.audio_tail_finalization_allowed(self.db,binding,started,55,59.9))

    def test_audio_tail_cannot_survive_schedule_cancel_or_replaced_window(self):
        self.authorize(system_audio_consent=True)
        self.run_due()
        binding = coursebook._ACTIVE_SESSION
        self.clock = self.due + timedelta(minutes=1)
        started = self.due.isoformat()
        self.os_adapter.return_value.identity.return_value = {**self.native,'pid':99}
        self.assertFalse(plan.audio_tail_finalization_allowed(self.db,binding,started,55,59))
        self.os_adapter.return_value.identity.return_value = self.native
        row = plan.lessons()[0]
        plan.cancel_lesson(row['id'],row['version'])
        self.assertFalse(plan.audio_tail_finalization_allowed(self.db,binding,started,55,59))

    def test_browser_target_loss_and_changed_page_never_fall_back(self):
        from uchenik import browser
        self.db.execute("UPDATE learning_sources SET type='browser' WHERE id=?",(self.source,))
        self.db.commit()
        target = {'id':'exact-target','url':self.origin+'/lesson/1','webSocketDebuggerUrl':'ws://127.0.0.1:9222/devtools/page/exact-target'}
        with patch.object(browser,'_page_list',return_value=[target]):
            self.authorize()
            self.run_due()
        binding = coursebook._ACTIVE_SESSION
        with patch.object(browser,'_page_list',return_value=[{**target,'id':'foreign-target'}]):
            self.assertFalse(coursebook.trusted_session(binding))
        with patch.object(browser,'_page_list',return_value=[target]), patch.object(browser,'Cdp') as cdp:
            cdp.return_value.evaluate.side_effect = [{'url':target['url'],'locked':False},{'url':self.origin+'/other','locked':False}]
            cdp.return_value.call.return_value = {'result':{'data':'iVBORw=='}}
            with self.assertRaises(OSError):
                plan.capture_scheduled_page(plan.lessons()[0]['authorization'])
            cdp.return_value.close.assert_called_once()

    def test_index_failure_after_save_is_unknown_without_repeating_model(self):
        self.authorize(understanding_consent=True)
        self.page.return_value = {'url':self.origin+'/lesson/1','text':METHOD,
                                  'captured_utc':store.now(),'source':'rendered_page'}
        session = self.run_due()[0]['session_id']
        self.clock = self.due + timedelta(minutes=1)
        with patch.object(capture,'status',return_value={'session_id':session,'running':False}), \
             patch('uchenik.model_policy.status',return_value={'lesson_summary_allowed':True,'vision_allowed':False,'unknown_requests':0}), \
             patch('uchenik.settings.load_public',return_value={'base_url':'https://provider.invalid/v1','model':'controlled'}), \
             patch('uchenik.settings.read_key',return_value='not-a-real-key'), \
             patch('uchenik.dialogue.openai_complete',return_value=METHOD) as model, \
             patch('uchenik.kb.articles.refresh',side_effect=OSError('controlled index failure')):
            with self.assertRaises(OSError):
                plan.dispatch_due()
            self.assertEqual(plan.lessons()[0]['execution']['state'], 'finishing')
            self.assertEqual(plan.dispatch_due(), [])
            model.assert_called_once()
        with patch.object(plan, '_RUNTIME_OWNER', 'restarted-after-index-failure'):
            plan.recover_schedule_runs()
        self.assertEqual(plan.lessons()[0]['execution']['state'], 'unknown')
        # Документ и уже полученный ответ не потеряны; unknown не запускает платный повтор.
        docs = self.db.execute("SELECT body FROM documents WHERE source=?", ('session:'+session,)).fetchall()
        self.assertTrue(any('Вывод модели' in row['body'] and METHOD.strip() in row['body'] for row in docs))
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM schema_events WHERE kind='lesson.understanding.chunk'").fetchone())
        self.assertIsNone(self.db.execute('SELECT 1 FROM kb_competencies').fetchone())

    def test_full_saved_page_understanding_retrieval_and_practice_preparation(self):
        self.authorize(understanding_consent=True)
        self.page.return_value = {'url':self.origin+'/lesson/1','text':METHOD,
                                  'captured_utc':store.now(),'source':'rendered_page'}
        result = self.run_due()[0]
        session = result['session_id']
        self.clock = self.due + timedelta(minutes=1)
        with patch.object(capture,'status',return_value={'session_id':session,'running':False}), \
             patch('uchenik.model_policy.status',return_value={'lesson_summary_allowed':True,'vision_allowed':False,'unknown_requests':0}), \
             patch('uchenik.settings.load_public',return_value={'base_url':'https://provider.invalid/v1','model':'controlled'}), \
             patch('uchenik.settings.read_key',return_value='not-a-real-key'), \
             patch('uchenik.dialogue.openai_complete',return_value=METHOD) as model:
            finished = plan.dispatch_due()[0]
        model.assert_called_once()
        self.assertTrue(finished['saved'])
        self.assertEqual(finished['understanding_status'],'completed')
        self.assertEqual(finished['status'],'partial')  # Нет аудио/кадров — не полное восприятие.
        docs = store.search(self.db,'источник карточки')
        self.assertTrue(any(d['source'] == 'session:'+session for d in docs))
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM schema_events WHERE kind='lesson.understanding.chunk'").fetchone())
        # Проверяем SQLite до любого GET/refresh: завершение само готовит знания.
        competency = self.db.execute('SELECT public_id FROM kb_competencies LIMIT 1').fetchone()
        self.assertIsNotNone(competency, 'Метод должен появиться без открытия раздела знаний.')
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM kb_proposals LIMIT 1').fetchone())
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM kb_changes LIMIT 1').fetchone())
        from uchenik.kb.practice import queue_practice
        task = queue_practice(self.db, {'competency_id':competency['public_id'],
            'cards':[{'id':'new','title':'Новая карточка','source':'https://evidence.example/item','theses':['Один тезис'],'type':'наблюдение'}]}, str(uuid.uuid4()),'machine')
        self.assertEqual(task['data']['status'],'waiting_user')
        # Машина не присвоила профессиональную квалификацию и не разрешила практику за человека.
        self.assertIsNotNone(task['data']['confirmation'])
        coursebook.revoke_rights(self.db,self.rights,{'expected_version':1},str(uuid.uuid4()),'human')
        self.assertEqual(store.search(self.db,'источник карточки'),[])


if __name__ == '__main__':
    unittest.main()
