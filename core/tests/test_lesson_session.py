"""SQLite-связка занятия с контролируемыми media/model adapters, не live-приёмка."""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from uchenik import capture, coursebook, dialogue, loopback, program, store
from uchenik.kb.errors import KbError


class LessonSessionTests(unittest.TestCase):
    def setUp(self):
        capture.stop_recording()
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-lesson-test-')
        self.stack = ExitStack()
        self.stack.enter_context(patch.dict(os.environ, UCHENIK_HOME=self.temp.name, UCHENIK_VAULT='memory'))
        for obj, attr, value in ((coursebook, '_ACTIVE_SESSION', None), (capture, '_lesson_binding', None),
                (capture, '_worker', None), (capture, '_session_terminal', True),
                (capture, '_selected_id', ''), (capture, '_selected_title', ''), (capture, '_selected_native', {}),
                (loopback, '_binding', None), (loopback, '_thread', None),
                (loopback, '_lines', []), (loopback, '_segments', []), (loopback, '_marks', [])):
            self.stack.enter_context(patch.object(obj, attr, value))
        capture._paused.clear()
        self.db = store.connect()
        self.origin = 'https://school.example/course'
        self.source = coursebook.create_source(self.db, {'type':'meeting', 'origin':self.origin}, str(uuid.uuid4()), 'human')['data']['id']
        self.rights = coursebook.grant_rights(self.db, {'source_scope':{'origin':self.origin},
            'effects':['read','capture','retain','infer','external_model'], 'purpose':'Контрольный урок',
            'evidence_refs':['synthetic-consent']}, str(uuid.uuid4()), 'human')['data']['id']
        self.db.execute("INSERT INTO learning_lessons VALUES (?,?,?,?,?,?,?)", ('lesson-one',self.origin,'Контрольный урок',self.origin+'/lesson/1','available','{}',1))
        self.db.commit()
        self.native = {'hwnd': 10, 'pid': 20, 'created': 30}
        self.stack.enter_context(patch.object(capture, '_catalog', [{'id':'window-one','title':'Своё окно','native':self.native}]))

    def tearDown(self):
        loopback.stop_capture(timeout=5)
        capture.stop_recording()
        self.db.close()
        self.stack.close()
        self.temp.cleanup()

    def start(self, audio=False):
        with patch.object(capture, 'start_recording', return_value={'status':'starting'}) as video, \
             patch.object(loopback, 'start_listen', return_value={'status':'starting'}) as sound:
            result = coursebook.start_session(self.db, {'source_id':self.source,'lesson_id':'lesson-one',
                'window_id':'window-one','system_audio_consent':audio}, 'human')['data']
            binding = video.call_args.kwargs['binding']
            if audio:
                self.assertIs(sound.call_args.kwargs['binding'], binding)
            else:
                sound.assert_not_called()
        return result, binding

    def test_frame_start_refusal_does_not_gate_consented_audio(self):
        for consent in (False, True):
            with self.subTest(consent=consent), \
                 patch.object(capture, 'start_recording', return_value={'status': 'blocked', 'running': False}), \
                 patch.object(loopback, 'start_listen', return_value={'status': 'starting'}) as audio:
                result = coursebook.start_session(self.db, {'source_id': self.source, 'lesson_id': 'lesson-one',
                    'window_id': 'window-one', 'system_audio_consent': consent}, 'human')['data']
                self.assertEqual(result['capture']['status'], 'blocked')
                self.assertEqual(audio.call_count, int(consent))
                if consent:
                    self.assertIs(audio.call_args.kwargs['binding'], coursebook._ACTIVE_SESSION)
                stream = 'capture.session:' + result['session_id']
                gap = self.db.execute("SELECT body FROM schema_events WHERE stream=? AND kind='capture.gap'", (stream,)).fetchone()
                self.assertEqual(json.loads(gap['body'])['reason'], 'frame_start_unavailable')
                self.assertEqual(self.db.execute("SELECT count(*) FROM schema_events WHERE stream=? AND kind='lesson.audio.gap'",
                    ('lesson.session:' + result['session_id'],)).fetchone()[0], 0)

    def test_frame_stopping_still_requests_graceful_audio_stop(self):
        with patch.object(capture, 'stop_recording', return_value={'status': 'stopping', 'running': True}), \
             patch.object(loopback, 'stop_capture', return_value={'stopped': True}) as audio, \
             patch.object(program, 'add_document', side_effect=AssertionError('Не завершать живые кадры')):
            result = program.finish_webinar(self.db, '', allow_understanding=False)
        self.assertFalse(result['saved'])
        self.assertEqual(result['status'], 'stopping')
        audio.assert_called_once_with(finalize=True)

    def test_human_start_mints_shared_context_and_unforgeable_binding(self):
        result, binding = self.start(audio=True)
        self.assertEqual(result['context_id'], result['session_id'])
        self.assertEqual(result['source_id'], self.source)
        self.assertIsNotNone(self.db.execute('SELECT id FROM contexts WHERE id=?', (result['session_id'],)).fetchone())
        with patch('uchenik.window_capture._native') as native:
            native.return_value.identity.return_value = self.native
            self.assertTrue(coursebook.trusted_session(binding))
            self.assertFalse(coursebook.trusted_session(dict(binding)))
            native.return_value.identity.return_value = {**self.native,'pid':99}
            self.assertFalse(coursebook.trusted_session(binding))
        coursebook.revoke_rights(self.db, self.rights, {'expected_version':1}, str(uuid.uuid4()), 'human')
        self.assertFalse(coursebook.trusted_session(binding, check_window=False))
        self.assertFalse(coursebook.source_allowed(self.db, 'session:'+result['session_id']))

    def test_machine_and_unregistered_lesson_do_not_start_streams(self):
        payload = {'source_id':self.source,'lesson_id':'lesson-one','window_id':'window-one'}
        with patch.object(capture,'start_recording') as video, patch.object(loopback,'start_listen') as audio:
            for actor, extra in (('machine',{}), ('human',{'lesson_id':'forged'}), ('human',{'window_id':'forged'})):
                with self.assertRaises((KbError,ValueError)):
                    coursebook.start_session(self.db, {**payload,**extra}, actor)
            video.assert_not_called(); audio.assert_not_called()

    def test_audio_status_exposes_only_worker_bound_source_and_session(self):
        result, binding = self.start()
        with patch.object(loopback,'_binding',binding), patch.object(loopback,'_thread') as worker, \
             patch.object(loopback,'_ready') as ready, patch.object(loopback,'_stop') as stopped, \
             patch.object(coursebook,'trusted_session',return_value=True):
            worker.is_alive.return_value=True;ready.is_set.return_value=True;stopped.is_set.return_value=False
            state=loopback.sound_status()
            self.assertEqual(state['source_id'],self.source)
            self.assertEqual(state['session_id'],result['session_id'])
            self.assertTrue(state['hear'])
            with patch.object(capture,'status',return_value={'running':True,'source_id':self.source,
                    'session_id':result['session_id'],'cursor':1}):
                self.assertTrue(coursebook.preflight_session(self.db,result['session_id'])['data']['hear'])

    def audio_adapter(self, binding, *, recognize=None, opening=None, samples=64000):
        import numpy as np
        from uchenik import process_loopback_win
        from uchenik.voice import worker, model
        from unittest.mock import Mock
        client = Mock()
        once = [False]
        def read(cap):
            if once[0]:
                return []
            once[0] = True
            return [(np.ones(samples, dtype=np.float32) * .1, True)]
        api = {'com_init': Mock(), 'com_uninit': Mock(),
               'open': Mock(side_effect=opening, return_value=(client, object())), 'read': read}
        self.stack.enter_context(patch.object(process_loopback_win, '_loopback_api', return_value=api))
        from asr_fake import fake_recognizer
        recognizer = fake_recognizer(endpoint_samples=64000, recognize=recognize)
        self.stack.enter_context(patch.object(worker, '_load_recognizer', return_value=recognizer))
        # Этот адаптер задаёт streaming endpoint_samples; VAD default проверяется отдельно.
        from functools import partial
        self.stack.enter_context(patch.object(loopback, '_listen', partial(loopback._listen, phrase_factory=None)))
        self.stack.enter_context(patch.object(model, 'model_ready', return_value=True))
        native = self.stack.enter_context(patch('uchenik.window_capture._native'))
        native.return_value.identity.return_value = self.native
        self.assertEqual(loopback.start_listen(binding=binding)['status'], 'starting')
        return api, client

    def wait_audio(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(predicate())

    @unittest.skipUnless(os.name == 'nt', 'Windows process-loopback glue')
    def test_process_audio_uses_exact_bound_pid_and_persists_provenance(self):
        result, binding = self.start(audio=True)
        api, client = self.audio_adapter(binding)
        self.wait_audio(lambda: any(row.get('text') for row in loopback.segments()))
        self.assertTrue(loopback.stop_capture(timeout=5)['stopped'])
        api['open'].assert_called_once_with(self.native['pid'])
        api['com_uninit'].assert_called_once()
        client.Stop.assert_called_once()
        self.assertFalse(any(t.name == 'uchenik-process-audio' and t.is_alive() for t in threading.enumerate()))
        rows = self.db.execute("SELECT body FROM schema_events WHERE kind='lesson.audio.segment'").fetchall()
        self.assertEqual(len(rows), 1)
        segment = json.loads(rows[0]['body'])
        self.assertEqual(segment['session_id'], result['session_id'])
        self.assertEqual(segment['source'], 'wasapi-process-loopback')
        self.assertEqual(segment['native_sha256'], binding['native_sha256'])
        from uchenik.paths import data_dir
        import hashlib
        audio = data_dir() / segment['audio_ref']['file']
        self.assertEqual(hashlib.sha256(audio.read_bytes()).hexdigest(), segment['audio_ref']['sha256'])
        self.assertTrue(any(row.get('gap') for row in loopback.segments()))
        self.assertFalse(loopback.sound_status()['teacher_isolated'])

    @unittest.skipUnless(os.name == 'nt', 'Windows process-loopback glue')
    def test_process_audio_activation_failure_never_falls_back(self):
        _, binding = self.start(audio=True)
        api, _ = self.audio_adapter(binding, opening=OSError('controlled refusal'))
        self.wait_audio(lambda: loopback._thread is not None and not loopback._thread.is_alive())
        self.assertEqual(loopback.sound_status()['status'], 'blocked')
        api['open'].assert_called_once_with(self.native['pid'])
        api['com_uninit'].assert_called_once()
        self.assertTrue(any(row.get('gap') for row in loopback.segments()))
        self.assertEqual(self.db.execute("SELECT count(*) FROM schema_events WHERE kind='lesson.audio.segment'").fetchone()[0], 0)

    @unittest.skipUnless(os.name == 'nt', 'Windows process-loopback glue')
    def test_revocation_during_asr_discards_audio_and_transcript(self):
        _, binding = self.start(audio=True)
        def revoke(*args, **kwargs):
            db = store.connect()
            try:
                coursebook.revoke_rights(db, self.rights, {'expected_version':1}, str(uuid.uuid4()), 'human')
            finally:
                db.close()
            return 'Недопустимый текст'
        self.audio_adapter(binding, recognize=revoke)
        self.wait_audio(lambda: not loopback._thread.is_alive())
        self.assertEqual(loopback.sound_status()['status'], 'blocked')
        self.assertEqual(self.db.execute("SELECT count(*) FROM schema_events WHERE kind='lesson.audio.segment'").fetchone()[0], 0)
        from uchenik.paths import data_dir
        self.assertEqual(list((data_dir() / 'webinar').rglob('*.wav')), [])
        self.assertNotIn('Недопустимый', loopback.stop_listen())

    @unittest.skipUnless(os.name == 'nt', 'Windows process-loopback glue')
    def test_stop_during_asr_waits_and_rejects_late_result(self):
        _, binding = self.start(audio=True)
        entered, release = threading.Event(), threading.Event()
        def delayed(*args, **kwargs):
            entered.set()
            release.wait(5)
            return 'Поздний результат'
        _, client = self.audio_adapter(binding, recognize=delayed)
        try:
            self.assertTrue(entered.wait(3))
            self.assertFalse(loopback.stop_capture(timeout=.01)['stopped'])
            release.set()
            self.assertTrue(loopback.stop_capture(timeout=5)['stopped'])
            self.assertNotIn('Поздний', loopback.stop_listen())
            self.assertEqual(self.db.execute("SELECT count(*) FROM schema_events WHERE kind='lesson.audio.segment'").fetchone()[0], 0)
            client.Stop.assert_called_once()
        finally:
            release.set()

    @unittest.skipUnless(os.name == 'nt', 'Windows process-loopback glue')
    def test_normal_finish_recognizes_short_tail_and_commits_audio(self):
        _, binding = self.start(audio=True)
        api, client = self.audio_adapter(binding, samples=800)
        self.wait_audio(lambda: loopback._ready.is_set())
        time.sleep(.05)
        self.assertTrue(loopback.stop_capture(timeout=5, finalize=True)['stopped'])
        rows = self.db.execute("SELECT body FROM schema_events WHERE kind='lesson.audio.segment'").fetchall()
        self.assertEqual(len(rows), 1)
        segment = json.loads(rows[0]['body'])
        self.assertEqual(segment['text'], 'Контрольная речь')
        from uchenik.paths import data_dir
        import wave
        with wave.open(str(data_dir() / segment['audio_ref']['file'])) as audio:
            self.assertEqual(audio.getnframes(), 800)
        self.assertFalse(any(s.get('gap') for s in loopback.segments() if s.get('gap') != 'Аудиопоток приложения сообщил о пропуске.'))
        client.Stop.assert_called_once()

    @unittest.skipUnless(os.name == 'nt', 'Windows process-loopback glue')
    def test_graceful_finish_waits_for_asr_but_emergency_stop_cancels_it(self):
        _, binding = self.start(audio=True)
        entered, release = threading.Event(), threading.Event()
        def delayed(*args, **kwargs):
            entered.set()
            release.wait(5)
            return 'Не принимать после отмены'
        self.audio_adapter(binding, recognize=delayed)
        try:
            self.assertTrue(entered.wait(3))
            self.assertFalse(loopback.stop_capture(timeout=.01, finalize=True)['stopped'])
            self.assertFalse(loopback.stop_capture(timeout=.01)['stopped'])
            release.set()
            self.assertTrue(loopback.stop_capture(timeout=5, finalize=True)['stopped'])
            self.assertEqual(self.db.execute("SELECT count(*) FROM schema_events WHERE kind='lesson.audio.segment'").fetchone()[0],0)
        finally:
            release.set()

    @unittest.skipUnless(os.name == 'nt', 'Windows process-loopback glue')
    def test_graceful_finish_accepts_already_running_asr(self):
        _, binding = self.start(audio=True)
        entered, release = threading.Event(), threading.Event()
        def delayed(*args, **kwargs):
            entered.set()
            release.wait(5)
            return 'Завершённый фрагмент'
        self.audio_adapter(binding, recognize=delayed)
        try:
            self.assertTrue(entered.wait(3))
            self.assertFalse(loopback.stop_capture(timeout=.01, finalize=True)['stopped'])
            release.set()
            self.assertTrue(loopback.stop_capture(timeout=5, finalize=True)['stopped'])
            rows = self.db.execute("SELECT body FROM schema_events WHERE kind='lesson.audio.segment'").fetchall()
            self.assertEqual(len(rows),1)
            self.assertEqual(json.loads(rows[0]['body'])['text'], 'Завершённый фрагмент')
        finally:
            release.set()

    def test_audio_requires_original_capability_and_explicit_consent(self):
        _, binding = self.start(audio=False)
        with patch('uchenik.voice.worker._load_recognizer', side_effect=AssertionError('must not start')):
            for candidate in (None, dict(binding), binding):
                self.assertEqual(loopback.start_listen(binding=candidate)['status'], 'blocked')
        with self.assertRaises(TypeError):
            loopback.start_listen(pid=20)

    @unittest.skipUnless(os.name == 'nt', 'Windows process-loopback glue')
    def test_native_identity_change_stops_process_audio(self):
        _, binding = self.start(audio=True)
        api, client = self.audio_adapter(binding)
        self.wait_audio(lambda: loopback._ready.is_set())
        capture._selected_native = {**self.native, 'created': 99}
        self.wait_audio(lambda: not loopback._thread.is_alive())
        self.assertEqual(loopback.sound_status()['status'], 'blocked')
        self.assertFalse(loopback.sound_status()['hear'])
        client.Stop.assert_called_once()
        api['open'].assert_called_once()

    def test_finish_never_globs_unrelated_frames(self):
        result,binding=self.start()
        from uchenik.lifecycle import append_event
        for session, name in ((result['session_id'],'owned.png'),('another-session','foreign.png')):
            append_event(self.db,'capture.session:'+session,'capture.frame',{'session_id':session,'frame':{'name':name,'sha256':'fixture'}})
        video={'running':False,'session_id':result['session_id']}
        with patch.object(capture,'status',return_value=video), patch.object(loopback,'lesson_binding',return_value=dict(binding)), \
             patch.object(loopback,'stop_listen',return_value='Объяснение контрольного метода.'), \
             patch.object(loopback,'stop_capture',return_value={'stopped':True}), \
             patch.object(program,'_summarize',return_value={'text':'','status':'skipped','model_called':False}) as summary:
            saved=program.finish_webinar(self.db,'Заметка')
            self.assertEqual(saved['frames'],1)
            self.assertEqual(saved['session_id'],result['session_id'])
            self.assertEqual([f['name'] for f in summary.call_args.kwargs['frame_refs']],['owned.png'])
        rows=self.db.execute('SELECT source,body FROM documents').fetchall()
        self.assertTrue(all(row['source']=='session:'+result['session_id'] for row in rows))
        self.assertNotIn('foreign.png',' '.join(row['body'] for row in rows))
        self.assertIn('Источник звука этой записи не подтверждён',' '.join(row['body'] for row in rows))
        self.assertNotIn('общий системный выход WASAPI',' '.join(row['body'] for row in rows))

    def test_finished_note_reports_persisted_process_audio_not_system_mix(self):
        result, binding = self.start(audio=True)
        from uchenik.lifecycle import append_event
        append_event(self.db, 'lesson.session:'+result['session_id'], 'lesson.audio.segment',
                     {'source':'wasapi-process-loopback','text':'Контрольная речь',
                      'session_id':result['session_id'], 'context_id':result['session_id']})
        with patch.object(capture,'status',return_value={'running':False,'session_id':result['session_id']}), \
             patch.object(loopback,'lesson_binding',return_value=binding), \
             patch.object(loopback,'stop_capture',return_value={'stopped':True}), \
             patch.object(loopback,'stop_listen',return_value=''), \
             patch.object(program,'_summarize',return_value={'text':'','status':'skipped','model_called':False}):
            saved=program.finish_webinar(self.db,'')
        body=self.db.execute('SELECT body FROM documents WHERE source=?',('session:'+result['session_id'],)).fetchone()['body']
        self.assertIn('приложение выбранного окна и его дочерние процессы',body)
        self.assertIn('Контрольная речь',body)
        self.assertNotIn('общий системный выход WASAPI',body)
        self.assertEqual(saved['status'],'partial')
        self.assertIn('Полное восприятие занятия не подтверждено',saved['summary'])

    def test_summary_covers_tail_and_stops_on_unknown_without_retry(self):
        transcript='А'*4000+'Б'*4000+'В'*1000
        policy={'lesson_summary_allowed':True,'local_materials_allowed':True,'vision_allowed':False,'unknown_requests':0}
        seen=[]
        def complete(base,key,model,messages,**kwargs):
            seen.append(messages)
            return 'Разобранный метод '+str(len(seen))
        with patch('uchenik.model_policy.status',return_value=policy), \
             patch.object(dialogue,'openai_complete',side_effect=complete), \
             patch('uchenik.settings.load_public',return_value={'base_url':'https://example.test/v1','model':'fixture'}), \
             patch('uchenik.settings.read_key',return_value='synthetic-key'):
            summary=program._summarize(transcript)
            self.assertEqual(summary['covered_chars'],len(transcript))
            self.assertEqual(summary['status'],'completed')
            self.assertEqual(len(seen),3)
            self.assertIn('В'*1000,seen[-1][-1]['content'][0]['text'])
            seen.clear()
            # Тот же transcript восстанавливается из durable chunks без новой отправки.
            replay=program._summarize(transcript)
            self.assertEqual(replay['status'],'completed')
            self.assertEqual(replay['text'],summary['text'])
            self.assertEqual(replay['covered_chars'],len(transcript))
            self.assertFalse(replay['model_called'])
            self.assertEqual(seen,[])
            # Для неизвестного исхода нужен другой материал, а не готовый checkpoint.
            unknown_transcript='Г'+transcript[1:]
            def unknown(*args,**kwargs):
                seen.append(args)
                policy['unknown_requests']=1
                return 'Частичный метод'
            with patch.object(dialogue,'openai_complete',side_effect=unknown):
                partial=program._summarize(unknown_transcript)
                self.assertEqual(partial['status'],'partial')
                self.assertEqual(partial['covered_chars'],4000)
                self.assertEqual(len(seen),1)
                self.assertTrue(partial['model_called'])
                resumed=program._summarize(unknown_transcript)
            self.assertEqual(resumed['status'],'partial')
            self.assertEqual(resumed['covered_chars'],4000)
            self.assertEqual(resumed['text'],partial['text'])
            self.assertFalse(resumed['model_called'])
            self.assertEqual(len(seen),1)  # unknown блокирует следующий chunk и повтор.
            self.assertEqual(policy['unknown_requests'],1)

    def test_reply_uses_only_own_bounded_history_and_followup_retrieval(self):
        store.add_document(self.db,'lesson.txt','Метод','Контекстныймаркер: порог семнадцать.')
        for index in range(12):
            store.add_turn(self.db,'user','Контекстныймаркер '+str(index),False,context_id='own')
            store.add_turn(self.db,'uchenik','Ответ '+str(index),False,context_id='own')
        store.add_turn(self.db,'user','ЧУЖОЙ РАЗГОВОР',False,context_id='other')
        self.db.commit()
        policy={'local_materials_allowed':True}
        with patch.object(dialogue,'require_model_start'),patch('uchenik.model_policy.status',return_value=policy), \
             patch.object(dialogue,'load_provider_route',return_value={'base_url':'https://example.test','model':'fixture'}), \
             patch.object(dialogue,'openai_complete',return_value='Уточнённый ответ') as complete:
            result=dialogue.reply(self.db,'Почему это так?',context_id='own')
            self.assertEqual(result['status'],'completed')
            messages=complete.call_args.args[3]
            self.assertLessEqual(len(messages),10)
            self.assertNotIn('ЧУЖОЙ РАЗГОВОР',json.dumps(messages,ensure_ascii=False))
            self.assertIn('семнадцать',messages[-1]['content'])

    def test_bound_capture_receipt_and_document_share_lesson_id(self):
        result,binding=self.start()
        with patch('uchenik.window_capture._native') as native:
            native.return_value.identity.return_value=self.native
            capture.start_recording(store.connect,grab=lambda:capture.png_frame('Своё окно'),interval=.001,limit=1,binding=binding)
            capture._worker.join(3)
        state=capture.status()
        self.assertEqual(state['session_id'],result['session_id'])
        self.assertEqual(state['source_id'],self.source)
        self.assertEqual(state['cursor'],1)
        row=self.db.execute("SELECT source FROM documents WHERE title LIKE 'urok-%'").fetchone()
        self.assertEqual(row['source'],'session:'+result['session_id'])
        frames=self.db.execute("SELECT body FROM schema_events WHERE kind='capture.frame'").fetchall()
        self.assertEqual(json.loads(frames[0]['body'])['context_id'],result['context_id'])

    def test_voice_utterance_uses_selected_text_conversation(self):
        from uchenik.voice import service
        with patch.object(service,'begin_listen_gate',return_value=(True,'')),              patch.object(service,'_audio_bytes',return_value=b'fixture'),              patch.object(service,'decode_audio',return_value=([.1]*30,16000)),              patch.object(service,'_transcribe',return_value='Контрольный вопрос'),              patch.object(service,'echo_of_tts',return_value=False),              patch.object(service,'maybe_speak'),              patch.object(service,'reply',return_value={'answer':'Контрольный ответ'}) as reply:
            result=service._utterance(self.db,{'context_id':'voice-selected'})
            self.assertEqual(reply.call_args.kwargs['context_id'],'voice-selected')
            self.assertEqual(result['context_id'],'voice-selected')

    def test_revoked_session_never_writes_frame_file(self):
        result,binding=self.start()
        coursebook.revoke_rights(self.db,self.rights,{'expected_version':1},str(uuid.uuid4()),'human')
        with patch.object(capture,'_lesson_binding',binding):
            with self.assertRaises(OSError):
                capture.save_frame(self.db,capture.png_frame('Своё окно'))
        from uchenik.paths import data_dir
        self.assertFalse((data_dir()/'captures').exists())

    def test_numbered_non_card_method_enters_existing_skill_catalog(self):
        from uchenik.kb.articles import refresh
        from uchenik.kb.skills import list_competencies
        body = '''Метод: выбор режима охлаждения.
1. Измерить начальную температуру.
2. Сравнить её с порогом из условия.
3. Выбрать разрешённый режим.
Критерий: результат содержит исходное измерение и выбранный режим.'''
        store.add_document(self.db,'controlled-method.txt','Режим охлаждения',body)
        self.db.commit()
        refresh(self.db)
        skills=list_competencies(self.db,'',20,0)['competencies']
        self.assertEqual(len(skills),1)
        row=self.db.execute('SELECT * FROM kb_competencies').fetchone()
        self.assertEqual(len(json.loads(row['steps_json'])),3)
        self.assertFalse(row['card_method'])
        self.assertNotEqual(row['status'],'verified')

    def test_model_wait_does_not_lock_shared_sqlite_writer(self):
        def complete(*args,**kwargs):
            other=store.connect()
            try:
                other.execute('BEGIN IMMEDIATE')
                other.rollback()
            finally:
                other.close()
            return 'Контрольный ответ'
        with patch.object(dialogue,'require_model_start'),              patch.object(dialogue,'load_provider_route',return_value={'base_url':'https://example.test','model':'fixture'}),              patch.object(dialogue,'openai_complete',side_effect=complete):
            result=dialogue.reply(self.db,'Контрольный вопрос',context_id='writer-check')
            self.assertEqual(result['status'],'completed')

    def test_legacy_consent_cannot_authorize_multi_chunk_summary(self):
        from uchenik import model_policy
        settings = {'base_url': 'https://example.test/v1', 'model': 'fixture'}
        from uchenik.settings import save_settings
        save_settings(base_url=settings['base_url'], model=settings['model'])
        preview = model_policy.prepare({'reserve_usd': '0.1', 'max_calls': 5, 'hours': 1,
                                        'lesson_summary': True, 'vision': True})
        model_policy.confirm({'preview_id': preview['preview_id'], 'digest': preview['digest'],
                              'accept_estimated_not_supplier_cap': True})
        for remove_version in (False, True):
            if remove_version:
                with model_policy._db() as connection:
                    row = connection.execute("SELECT config FROM consent WHERE state='active'").fetchone()
                    config = json.loads(row['config'])
                    config.pop('lesson_processing_version')
                    connection.execute("UPDATE consent SET config=? WHERE state='active'", (json.dumps(config),))
            self.assertTrue(model_policy.status()['model_starts_allowed'])
            self.assertFalse(model_policy.status()['lesson_summary_allowed'])
            with self.assertRaises(model_policy.ModelStartDenied):
                model_policy.reserve('dialogue.openai_complete', settings['base_url'], settings['model'],
                                     [{'role': 'user', 'content': 'fixture'}], purpose='lesson_summary')
        self.assertEqual(model_policy.status()['remaining_calls'], 5)

    def test_new_chunk_consent_still_obeys_total_request_cap(self):
        from uchenik import model_policy
        from types import SimpleNamespace
        settings = {'base_url': 'https://example.test/v1', 'model': 'fixture'}
        from uchenik.settings import save_settings
        save_settings(base_url=settings['base_url'], model=settings['model'])
        preview = model_policy.prepare({'reserve_usd': '0.1', 'max_calls': 2, 'hours': 1,
                                        'lesson_summary': True, 'lesson_processing_version': 2})
        model_policy.confirm({'preview_id': preview['preview_id'], 'digest': preview['digest'],
                              'accept_estimated_not_supplier_cap': True})
        self.assertTrue(model_policy.status()['lesson_summary_allowed'])
        for _ in range(2):
            operation = model_policy.reserve('dialogue.openai_complete', settings['base_url'], settings['model'],
                                              [{'role': 'user', 'content': 'fixture'}], purpose='lesson_summary')
            model_policy.receipt(operation['id'], SimpleNamespace(usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2)))
        with self.assertRaises(model_policy.ModelStartDenied):
            model_policy.reserve('dialogue.openai_complete', settings['base_url'], settings['model'],
                                 [{'role': 'user', 'content': 'fixture'}], purpose='lesson_summary')
        self.assertEqual(model_policy.status()['remaining_calls'], 0)

    def test_saved_selection_retains_session_rights(self):
        from uchenik.voice import service
        result,binding=self.start()
        saved=service.handle_save(self.db,{'message':'вот это сохрани','selection':'Правило из учебного занятия',
                                         'context_id':result['context_id']})
        row=self.db.execute('SELECT candidates FROM voice_knowledge WHERE id=?',(saved['saved_id'],)).fetchone()
        self.assertIn('session:'+result['session_id'],row['candidates'])
        coursebook.revoke_rights(self.db,self.rights,{'expected_version':1},str(uuid.uuid4()),'human')
        from uchenik.voice.audio import VoiceError
        with self.assertRaises(VoiceError):
            service.handle_save(self.db,{'message':'вот это сохрани','selection':'Снова правило','context_id':result['context_id']})
