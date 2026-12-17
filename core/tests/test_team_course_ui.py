"""Course UI glue: synthetic Node DOM/API only; no server/native/model/network."""
from __future__ import annotations

from html.parser import HTMLParser
import json
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]


class CourseUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = (ROOT / "ui/app.js").read_text(encoding="utf-8")
        cls.html = (ROOT / "ui/index.html").read_text(encoding="utf-8")
        start = cls.app.index("// Course summary is glue")
        cls.source = cls.app[start:cls.app.index("const MONTHS =", start)]
        cls.node = shutil.which("node")

    def run_js(self, assertions):
        if not self.node:
            self.skipTest("Node unavailable; synthetic checks did not run")
        harness = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const nodes = new Map();
function node(id) {
  if (!nodes.has(id)) {
    let text = '';
    const n = {value:'',hidden:false,disabled:false,checked:false,children:[],
      appendChild(child){this.children.push(child);return child;}};
    Object.defineProperty(n,'textContent',{get(){return text;},set(value){text=String(value);this.children=[];}});
    Object.defineProperty(n,'innerHTML',{set(){throw new Error('Untrusted HTML sink');}});
    nodes.set(id,n);
  }
  return nodes.get(id);
}
let responder = async()=>({});
const calls=[];
const ctx=vm.createContext({document:{getElementById:node,createElement:()=>node('dynamic-'+nodes.size)},
  api:async(path,options)=>{calls.push({path,options,kind:'GET'});return responder(path,options);},
  postJson:async(path,body)=>{calls.push({path,body,kind:'POST'});return responder(path,body);},
  explain:error=>error.message});
const coverage={lessons:3,with_understanding:2,complete_understanding:1,all_selected_understood:false,mastered:false,quality_proven:false};
function select(id='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa') {
  node('course-summary-source').value=id;
  node('course-summary-source').disabled=false;
  ctx.resetCourseSummary();
}
function consent(){node('course-summary-confirm').checked=true;ctx.syncCourseSummaryButtons();}
const summary={status:'partial',text:'Общий итог',reason:'Не все уроки разобраны',lesson_coverage:coverage,mastered:false,quality_proven:false,model_called:false,cached:true};
'''
        script = harness + "\nvm.runInContext(" + json.dumps(self.source, ensure_ascii=False) + ",ctx);\n(async()=>{\n" + assertions + "\n})().catch(e=>{console.error(e);process.exitCode=1;});"
        result = subprocess.run([self.node, "-"], input=script, encoding="utf-8", text=True,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_read_requests_only_get_whole_source_and_never_infers(self):
        self.run_js(r'''
select();node('webinar-lesson').value='only-one-lesson';
responder=async path=>path.endsWith('/scope')?{data:{sha256:'same',coverage}}:{data:{...summary,scope_sha256:'same'}};
await ctx.readCourseSummary();
assert.equal(calls.length,2);assert.ok(calls.every(c=>c.kind==='GET' && !c.options && !c.path.includes('lesson_ids')));
assert.equal(node('course-summary-text').textContent,'Общий итог');
''')

    def test_no_source_means_no_read_no_post(self):
        self.run_js(r'''
await ctx.readCourseSummary();consent();await node('course-summary-build').onclick();
assert.equal(calls.length,0);assert.equal(node('course-summary-build').disabled,true);
''')

    def test_post_requires_fresh_explicit_consent_and_uses_empty_body(self):
        self.run_js(r'''
select();await node('course-summary-build').onclick();assert.equal(calls.length,0);
consent();node('webinar-lesson').value='must-not-narrow';responder=async()=>({data:{...summary,model_called:true,cached:false}});
await node('course-summary-build').onclick();
assert.equal(calls.length,1);assert.equal(calls[0].kind,'POST');assert.deepEqual(Object.keys(calls[0].body),[]);
assert.ok(calls[0].path.endsWith('/summary'));assert.equal(node('course-summary-confirm').checked,false);
assert.equal(node('course-summary-build').disabled,true);
''')

    def test_coverage_partial_reason_cached_and_false_flags_are_visible(self):
        self.run_js(r'''
select();ctx.renderCourseSummary(summary);
const visible=node('course-summary-coverage').textContent;
assert.match(visible,/Уроков в составе: 3/);assert.match(visible,/разбором: 2/);assert.match(visible,/покрытием разбора: 1/);assert.match(visible,/Все уроки покрыты: нет/);
assert.match(node('course-summary-status').textContent,/частичный.*Причина: Не все уроки разобраны/);
assert.match(node('course-summary-flags').textContent,/mastered\): false.*quality_proven\): false.*cached\): true/);
''')

    def test_not_found_has_no_text_and_does_not_trigger_post(self):
        self.run_js(r'''
