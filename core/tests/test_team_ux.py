"""Unit-only UI checks: Node VM + synthetic DOM/API, no browser, server or model."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import unittest
from html.parser import HTMLParser


ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "ui"


class TeamUXTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = (UI / "app.js").read_text(encoding="utf-8")
        cls.html = (UI / "index.html").read_text(encoding="utf-8")
        cls.node = shutil.which("node")

    def script_part(self, start, end):
        return self.app[self.app.index(start):self.app.index(end, self.app.index(start))]

    def run_js(self, source, assertions):
        if not self.node:
            self.skipTest("Node is not available; synthetic JS behavior not checked")
        harness = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const nodes = new Map();
function node(id) {
  if (!nodes.has(id)) {
    let markup = '', text = '';
    const n = {value:'', hidden:false, disabled:false, children:[],
      appendChild(child) { this.children.push(child); return child; }};
    Object.defineProperty(n, 'textContent', {get(){return text;},set(v){text=v;this.children=[];}});
    Object.defineProperty(n, 'innerHTML', {get(){return markup;},set(v){
      markup=v;
      if (id==='capture-source') {
        n.options=[...v.matchAll(/<option value="([^"]*)">/g)].map(m=>({value:m[1]}));
        n.value=n.options[0]?.value || '';
      }
    }});
    nodes.set(id,n);
  }
  return nodes.get(id);
}
const calls=[];
let responder=async()=>({});
const ctx=vm.createContext({document:{getElementById:node,createElement:()=>({textContent:''})},
  api:async(path,body)=>{calls.push({path,body});return responder(path,body);},
  postJson:async(path,body)=>{calls.push({path,body});return responder(path,body);},
  loadLessonSources:async()=>{},explain:e=>e.message,escapeHtml:s=>String(s),
  show:page=>{ctx.shown=page;},activeDialogueContext:'default',currentPage:'home'});
'''
        script = harness + "\nvm.runInContext(" + json.dumps(source, ensure_ascii=False) + ",ctx);\n" + "(async()=>{\n" + assertions + "\n})().catch(error=>{console.error(error);process.exitCode=1;});"
        result = subprocess.run([self.node, "-"], input=script, text=True, encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def capture_source(self):
        return self.script_part("let captureListVersion = 0;", "async function capture(body)")

    def practice_source(self):
        return self.script_part("function bindModelPractice(item, box)", "function practicePreview(data)")

    def test_course_status_is_visible_on_learning_page(self):
        self.run_js(self.script_part("function status(text)", 'document.getElementById("open-course")'), r'''
ctx.currentPage='learning';
ctx.status('Для чтения нужны права');
assert.equal(node('learning-status').textContent,'Для чтения нужны права');
assert.equal(node('home-status').textContent,'');
ctx.currentPage='home'; ctx.status('Материалы добавлены');
assert.equal(node('home-status').textContent,'Материалы добавлены');
''')
        self.assertIn('id="learning-status" role="status"', self.html)

    def test_capture_refresh_preserves_unapplied_selection(self):
        self.run_js(self.capture_source(), r'''
node('capture-source').value='lesson-window';
responder=async p=>p.endsWith('/sources')?{sources:[{id:'old-window',title:'Другое'},{id:'lesson-window',title:'Урок'}],selected:'old-window'}:{};
await ctx.loadCapture();
assert.equal(node('capture-source').value,'lesson-window');
assert.equal(calls.length,2); assert.ok(calls.every(c=>!c.body));
''')

    def test_capture_never_selects_first_window_implicitly(self):
        self.run_js(self.capture_source(), r'''
responder=async p=>p.endsWith('/sources')?{sources:[{id:'other',title:'Постороннее окно'}]}:{};
await ctx.loadCapture();
assert.equal(node('capture-source').value,'');
''')

    def test_capture_disappearance_does_not_fall_back_to_backend_window(self):
        self.run_js(self.capture_source(), r'''
node('capture-source').value='gone';
responder=async p=>p.endsWith('/sources')?{sources:[{id:'other',title:'Другое'}],selected:'other'}:{};
await ctx.loadCapture();
assert.equal(node('capture-source').value,'');
assert.match(node('capture-note').textContent,/Другое окно не выбрано/);
await ctx.loadCapture();
assert.equal(node('capture-source').value,''); // No fallback on the next refresh either.
''')

    def test_capture_empty_has_explicit_recovery_and_refresh_unlocks(self):
        self.run_js(self.capture_source(), r'''
responder=async()=>({});
const button=node('capture-refresh');
await button.onclick({currentTarget:button});
assert.equal(button.disabled,false);
assert.equal(node('capture-source').disabled,true);
assert.match(node('capture-note').textContent,/Открой занятие.*Обновить окна/);
''')
        self.assertIn('id="capture-refresh">Обновить окна</button>', self.html)

    def test_capture_failure_does_not_leave_stale_selectable_window(self):
        self.run_js(self.capture_source(), r'''
node('capture-source').value='stale';
responder=async()=>{throw new Error('Нет доступа');};
await ctx.loadCapture();
assert.equal(node('capture-source').value,'');
assert.equal(node('capture-source').disabled,true);
assert.match(node('capture-note').textContent,/Нет доступа.*Список не подтверждён/);
''')

    def test_capture_loading_and_old_response_cannot_overwrite_latest(self):
        self.run_js(self.capture_source(), r'''
const pending=[];
responder=p=>p.endsWith('/sources')?new Promise(resolve=>pending.push(resolve)):{};
const first=ctx.loadCapture(); await new Promise(setImmediate);
assert.match(node('capture-note').textContent,/Обновляю список/);
const second=ctx.loadCapture(); await new Promise(setImmediate);
pending[1]({sources:[{id:'new',title:'Новый'}],selected:'new'});
await second;
pending[0]({sources:[{id:'old',title:'Старый'}],selected:'old'});
await first;
assert.equal(node('capture-source').value,'new');
''')

    def test_capture_pause_failure_is_visible_without_legacy_status_node(self):
        self.run_js(self.script_part("async function capture(body)", "const captureOnce"), r'''
const getNode=ctx.document.getElementById;
ctx.document.getElementById=id=>id==='capture-status'?null:getNode(id);
responder=async()=>{throw new Error('Пауза не подтверждена');};
await ctx.capture({pause:true}).catch(()=>{});
assert.equal(node('capture-note').textContent,'Пауза не подтверждена');
''')

    def test_practice_blocked_does_not_destroy_task_and_opens_exact_context(self):
        self.run_js(self.practice_source(), r'''
ctx.bindModelPractice({id:'method',title:'Пример'},node('practice-box'));
node('model-practice-task').value='Моя исходная задача';
responder=async p=>p==='/v1/contexts'?{context_id:'practice-scope'}:{status:'blocked',model_called:false,answer:'Нужно разрешение'};
await node('model-practice-generate').onclick();
assert.equal(node('model-practice-task').value,'Моя исходная задача');
assert.match(node('model-practice-output').textContent,/Нужно разрешение/);
assert.equal(node('model-practice-conversation').hidden,false);
const count=calls.length;
node('model-practice-conversation').onclick();
assert.equal(ctx.activeDialogueContext,'practice-scope'); assert.equal(ctx.shown,'chat');
assert.equal(calls.length,count); // Navigation doesn't make a model call.
''')

    def test_missing_context_blocks_model_dispatch(self):
        self.run_js(self.practice_source(), r'''
ctx.bindModelPractice({id:'method',title:'Пример'},node('practice-box'));
responder=async()=>({});
await node('model-practice-generate').onclick();
assert.equal(calls.length,1); assert.equal(calls[0].path,'/v1/contexts');
assert.match(node('model-practice-output').textContent,/Разговор практики не создан/);
''')

    def test_failed_save_is_not_presented_as_saved_and_expected_is_not_in_message(self):
        self.run_js(self.practice_source(), r'''
ctx.bindModelPractice({id:'method',title:'Пример'},node('practice-box'));
node('model-practice-task').value='Посчитай условие';
node('model-practice-expected').value='HIDDEN-EXPECTED-17';
responder=async p=>p==='/v1/contexts'?{context_id:'practice-scope'}:p==='/v1/practice/model'?{status:'completed',model_called:true,answer:'[{"id":"practice","result":"17"}]',evaluation:{passed:false}}:{status:'failed',saved_id:null};
await node('model-practice-apply').onclick();
assert.match(node('model-practice-output').textContent,/Ответ не совпал/);
assert.match(node('model-practice-output').children[0].textContent,/Отметка результата не подтверждена/);
const run=calls.find(c=>c.path==='/v1/practice/model');
assert.ok(!run.body.message.includes('HIDDEN-EXPECTED-17'));
assert.equal(run.body.cases[0].checks[0].value,'HIDDEN-EXPECTED-17');
assert.equal(node('model-practice-task').value,'Посчитай условие');
''')

    def test_saved_correction_is_scoped_and_next_apply_remains_explicit(self):
        self.run_js(self.practice_source(), r'''
ctx.bindModelPractice({id:'method',title:'Пример'},node('practice-box'));
node('model-practice-task').value='Задача';node('model-practice-expected').value='17';
responder=async(p,b)=>p==='/v1/contexts'?{context_id:'practice-scope'}:p==='/v1/practice/model'?{status:'completed',model_called:true,answer:'17',evaluation:{passed:true}}:{saved_id:'saved-answer'};
await node('model-practice-apply').onclick();
node('model-practice-correction').value='Учитывай исключение';
await node('model-practice-apply').onclick();
const correction=calls.find(c=>c.path==='/v1/dialogue' && c.body.body);
assert.equal(correction.body.context_id,'practice-scope');
assert.equal(correction.body.saved_id,'saved-answer');
assert.equal(calls.filter(c=>c.path==='/v1/practice/model').length,2);
assert.equal(node('model-practice-correction').value,'');
''')

    def test_new_controls_have_unique_ids_and_rights_remain_opt_in(self):
        class Ids(HTMLParser):
            def __init__(self):
                super().__init__()
                self.ids = []
                self.inputs = {}
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if attrs.get("id"):
                    self.ids.append(attrs["id"])
                    self.inputs[attrs["id"]] = attrs
        parsed = Ids()
        parsed.feed(self.html)
        self.assertEqual(len(parsed.ids), len(set(parsed.ids)))
        for name in ["lesson-recording-capture", "lesson-recording-retain", "lesson-recording-derived", "lesson-recording-model"]:
            self.assertNotIn("checked", parsed.inputs[name])
        self.assertIn("Сохранит кадр только выбранного окна, не весь экран", self.html)


if __name__ == "__main__":
    unittest.main()
