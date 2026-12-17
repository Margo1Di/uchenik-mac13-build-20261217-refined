"""Подтверждения браузера и Tauri: синхронный bool и асинхронный Promise."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(shutil.which('node'), 'Нужен Node для исполнения обработчиков UI')
class LessonConfirmationTests(unittest.TestCase):
    def test_real_handlers_wait_for_boolean_and_revalidate_selection(self):
        script = r'''
const assert = require('node:assert/strict');
const vm = require('node:vm');
const source = APP_SOURCE;
function harness(id) {
  const elements = {};
  const get = name => elements[name] ||= {value:'',checked:false,disabled:false,textContent:''};
  get('webinar-course').value='source'; get('webinar-lesson').value='lesson';
  get('capture-source').value='window'; get('lesson-recording-evidence').value='owned fixture';
  get('lesson-recording-capture').checked=true;get('lesson-recording-retain').checked=true;
  let resolve, prompted=false;
  const confirmation = new Promise(r => {resolve=r;});
  const calls=[];
  const context={document:{getElementById:get}, window:{confirm:()=>{prompted=true;return confirmation;}},
    lessonRecordingSelection:()=>({source:get('webinar-course').value,lesson:get('webinar-lesson').value}),
    lessonRecordingRights:null,loadLessonRecordingRights:async()=>true,newKey:()=> 'fixture',
    explain:e=>e.message,
    capture:async()=>{calls.push({path:'/v1/capture'});return {status:'completed',running:false};},
    loadWebinarSound:async()=>{calls.push({path:'sound.refresh'});},
    api:async(path,options)=>{
      calls.push({path,options});
      if(path==='/v1/courses')return {data:{courses:[{id:'source',origin:'https://controlled.example'}]}};
      return {data:{}};
    }};
  const start=source.indexOf('document.getElementById("'+id+'").onclick = async () => {');
  assert.ok(start>=0);
  const end=source.indexOf('\n};',start)+4;
  vm.runInNewContext(source.slice(start,end),context);
  return {get,calls,context,resolve,hasPrompt:()=>prompted,run:()=>get(id).onclick()};
}
const flush=async()=>{for(let i=0;i<12;i++)await Promise.resolve();};
(async()=>{
  for(const id of ['lesson-recording-save','webinar-start']) {
    const path=id==='webinar-start'?'/v1/sessions/start':'/v1/rights';
    for(const answer of [false,true,{}]) {
      const h=harness(id);const running=h.run();await flush();
      assert.equal(h.hasPrompt(),true);
      assert.equal(h.calls.filter(x=>x.path===path).length,0,'Нельзя отправлять до ответа');
      h.resolve(answer);await running;
      const posted=h.calls.filter(x=>x.path===path);
      if(id==='lesson-recording-save')assert.equal(posted.length,answer===true?1:0);
      else {
        assert.equal(posted.length,1);
        assert.equal(JSON.parse(posted[0].options.body).system_audio_consent,answer===true);
      }
    }
    const changed=harness(id);const running=changed.run();await flush();
    changed.get('webinar-lesson').value='other';changed.resolve(true);await running;
    assert.equal(changed.calls.filter(x=>x.path===path).length,0,'Смена урока отменяет отложенное согласие');
    const sync=harness(id);sync.context.window.confirm=()=>false;await sync.run();
    assert.equal(sync.calls.filter(x=>x.path===path).length,id==='webinar-start'?1:0);
  }
  for (const [derived,model,expected] of [
    [false,false,['read','capture','retain']],
    [true,false,['read','capture','retain','infer','derived']],
    [false,true,['read','capture','retain','infer','external_model']],
    [true,true,['read','capture','retain','infer','derived','external_model']]]) {
    const h=harness('lesson-recording-save');
    h.get('lesson-recording-derived').checked=derived;
    h.get('lesson-recording-model').checked=model;
    const running=h.run();await flush();h.resolve(true);await running;
    const posted=h.calls.filter(x=>x.path==='/v1/rights');
    assert.equal(posted.length,1);
    assert.deepEqual(JSON.parse(posted[0].options.body).effects,expected);
  }
  for (const id of ['lesson-recording-derived','lesson-recording-model']) {
    const h=harness('lesson-recording-save');const running=h.run();await flush();
    h.get(id).checked=true;h.resolve(true);await running;
    assert.equal(h.calls.filter(x=>x.path==='/v1/rights').length,0,'Смена области после показа требует нового подтверждения');
  }
  const stopped=harness('webinar-stop');await stopped.run();
  assert.deepEqual(stopped.calls.map(x=>x.path),['/v1/capture','/v1/webinar','sound.refresh']);
  const stateStart=source.indexOf('  const stateText = row =>');
  const stateEnd=source.indexOf('  const at = row =>',stateStart);
  const stateText=vm.runInNewContext('(function(){'+source.slice(stateStart,stateEnd)+';return stateText;})()');
  assert.match(stateText({cancel_requested:true,authorization:{},stop_required:false}),/отменён/);
  assert.match(stateText({cancel_requested:true,execution:{state:'unknown'},stop_required:true}),/Проверь остановку/);
  assert.match(stateText({execution:{state:'completed'}}),/Материал сохранён/);
  assert.doesNotMatch(stateText({authorization:{}}),/запуск разрешён/);
  console.log('OK: delayed/false/true/non-boolean/scope-change/synchronous confirmations and stop refresh');
})().catch(e=>{console.error(e);process.exit(1);});
'''
        script = script.replace('APP_SOURCE', json.dumps((ROOT/'ui/app.js').read_text(encoding='utf-8')))
        result = subprocess.run([shutil.which('node'), '-'], input=script, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