select();responder=async p=>p.endsWith('/scope')?{data:{coverage}}:{data:{...summary,status:'not_found',text:'',cached:false}};
await ctx.readCourseSummary();assert.equal(node('course-summary-text').hidden,true);
assert.match(node('course-summary-status').textContent,/Сохранённого итога.*пока нет/);
assert.ok(calls.every(c=>c.kind==='GET'));
''')

    def test_http_refusal_clears_old_text_refs_and_consent(self):
        self.run_js(r'''
select();ctx.renderCourseSummary(summary);consent();
responder=async()=>{throw new Error('403 SOURCE_FORBIDDEN: право отозвано');};
await ctx.readCourseSummary();
assert.equal(node('course-summary-text').textContent,'');assert.equal(node('course-summary-evidence').hidden,true);
assert.equal(node('course-summary-confirm').checked,false);assert.equal(node('course-summary-build').disabled,true);
assert.match(node('course-summary-status').textContent,/403 SOURCE_FORBIDDEN/);assert.ok(calls.every(c=>c.kind==='GET'));
''')

    def test_source_change_discards_inflight_read_and_resets_consent(self):
        self.run_js(r'''
select('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa');let release;
responder=async p=>p.endsWith('/scope')?{data:{coverage}}:new Promise(resolve=>release=resolve);
const read=ctx.readCourseSummary();await new Promise(setImmediate);
consent();select('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb');
release({data:summary});await read;
assert.equal(node('course-summary-text').textContent,'');assert.equal(node('course-summary-confirm').checked,false);
''')

    def test_old_read_cannot_overwrite_new_model_action(self):
        self.run_js(r'''
select();let release;
responder=async(p,b)=>b?{data:{...summary,text:'Новый итог'}}:p.endsWith('/scope')?{data:{coverage}}:new Promise(resolve=>release=resolve);
const read=ctx.readCourseSummary();await new Promise(setImmediate);consent();
await node('course-summary-build').onclick();release({data:{...summary,text:'Старый итог'}});await read;
assert.equal(node('course-summary-text').textContent,'Новый итог');
''')

    def test_source_removal_does_not_select_another_source(self):
        self.run_js(r'''
select('missing');ctx.renderCourseSummary(summary);consent();
responder=async()=>({data:{courses:[{id:'other',title:'Другой курс'}]}});
await ctx.loadCourseSummarySources();
assert.equal(node('course-summary-source').value,'');assert.equal(node('course-summary-text').textContent,'');
assert.equal(node('course-summary-confirm').checked,false);assert.equal(node('course-summary-build').disabled,true);
assert.equal(calls.length,1);assert.equal(calls[0].path,'/v1/courses');
''')

    def test_source_list_preserves_current_id_but_never_first_defaults(self):
        self.run_js(r'''
responder=async()=>({data:{courses:[{id:'course-a',title:'A'},{id:'course-b',title:'B'}]}});
await ctx.loadCourseSummarySources();assert.equal(node('course-summary-source').value,'');
select('course-b');consent();await ctx.loadCourseSummarySources();
assert.equal(node('course-summary-source').value,'course-b');assert.equal(node('course-summary-confirm').checked,false);
''')

    def test_source_list_failure_and_empty_state_fail_closed(self):
        self.run_js(r'''
select();ctx.renderCourseSummary(summary);responder=async()=>{throw new Error('Нет доступа');};
await ctx.loadCourseSummarySources();assert.equal(node('course-summary-source').disabled,true);
assert.equal(node('course-summary-source').value,'');assert.equal(node('course-summary-text').hidden,true);
responder=async()=>({data:{courses:[]}});await ctx.loadCourseSummarySources();
assert.match(node('course-summary-status').textContent,/Добавь курс.*Обучении/);assert.equal(node('course-summary-read').disabled,true);
''')

    def test_stale_source_list_cannot_replace_latest(self):
        self.run_js(r'''
const waiting=[];responder=()=>new Promise(resolve=>waiting.push(resolve));
const first=ctx.loadCourseSummarySources(),second=ctx.loadCourseSummarySources();
waiting[1]({data:{courses:[{id:'new',title:'Новый'}]}});await second;
waiting[0]({data:{courses:[{id:'old',title:'Старый'}]}});await first;
assert.equal(node('course-summary-source').children[1].value,'new');
''')

    def test_model_action_single_inflight_and_selection_change_discards_result(self):
        self.run_js(r'''
select();consent();let release;responder=()=>new Promise(resolve=>release=resolve);
const post=node('course-summary-build').onclick();consent();await node('course-summary-build').onclick();
assert.equal(calls.length,1);assert.equal(node('course-summary-build').disabled,true);
select('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb');release({data:summary});await post;
assert.equal(node('course-summary-text').textContent,'');assert.equal(node('course-summary-build').disabled,true);
''')

    def test_unknown_post_does_not_retry_even_after_rechecking_consent(self):
        self.run_js(r'''
