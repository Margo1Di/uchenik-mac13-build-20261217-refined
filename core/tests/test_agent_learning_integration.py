"""Связка занятия и SDK-инструментов на обезличенных данных, без внешней модели."""
from contextlib import ExitStack
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
import uuid
from unittest.mock import patch

from uchenik import coursebook, model_policy, capture
from uchenik.agent_tools import LearningTools
from uchenik.agent_runtime import _native, _policy_envelope, _CANCEL
from uchenik.lifecycle import append_event
from uchenik.settings import save_settings, load_provider_route
from uchenik.store import connect, add_document


class AgentLearningIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-agent-integration-')
        self.stack = ExitStack()
        self.stack.enter_context(patch.dict(os.environ, UCHENIK_HOME=self.temp.name, UCHENIK_VAULT='memory'))
        self.stack.enter_context(patch.object(socket.socket, 'connect', side_effect=AssertionError('EXTERNAL_NETWORK_FORBIDDEN')))
        _CANCEL.clear()
        save_settings(provider='anthropic', model='claude-opus-5-5', credential_service='synthetic-only', credential_account='api_key')
        self.budget(vision=False)
        self.db = connect()
        self.origin = 'https://school.example/course'
        self.source = coursebook.create_source(self.db, {'type':'meeting', 'origin':self.origin}, str(uuid.uuid4()), 'human')['data']['id']
        self.rights = coursebook.grant_rights(self.db, {'source_scope':{'origin':self.origin},
            'effects':['read','capture','retain','infer','external_model','derived'], 'purpose':'Обезличенный тест',
            'evidence_refs':['synthetic-consent']}, str(uuid.uuid4()), 'human')['data']['id']
        self.session = str(uuid.uuid4())
        self.binding = {'session_id':self.session, 'context_id':self.session, 'source_id':self.source,
            'lesson_id':'synthetic-lesson', 'origin':self.origin, 'rights_id':self.rights, 'title':'Тестовое занятие'}
        append_event(self.db, 'lesson.session:' + self.session, 'lesson.bound', self.binding)
        self.scope = 'session:' + self.session
        add_document(self.db, self.scope, 'Учебный текст', 'Сначала прочитай задачу. Затем проверь источник. Не выдумывай источник.')
        self.db.commit()
        self.document = self.db.execute('SELECT id FROM documents').fetchone()['id']
        self.tools = LearningTools(self.db, [self.scope], context_id=self.session)

    def budget(self, *, vision):
        preview = model_policy.prepare({'currency':'supplier_managed', 'max_calls':24, 'hours':1,
            'max_output_tokens':4096, 'local_materials':True, 'vision':vision,
            'lesson_summary':True, 'lesson_processing_version':2})
        model_policy.confirm({'preview_id':preview['preview_id'],'digest':preview['digest'], 'accept_supplier_managed_costs':True})

    def tearDown(self):
        self.db.close()
        self.stack.close()
        self.temp.cleanup()

    def event(self, kind, body, *, foreign=False):
        stream = ('capture.session:' if kind.startswith('capture.') else 'lesson.session:') + ('foreign-session' if foreign else self.session)
        append_event(self.db, stream, kind, body)
        return self.db.execute('SELECT MAX(id) AS id FROM schema_events').fetchone()['id']

    def save(self):
        self.tools.read_material(self.document, 0)
        return json.loads(self.tools.save_method(self.document, 'Проверка источника', 'Для фактического ответа',
            'Не доказывает истинность источника', 'Вопрос и материал',
            ['Прочитать задачу', 'Проверить источник и не выдумывать недостающее'],
            ['У каждого факта указан источник'], 'Новый пример: применить к вымышленному отчёту.'))

    def test_sdk_schema_contains_existing_and_lesson_tools(self):
        names = {tool.to_dict()['name'] for tool in self.tools.sdk_tools()}
        self.assertEqual(names, {'search_materials','read_material','verify_quote','save_method','save_result',
                                'read_lesson','read_lesson_frame','read_methods','transfer_method',
                                'prepare_practice','read_practice_task','read_schedule','read_lesson_page','verify_lesson_quote',
                                'save_lesson_moment','inspect_materials'})

    def test_lesson_pagination_does_not_leak_foreign_session(self):
        for n in range(23): self.event('lesson.audio.segment', {'text':'Речь ' + str(n), 'start_seconds':n, 'end_seconds':n+1})
        self.event('lesson.audio.segment', {'text':'ЧУЖОЙ_МАРКЕР'}, foreign=True)
        first = json.loads(self.tools.read_lesson(0))
        self.assertEqual(len(first['events']), 20)
        second = json.loads(self.tools.read_lesson(first['next_after_id']))
        self.assertEqual(len(second['events']), 3)
        self.assertIsNone(second['next_after_id'])
        self.assertNotIn('ЧУЖОЙ_МАРКЕР', json.dumps([first,second],ensure_ascii=False))
        self.assertFalse(first['coverage_proven'])
        self.assertFalse(first['image_sent'])

    def test_repeated_material_and_overlapping_ranges_are_not_resent(self):
        first = json.loads(self.tools.read_material(self.document, 0))
        second = json.loads(self.tools.read_material(self.document, 0))
        self.assertIn('text', first)
        self.assertTrue(second['already_in_context'])
        self.assertNotIn('text', second)
        overlap = json.loads(self.tools.read_material(self.document, 5))
        self.assertNotIn('text', overlap)
        self.assertTrue(overlap['full_read'])

    def test_identical_documents_share_text_but_preserve_each_origin(self):
        body = json.loads(self.tools.read_material(self.document, 0))['text']
        add_document(self.db, self.scope, 'Вторая копия', body)
        self.db.commit()
        identity = self.db.execute('SELECT max(id) FROM documents').fetchone()[0]
        result = json.loads(self.tools.read_material(identity, 0))
        self.assertTrue(result['already_in_context'])
        self.assertTrue(result['full_read'])
        self.assertEqual(result['document_id'], identity)
        self.assertTrue(self._method_call()['saved'])

    def test_search_returns_pointers_not_repeated_snippets(self):
        result = json.loads(self.tools.search_materials('источник'))
        self.assertTrue(result['hits'])
        self.assertNotIn('snippet', result['hits'][0])
        self.assertEqual(result['hits'][0]['document_id'], self.document)

    def test_repeated_lesson_events_keep_references_not_data(self):
        identity = self.event('lesson.audio.segment', {'text':'Уникальная речь', 'start_seconds':0})
        first = json.loads(self.tools.read_lesson(0))
        second = json.loads(self.tools.read_lesson(0))
        self.assertEqual(first['events'][0]['data']['text'], 'Уникальная речь')
        self.assertEqual(second['events'][0]['id'], identity)
        self.assertTrue(second['events'][0]['already_in_context'])
        self.assertNotIn('data', second['events'][0])

    def test_same_frame_bytes_under_other_name_are_not_resent(self):
        self.budget(vision=True)
        identity, path = self.frame()
        self.tools.read_lesson(0)
        self.assertEqual(len(self.tools.read_lesson_frame(identity)), 2)
        name = 'urok-second-name.png'
        (path.parent / name).write_bytes(path.read_bytes())
        other = self.event('capture.frame', {'frame':{'name':name,
            'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'bytes':path.stat().st_size}})
        self.tools.read_lesson(identity)
        result = self.tools.read_lesson_frame(other)
        self.assertEqual([p['type'] for p in result], ['text'])
        self.assertTrue(json.loads(result[0]['text'])['already_in_context'])

    def test_agent_initial_context_has_pointers_without_repeated_text_or_asr(self):
        from uchenik.dialogue import reply
        marker = 'НЕПОВТОРЯТЬ_РАСШИФРОВКУ'
        def agent(db, messages, route, **kwargs):
            payload = json.dumps(messages,ensure_ascii=False)
            self.assertNotIn(marker,payload)
            self.assertNotIn('Не выдумывай источник',payload)
            self.assertIn('read_lesson',payload)
            self.assertIn('read_material',payload)
            self.assertTrue(any(r.get('document_id') == self.document for r in kwargs['initial_refs']))
            return 'Ответ по указателям',[]
        with patch('uchenik.agent_runtime.enabled',return_value=True), \
             patch('uchenik.agent_runtime.run',side_effect=agent), \
             patch('uchenik.loopback.lesson_binding',return_value=self.binding), \
             patch('uchenik.loopback.segments',return_value=[{'session_id':self.session,'text':marker}]):
            result = reply(self.db,'источник',context_id=self.session)
        self.assertEqual(result['status'],'completed')

    def test_nonagent_initial_context_keeps_snippets_and_recent_asr(self):
        from uchenik.dialogue import reply
        marker = 'РЕЧЬ_БЕЗ_АГЕНТНЫХ_ИНСТРУМЕНТОВ'
        def complete(base,key,model,messages,**kwargs):
            payload = json.dumps(messages,ensure_ascii=False)
            self.assertIn(marker,payload)
            self.assertIn('Не выдумывай источник',payload)
            return 'Ответ по фрагментам'
        with patch('uchenik.agent_runtime.enabled',return_value=False), \
             patch('uchenik.dialogue.openai_complete',side_effect=complete), \
             patch('uchenik.loopback.lesson_binding',return_value=self.binding), \
             patch('uchenik.loopback.segments',return_value=[{'session_id':self.session,'text':marker}]):
            result = reply(self.db,'источник',context_id=self.session)
        self.assertEqual(result['status'],'completed')

    def test_sdk_runner_autoreads_before_second_save_without_external_calls(self):
        from anthropic.types.beta import BetaMessage
        from types import SimpleNamespace
        from uchenik.agent_runtime import run
        calls = []
        fields = {'document_id':self.document,'title':'Метод','when':'Когда','limitations':'Ограничения',
            'inputs':'Вход','steps':['Проверить источник'],'criteria':['Есть источник'],'example':'Отдельный пример'}
        def create(**kwargs):
            calls.append(json.loads(json.dumps(kwargs,ensure_ascii=False)))
            n = len(calls)
            if n == 2:
                payload = json.dumps(kwargs,ensure_ascii=False)
                self.assertIn('context_read_required',payload)
                self.assertIn('Не выдумывай источник',payload)
                self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0],1)
            if n < 3:
                content = [{'type':'tool_use','id':'tool_'+str(n),'name':'save_method','input':fields}]
            else:
                content = [{'type':'text','text':'Кандидат сохранён; освоение не проверено.'}]
            message = BetaMessage.model_validate({'id':'msg_'+str(n),'type':'message','role':'assistant',
                'model':'claude-opus-5-5','content':content,'stop_reason':'tool_use' if n<3 else 'end_turn',
                'stop_sequence':None,'usage':{'input_tokens':100,'output_tokens':100}})
            message._request_id = 'synthetic'
            message._workspace_id = None
            return message
        class FakeClient:
            def __init__(self,**kwargs):
                self.beta = SimpleNamespace(messages=SimpleNamespace(create=create))
            def __enter__(self): return self
            def __exit__(self,*args): pass
        with patch('anthropic.Anthropic',FakeClient), \
             patch('uchenik.agent_runtime.enabled',return_value=True), \
             patch('uchenik.settings.read_provider_key',return_value='synthetic-not-a-key'):
            answer, refs = run(self.db,[{'role':'user','content':'Сохрани метод'}],load_provider_route(),
                sources=[self.scope],context_id=self.session)
        self.assertEqual(len(calls),3)
        self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0],2)
        self.assertIn('Кандидат сохранён',answer)
        self.assertEqual(json.dumps(calls[-1],ensure_ascii=False).count('Не выдумывай источник'),1)

    def test_no_lesson_or_wrong_scope_is_denied(self):
        for tool in (LearningTools(self.db, [self.scope]), LearningTools(self.db, ['foreign'], context_id=self.session)):
            with self.assertRaises(ValueError): tool.read_lesson(0)

    def test_tampered_event_blocks_later_dispatch(self):
        identity = self.event('lesson.audio.segment', {'text':'Исходный текст'})
        self.tools.read_lesson(0)
        self.db.execute('UPDATE schema_events SET body=? WHERE id=?', ('{"text":"подмена"}',identity))
        self.db.commit()
        with self.assertRaises(ValueError): self.tools.authorize()

    def test_revocation_blocks_lesson_and_saved_method(self):
        result = self.save()
        self.assertEqual(result['indexing'], 'completed')
        coursebook.revoke_rights(self.db, self.rights, {'expected_version':1}, str(uuid.uuid4()), 'human')
        with self.assertRaises(ValueError): self.tools.read_lesson(0)
        with self.assertRaises(ValueError): self.tools.read_methods(result['document_id'])

    def test_saved_method_reaches_existing_skills_with_all_fields(self):
        result = self.save()
        self.assertTrue(result['saved'])
        self.assertFalse(result['mastery_proven'])
        self.assertEqual(len(result['methods']), 1)
        method = result['methods'][0]
        self.assertEqual(method['steps'], ['Прочитать задачу', 'Проверить источник и не выдумывать недостающее'])
        self.assertIn('Для фактического ответа', '\n'.join(method['conditions']))
        self.assertIn('Не доказывает истинность источника', '\n'.join(method['limitations']))
        self.assertFalse(method['verified'])
        self.assertNotEqual(method['status'],'verified')
        replay = self.save()
        self.assertEqual(replay['document_id'], result['document_id'])
        self.assertEqual(len(replay['methods']),1)

    def _method_call(self):
        return json.loads(self.tools.save_method(self.document, 'Метод', 'Когда', 'Ограничения',
            'Вход', ['Шаг 1','Шаг 2'], ['Критерий'], 'Пример'))

    def test_unread_method_returns_text_before_saving(self):
        result = self._method_call()
        self.assertFalse(result['saved'])
        self.assertEqual(result['status'], 'context_read_required')
        self.assertIn('Не выдумывай источник', result['materials'][0]['text'])
        self.assertFalse(result['more_context_pending'])
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0],1)
        self.assertFalse(self.tools.saved)
        self.assertTrue(self._method_call()['saved'])

    def test_method_autoread_includes_initial_context_and_preserves_origins(self):
        add_document(self.db, self.scope, 'Дополнительный кадр', 'Схема: сначала проверь данные.')
        self.db.commit()
        extra = self.db.execute('SELECT * FROM documents ORDER BY id DESC LIMIT 1').fetchone()
        self.tools.refs.append({'document_id':extra['id'],'sha256':extra['sha256'],'source':extra['source'],'title':extra['title']})
        self.tools.read_material(self.document, 0)
        result = self._method_call()
        self.assertEqual([p['document_id'] for p in result['materials']], [extra['id']])
        saved = self._method_call()
        self.assertTrue(saved['saved'])
        receipt = self.db.execute("SELECT body FROM schema_events WHERE stream=? AND kind='agent.derived.saved'",
                                  ('agent.derived:' + str(saved['document_id']),)).fetchone()
        self.assertIn(extra['sha256'], receipt['body'])

    def test_method_autoread_limits_chunks_and_fills_only_missing_ranges(self):
        body = ''.join(f'{i:08x}|' for i in range(5000))[:41000]
        digest = hashlib.sha256(body.encode()).hexdigest()
        self.db.execute('UPDATE documents SET body=?,sha256=? WHERE id=?', (body,digest,self.document))
        self.db.commit()
        self.tools.read_material(self.document, 5000)
        self.tools.read_material(self.document, 22000)
        supplied = []
        for _ in range(5):
            result = self._method_call()
            if result['saved']:
                break
            parts = result['materials']
            self.assertLessEqual(sum(len(p['text']) for p in parts), 12000)
            for part in parts:
                self.assertEqual(part['text'], body[part['start']:part['end']])
                supplied.append((part['start'],part['end']))
        else:
            self.fail('Дочитывание не завершилось')
        self.assertEqual(supplied, [(0,5000),(17000,22000),(34000,36000),(36000,41000)])
        self.assertTrue(self.tools._full(self.document,len(body)))

    def test_method_autoread_denies_foreign_or_changed_context_before_reading(self):
        add_document(self.db, 'foreign', 'Чужой', 'ЧУЖОЙ_МАРКЕР')
        self.db.commit()
        foreign = self.db.execute('SELECT * FROM documents ORDER BY id DESC LIMIT 1').fetchone()
        self.tools.refs.append({'document_id':foreign['id'],'sha256':foreign['sha256'],'source':foreign['source'],'title':foreign['title']})
        with self.assertRaises(ValueError):
            self._method_call()
        self.assertFalse(self.tools.reads)
        self.tools.refs.clear()
        self.tools.refs.append({'document_id':self.document,'sha256':'changed'})
        with self.assertRaises(ValueError):
            self._method_call()
        self.assertFalse(self.tools.reads)

    def test_method_autoread_denies_revoked_empty_cancelled_or_invalid(self):
        with self.assertRaises(ValueError):
            self.tools.save_method(self.document, '', 'Когда', 'Ограничения', 'Вход', ['Шаг'], ['Критерий'], 'Пример')
        self.assertFalse(self.tools.reads)
        _CANCEL.set()
        with self.assertRaises(Exception):
            self._method_call()
        _CANCEL.clear()
        self.db.execute('UPDATE documents SET body=?,sha256=? WHERE id=?', ('',hashlib.sha256(b'').hexdigest(),self.document))
        self.db.commit()
        self.tools = LearningTools(self.db, [self.scope], context_id=self.session)
        with self.assertRaisesRegex(ValueError,'Пустой'):
            self._method_call()
        self.assertFalse(self.tools.reads)
        coursebook.revoke_rights(self.db, self.rights, {'expected_version':1}, str(uuid.uuid4()), 'human')
        with self.assertRaises(ValueError):
            self._method_call()

    def test_method_autoread_restores_ranges_if_final_authorization_fails(self):
        with patch.object(self.tools, 'authorize', side_effect=[None, ValueError('Отозвано')]):
            with self.assertRaises(ValueError):
                self._method_call()
        self.assertFalse(self.tools.reads)
        self.assertFalse(self.tools.trace)
        self.assertFalse(self.db.in_transaction)

    def test_method_autoread_same_contract_for_connected_functions(self):
        from uchenik.agent_connections import function_models
        fn, arguments, _ = function_models(self.tools)['save_method']
        data = arguments.model_validate({'document_id':self.document,'title':'Метод','when':'Когда',
            'limitations':'Ограничения','inputs':'Вход','steps':['Шаг'],'criteria':['Критерий'],'example':'Пример'})
        self.assertFalse(json.loads(fn(**data.model_dump()))['saved'])
        self.assertTrue(json.loads(fn(**data.model_dump()))['saved'])

    def test_method_autoread_cannot_start_model_with_revoked_budget(self):
        result = self._method_call()
        self.assertFalse(result['saved'])
        model_policy.revoke()
        with self.assertRaises(model_policy.ModelStartDenied):
            model_policy.require_model_start('dialogue.openai_complete')
        self.assertFalse(self.tools.saved)
        self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0],1)

    def test_material_inspection_requires_full_read(self):
        with self.assertRaises(ValueError):
            self.tools.inspect_materials([self.document])

    def test_material_inspection_short_text_is_not_false_acceptance(self):
        self.tools.read_material(self.document, 0)
        before = self.db.execute('SELECT count(*) FROM documents').fetchone()[0]
        result = json.loads(self.tools.inspect_materials([self.document]))
        self.assertIn('short_text_needs_review', result['materials'][0]['warnings'])
        self.assertFalse(result['content_quality_proven'])
        self.assertFalse(result['coverage_proven'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0], before)

    def test_material_inspection_detects_repeated_html_shell_not_script_text(self):
        body = '<!doctype html><HTML><head><SCRIPT>' + 'x' * 700 + '</SCRIPT></head><body>Вход</body></HTML>'
        for source in ('first.html', 'second.html'):
            add_document(self.db, source, 'Оболочка', body)
        self.db.commit()
        ids = [row['id'] for row in self.db.execute("SELECT id FROM documents WHERE source IN ('first.html','second.html')")]
        tools = LearningTools(self.db)
        for identity in ids:
            tools.read_material(identity, 0)
        result = json.loads(tools.inspect_materials(ids))
        for item in result['materials']:
            self.assertEqual(item['visible_chars'], 4)
            self.assertTrue(item['html_detected'])
            self.assertIn('identical_html_across_sources', item['warnings'])
            self.assertEqual(len(item['same_html_document_ids']), 1)

    def test_material_inspection_does_not_reject_same_pdf_from_different_links(self):
        for source in ('first.pdf', 'second.pdf'):
            add_document(self.db, source, 'Раздаточный материал', 'Применимое правило. ' * 40)
        self.db.commit()
        ids = [row['id'] for row in self.db.execute("SELECT id FROM documents WHERE source IN ('first.pdf','second.pdf')")]
        tools = LearningTools(self.db)
        for identity in ids:
            tools.read_material(identity, 0)
        result = json.loads(tools.inspect_materials(ids))
        self.assertTrue(all(not item['warnings'] for item in result['materials']))
        self.assertFalse(result['content_quality_proven'])

    def test_material_inspection_folder_listing_is_not_contents(self):
        add_document(self.db, 'example.papka.txt', 'Перечень файлов', 'Обезличенная опись. ' * 40)
        self.db.commit()
        identity = self.db.execute("SELECT id FROM documents WHERE source='example.papka.txt'").fetchone()['id']
        tools = LearningTools(self.db)
        tools.read_material(identity, 0)
        result = json.loads(tools.inspect_materials([identity]))
        self.assertIn('folder_listing_is_not_material_content', result['materials'][0]['warnings'])
        with self.assertRaises(ValueError):
            self.tools.inspect_materials([identity])

    def test_material_inspection_rechecks_revoked_permission(self):
        self.tools.read_material(self.document, 0)
        coursebook.revoke_rights(self.db, self.rights, {'expected_version':1}, str(uuid.uuid4()), 'human')
        with self.assertRaises(ValueError):
            self.tools.inspect_materials([self.document])

    def frame(self):
        data = capture.png_frame('Синтетическое окно')
        name = 'urok-synthetic-frame.png'
        folder = Path(self.temp.name) / 'captures'
        folder.mkdir(exist_ok=True)
        (folder/name).write_bytes(data)
        return self.event('capture.frame', {'frame':{'name':name,'sha256':hashlib.sha256(data).hexdigest(),'bytes':len(data)},
                                          'captured_utc':'2026-01-01T00:00:00+00:00'}), folder/name

    def test_frame_requires_vision_and_its_own_read_event(self):
        identity, _ = self.frame()
        self.tools.read_lesson(0)
        with self.assertRaises(model_policy.ModelStartDenied): self.tools.read_lesson_frame(identity)
        self.budget(vision=True)
        other = LearningTools(self.db,[self.scope],context_id=self.session)
        with self.assertRaises(ValueError): other.read_lesson_frame(identity)
        result = self.tools.read_lesson_frame(identity)
        self.assertEqual([part['type'] for part in result],['text','image'])
        self.assertFalse(json.loads(result[0]['text'])['audio_sent'])

    def test_inline_frame_is_seen_by_financial_vision_guard(self):
        self.budget(vision=True)
        identity, _ = self.frame()
        self.tools.read_lesson(0)
        result = self.tools.read_lesson_frame(identity)
        payload = _native({'model':'claude-opus-5-5','messages':[{'role':'user','content':[
            {'type':'tool_result','tool_use_id':'tool_synthetic','content':result}]}]})
        envelope = _policy_envelope(payload)
        self.assertEqual(envelope[0]['content'][1]['type'], 'image_url')
        self.budget(vision=False)
        with self.assertRaises(model_policy.ModelStartDenied):
            model_policy.validate_request(load_provider_route(), envelope, purpose='dialogue')

    def test_tampered_frame_is_not_sent(self):
        self.budget(vision=True)
        identity, path = self.frame()
        self.tools.read_lesson(0)
        self.tools.read_lesson_frame(identity)
        path.write_bytes(b'not a frame')
        with self.assertRaises(ValueError): self.tools.authorize()

    def test_synthesis_keeps_both_sources_and_revocation_hides_result(self):
        from uchenik.store import search, list_turns, add_turn
        other_origin = 'https://second.example/course'
        other_rights = coursebook.grant_rights(self.db, {'source_scope':{'origin':other_origin},
            'effects':['read','retain','infer','external_model','derived'], 'purpose':'Второй тестовый источник',
            'evidence_refs':['synthetic-consent']},str(uuid.uuid4()),'human')['data']['id']
        other_source = 'course:' + other_rights + ':' + other_origin + '/lesson/1'
        add_document(self.db,other_source,'Второй материал','Уточнение: для неполной задачи сначала нужен вопрос человеку.')
        self.db.commit()
        second = self.db.execute('SELECT id FROM documents WHERE source=?',(other_source,)).fetchone()['id']
        self.tools.sources.append(other_source)
        self.tools.read_material(second,0)
        result = self.save()
        self.assertEqual(len(result['methods']),1)
        from uchenik.coursebook import document_origins,document_allowed
        origins = document_origins(self.db,result['document_id'])
        self.assertTrue({self.scope,other_source} <= {ref['source'] for ref in origins})
        self.assertTrue(document_allowed(self.db,result['document_id']))
        add_turn(self.db,'uchenik','Составной ответ',True,context_id='synthetic',source_refs=[{
            'document_id':result['document_id'],'source':self.scope,'sha256':result['sha256']}])
        self.db.commit()
        coursebook.revoke_rights(self.db,other_rights,{'expected_version':1},str(uuid.uuid4()),'human')
        self.assertFalse(document_allowed(self.db,result['document_id']))
        self.assertFalse(any(hit['document_id']==result['document_id'] for hit in search(self.db,'Проверка источника')))
        self.assertTrue(list_turns(self.db,context_id='synthetic')[0]['source_blocked'])
        from uchenik.kb.skills import read_competency
        from uchenik.kb.errors import KbError
        with self.assertRaises(KbError): read_competency(self.db,result['methods'][0]['id'])

    def test_finishing_lesson_uses_json_pipeline_and_resumes_without_repeat(self):
        from types import SimpleNamespace
        from uchenik import program, agent_runtime
        agent_runtime.configure({'enabled': True})
        transcript = 'Сначала прочитай задачу. Затем проверь источник.'
        response = SimpleNamespace(id='msg_local', type='message', role='assistant', model=load_provider_route()['model'],
            stop_reason='end_turn', content=[SimpleNamespace(type='text', text=json.dumps({
                'summary': 'Смысл занятия: проверка происхождения.', 'priority_marks': [], 'methods': []}))])
        with patch.object(agent_runtime.PolicyClient, 'create', return_value=response) as create, \
             patch.object(agent_runtime, 'run', side_effect=AssertionError('FREE_RUNNER_FORBIDDEN')):
            result = program._summarize(transcript, binding=self.binding)
            self.assertEqual(result['engine'], 'lesson-json-pipeline')
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(create.call_args.kwargs['tools'], [])
            replay = program._summarize(transcript, binding=self.binding)
            self.assertTrue(replay['resumed_without_model'])
            self.assertFalse(replay['model_called'])
            self.assertEqual(create.call_count, 1)
        coursebook.revoke_rights(self.db, self.rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
        with patch.object(agent_runtime.PolicyClient, 'create', side_effect=AssertionError('REVOKED_SOURCE')):
            denied = program._summarize(transcript, binding=self.binding)
            self.assertNotIn('Смысл занятия', denied.get('text', ''))

    def test_finishing_unknown_agent_attempt_is_not_repeated(self):
        from uchenik import program, agent_runtime
        from uchenik.provider_errors import ProviderError
        agent_runtime.configure({'enabled': True})
        failure = ProviderError(503, 'MODEL_OUTCOME_UNKNOWN', 'Синтетическая неизвестность')
        failure.dispatched = True
        original_status = model_policy.status
        calls = []
        def create(**kwargs):
            calls.append(kwargs)
            raise failure
        def status():
            return {**original_status(), 'unknown_requests': len(calls)}
        with patch.object(agent_runtime.PolicyClient, 'create', side_effect=create), \
             patch.object(model_policy, 'status', side_effect=status):
            first = program._summarize('Исходный текст', binding=self.binding)
            second = program._summarize('Исходный текст', binding=self.binding)
            self.assertEqual(first['status'], 'failed')
            self.assertTrue(first['model_called'])
            self.assertEqual(second['status'], 'blocked')
            self.assertFalse(second['model_called'])
            self.assertEqual(len(calls), 1)

    def test_practice_preparation_uses_existing_queue_without_human_confirmation(self):
        from uchenik import mcp_tasks
        self.stack.enter_context(patch.object(mcp_tasks,'start_query_worker'))
        self.stack.enter_context(patch.object(mcp_tasks,'_QUERY_HALT', __import__('threading').Event()))
        result=self.save()
        method_id=result['methods'][0]['id']
        key=str(uuid.uuid4())
        cards=[{'id':'synthetic-card','title':'Вопрос','source':'учебный текст','theses':['Тезис'],'type':'факт'}]
        submitted=json.loads(self.tools.prepare_practice(method_id,cards,key))
        replay=json.loads(self.tools.prepare_practice(method_id,cards,key))
        self.assertEqual(submitted['task_id'],replay['task_id'])
        self.assertFalse(submitted['model_called'])
        self.assertEqual(submitted['status'],'queued')
        task_id=submitted['task_id']
        before=self.db.execute('SELECT detail FROM tasks WHERE id=?',(task_id,)).fetchone()['detail']
        detail=json.loads(before)
        detail['result']={'confirmation':'synthetic-human-confirmation','nested':{'nonce':'synthetic-nonce'}}
        self.db.execute('UPDATE tasks SET detail=? WHERE id=?',(json.dumps(detail),task_id));self.db.commit()
        shown=self.tools.read_practice_task(task_id)
        self.assertNotIn('synthetic-human-confirmation',shown)
        self.assertNotIn('synthetic-nonce',shown)
        other=LearningTools(self.db,[self.scope],context_id='foreign')
        with self.assertRaises(ValueError):other.read_practice_task(task_id)
        transfer=json.loads(self.tools.transfer_method(method_id))
        self.assertFalse(transfer['installed_elsewhere'])

    def test_moment_saves_selected_meaning_and_nearby_context_not_just_answer(self):
        from uchenik.voice.service import handle_save
        first=self.event('lesson.audio.segment',{'text':'Предыдущая фраза преподавателя','start_seconds':0,'end_seconds':2})
        self.event('lesson.audio.segment',{'text':'Сейчас проверяем источник','start_seconds':2,'end_seconds':4})
        self.frame()
        result=handle_save(self.db,{'message':'вот это сохрани','selection':'Смысл: сначала проверять происхождение',
                                   'context_id':self.session})
        saved=self.db.execute('SELECT body,candidates FROM voice_knowledge WHERE id=?',(result['saved_id'],)).fetchone()
        self.assertIn('Смысл: сначала проверять происхождение',saved['body'])
        self.assertIn('Предыдущая фраза преподавателя',saved['body'])
        self.assertIn('Сейчас проверяем источник',saved['body'])
        self.assertIn('urok-synthetic-frame.png',saved['body'])
        self.assertIn('event_sha256',saved['body'])
        self.assertIn(str(first),saved['body'])
        self.assertFalse(result.get('model_called'))

    def test_compound_method_cannot_escape_narrowed_context(self):
        add_document(self.db,'test:second','Второй материал','Второй источник для синтеза')
        self.db.commit()
        second=self.db.execute("SELECT id FROM documents WHERE source='test:second'").fetchone()['id']
        self.tools.sources.append('test:second')
        self.tools.read_material(second,0)
        result=self.save()
        narrowed=LearningTools(self.db,[self.scope],context_id=self.session)
        with self.assertRaises(ValueError):narrowed.read_material(result['document_id'],0)

    def test_timed_quote_is_bound_to_read_segment_and_not_audio_verified(self):
        identity=self.event('lesson.audio.segment',{'text':'Сначала прочитай задачу, затем проверь источник.',
            'start_seconds':12,'end_seconds':16})
        foreign=self.event('lesson.audio.segment',{'text':'Чужая фраза'},foreign=True)
        self.tools.read_lesson(0)
        result=json.loads(self.tools.verify_lesson_quote(identity,'Сначала прочитай задачу затем проверь источник'))
        self.assertTrue(result['normalized_match'])
        self.assertFalse(result['exact_text_match'])
        self.assertFalse(result['audio_verified'])
        self.assertFalse(result['exact_word_time'])
        self.assertEqual(result['start_seconds'],12)
        with self.assertRaises(ValueError):self.tools.verify_lesson_quote(foreign,'Чужая фраза')

    def test_browser_tool_reads_only_unique_registered_active_lesson(self):
        from uchenik import browser
        url=self.origin+'/lesson/1'
        self.db.execute('INSERT INTO learning_lessons VALUES (?,?,?,?,?,?,?)',
            (self.binding['lesson_id'],self.origin,'Тестовый урок',url,'available','{}',0))
        self.db.commit()
        metadata={'url':url,'locked':False}
        class Page:
            def __init__(inner,*args):pass
            def evaluate(inner,script):
                return {'url':url,'text':'Текст страницы выбранного урока'} if script==browser._EXTRACT else metadata
            def close(inner):pass
        with patch.object(coursebook,'_ACTIVE_SESSION',self.binding), \
             patch.object(coursebook,'trusted_session',return_value=True), \
             patch.object(browser,'_page_list',return_value=[{'url':'https://foreign.example','webSocketDebuggerUrl':'foreign'},
                 {'url':url,'webSocketDebuggerUrl':'synthetic-target'}]),patch.object(browser,'Cdp',Page):
            result=json.loads(self.tools.read_lesson_page())
            self.assertTrue(result['saved'])
            events=json.loads(self.tools.read_lesson(0))['events']
            self.assertTrue(any(item['kind']=='lesson.page.segment' for item in events))
        with patch.object(coursebook,'_ACTIVE_SESSION',self.binding), \
             patch.object(coursebook,'trusted_session',return_value=True), \
             patch.object(browser,'_page_list',return_value=[{'url':url},{'url':url}]),patch.object(browser,'Cdp') as cdp:
            with self.assertRaises(ValueError):self.tools.read_lesson_page()
            cdp.assert_not_called()

    def test_interpreted_moment_is_idempotent_and_pins_original_events(self):
        identity=self.event('lesson.audio.segment',{'text':'Нельзя выдумывать источник','start_seconds':0,'end_seconds':2})
        self.tools.read_lesson(0)
        key=str(uuid.uuid4())
        first=json.loads(self.tools.save_lesson_moment('Смысл: уточнять отсутствующий источник',[identity],key))
        again=json.loads(self.tools.save_lesson_moment('Смысл: уточнять отсутствующий источник',[identity],key))
        self.assertEqual(first['document_id'],again['document_id'])
        self.assertTrue(again['replayed'])
        self.assertFalse(first['meaning_verified'])
        from uchenik.coursebook import document_allowed
        self.assertTrue(document_allowed(self.db,first['document_id']))
        with self.assertRaises(ValueError):
            self.tools.save_lesson_moment('Другой смысл',[identity],key)
        self.db.execute('UPDATE schema_events SET body=? WHERE id=?',('{"text":"Подмена"}',identity));self.db.commit()
        self.assertFalse(document_allowed(self.db,first['document_id']))

    def test_selected_early_frame_survives_nearest_context_limit(self):
        frame = self.event('capture.frame', {'frame': {'name': 'urok-selected.png',
            'sha256': 'a' * 64, 'bytes': 100}})
        speech = None
        for n in range(24):
            speech = self.event('lesson.audio.segment', {'text': 'Сегмент ' + str(n)})
        cursor = 0
        while True:
            page = json.loads(self.tools.read_lesson(cursor))
            if page['next_after_id'] is None:
                break
            cursor = page['next_after_id']
        result = json.loads(self.tools.save_lesson_moment('Смысл раннего кадра и поздней речи',
            [frame, speech], str(uuid.uuid4())))
        body = self.db.execute('SELECT body FROM documents WHERE id=?',
            (result['document_id'],)).fetchone()['body']
        snapshot = json.loads(body.split('\n\nКонтекст:\n', 1)[1])
        events = {item['event_id']: item for item in snapshot['events']}
        self.assertEqual(snapshot['selected_event_ids'], [frame, speech])
        self.assertTrue(snapshot['earlier_events_omitted'])
        self.assertEqual(len(events), 13)
        self.assertEqual(events[frame]['data']['frame']['name'], 'urok-selected.png')
        self.assertEqual(events[speech]['data']['text'], 'Сегмент 23')
        for identity in (frame, speech):
            raw = self.db.execute('SELECT body FROM schema_events WHERE id=?', (identity,)).fetchone()['body']
            self.assertEqual(events[identity]['event_sha256'], hashlib.sha256(raw.encode()).hexdigest())
        from uchenik.coursebook import document_origins
        self.assertTrue(any(ref.get('event_id') == frame for ref in document_origins(self.db, result['document_id'])))

    def test_selected_context_rejects_foreign_missing_duplicate_and_future_events(self):
        own = self.event('lesson.audio.segment', {'text': 'Свой сегмент'})
        foreign = self.event('lesson.audio.segment', {'text': 'ЧУЖОЙ_МАРКЕР'}, foreign=True)
        for selected, through in (([foreign], foreign), ([999999], 999999),
                                  ([own, own], own), ([foreign], own), ([True], foreign)):
            with self.subTest(selected=selected, through=through):
                with self.assertRaises(ValueError):
                    coursebook.moment_context(self.db, self.binding,
                        through_id=through, selected_event_ids=selected)

    def test_unselected_context_keeps_twelve_event_bound(self):
        for n in range(15):
            self.event('lesson.audio.segment', {'text': 'Обычный контекст ' + str(n)})
        snapshot = coursebook.moment_context(self.db, self.binding)
        self.assertEqual(len(snapshot['events']), 12)
        self.assertEqual(snapshot['selected_event_ids'], [])
        self.assertTrue(snapshot['earlier_events_omitted'])

    def test_url_image_is_rejected_before_dispatch(self):
        with self.assertRaises(ValueError):
            _native({'messages':[{'role':'user','content':[{'type':'image','source':{'type':'url','url':'https://example.test'}}]}]})


if __name__ == '__main__':
    unittest.main(verbosity=2)