select();consent();responder=async()=>{throw new Error('Нет связи');};
await node('course-summary-build').onclick();consent();await node('course-summary-build').onclick();
assert.equal(calls.length,1);assert.match(node('course-summary-status').textContent,/Отправка не повторялась/);
assert.equal(node('course-summary-build').disabled,true);
responder=async p=>p.endsWith('/scope')?{data:{coverage}}:{data:{status:'not_found',cached:false,lesson_coverage:coverage}};
await ctx.readCourseSummary();consent();assert.equal(node('course-summary-build').disabled,true);
''')

    def test_old_cached_result_cannot_unlock_ambiguous_submission(self):
        self.run_js(r'''
select();consent();responder=async()=>{throw new Error('503 Неизвестный исход');};
await node('course-summary-build').onclick();
responder=async p=>p.endsWith('/scope')?{data:{coverage}}:{data:summary};
await ctx.readCourseSummary();consent();await node('course-summary-build').onclick();
assert.equal(calls.filter(c=>c.kind==='POST').length,1);assert.equal(node('course-summary-build').disabled,true);
assert.equal(node('course-summary-text').textContent,'Общий итог');
''')

    def test_running_receipt_does_not_start_poll_or_new_post(self):
        self.run_js(r'''
select();consent();responder=async()=>({data:{status:'running',model_called:false}});
await node('course-summary-build').onclick();consent();await node('course-summary-build').onclick();
assert.equal(calls.length,1);assert.equal(node('course-summary-build').disabled,true);
assert.match(node('course-summary-status').textContent,/ещё не подтверждён/);
''')

    def test_scope_change_during_read_hides_result(self):
        self.run_js(r'''
select();responder=async p=>p.endsWith('/scope')?{data:{sha256:'now',coverage}}:{data:{...summary,scope_sha256:'before'}};
await ctx.readCourseSummary();assert.equal(node('course-summary-text').hidden,true);
assert.match(node('course-summary-status').textContent,/Состав или права изменились/);
''')

    def test_text_titles_provenance_and_reason_never_enter_html(self):
        self.run_js(r'''
const attack='<img src="https://untrusted.invalid/" onerror="bad()"><script>bad()</script>';
responder=async()=>({data:{courses:[{id:'course',title:attack}]}});await ctx.loadCourseSummarySources();
assert.equal(node('course-summary-source').children[1].textContent,attack);
select('course');ctx.renderCourseSummary({...summary,text:attack,reason:attack,source_refs:[{source:'session:one'},{source:'session:two',note:attack}],article_versions:[{id:'article',version:2}],relations:[{from_id:'a',id:'b',type:'contradiction'}]});
assert.equal(node('course-summary-text').textContent,attack);assert.match(node('course-summary-status').textContent,/<script>/);
const refs=JSON.parse(node('course-summary-refs').textContent);
assert.equal(refs.source_refs.length,2);assert.equal(refs.article_versions[0].version,2);assert.equal(refs.relations[0].type,'contradiction');
''')

    def test_html_unique_ids_opt_in_warning_and_existing_design(self):
        class Elements(HTMLParser):
            def __init__(self):
                super().__init__()
                self.ids = []
                self.items = {}
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if attrs.get("id"):
                    self.ids.append(attrs["id"])
                    self.items[attrs["id"]] = (tag, attrs)
        parsed = Elements()
        parsed.feed(self.html)
        self.assertEqual(len(parsed.ids), len(set(parsed.ids)))
        self.assertEqual(parsed.items["course-summary-panel"][0], "details")
        self.assertNotIn("checked", parsed.items["course-summary-confirm"][1])
        self.assertIn("disabled", parsed.items["course-summary-build"][1])
        self.assertIn("Частей и вызовов может быть несколько", self.html)
        self.assertIn("не выдаёт ни прав на материалы, ни допуска расходов", self.html)
        self.assertIn('id="course-summary-source"', self.html)
        self.assertIn('class="field" id="course-summary-source"', self.html)
        self.assertNotIn("innerHTML", self.source)
        self.assertNotIn("setInterval", self.source)

    def test_existing_post_json_has_idempotency_and_outcome_only_loads_sources(self):
        start = self.app.index("async function postJson(")
        existing = self.app[start:self.app.index("async function loadKnowledge", start)]
        self.assertIn('"Idempotency-Key": newKey()', existing)
        show = self.app[self.app.index("function show(name)"):self.app.index('document.addEventListener("click"')]
        self.assertIn("loadCourseSummarySources()", show)
        self.assertNotIn("postJson", show)
        self.assertNotIn("readCourseSummary()", show)


if __name__ == "__main__":
    unittest.main()
