"""Реальные JS-функции с mock DOM/API; Node не обращается в сеть."""
from pathlib import Path
import json
import shutil
import subprocess
import unittest

UI = Path(__file__).resolve().parents[2] / 'ui'


class WebinarUITests(unittest.TestCase):
    def test_handlers_render_and_navigate_without_practice_transport(self):
        self.assertIsNotNone(shutil.which('node'), 'Для проверки JS нужен существующий Node')
        app = (UI / 'app.js').read_text(encoding='utf-8')
        floating = (UI / 'float.html').read_text(encoding='utf-8')
        def between(text, start, end):
            return text[text.index(start):text.index(end, text.index(start))]
        code = '\n'.join([
            app[:app.index('document.addEventListener("click"')],
            between(app, 'function showWebinarNextStep(', 'let courseRightsRecord'),
        ])
        float_code = between(floating, 'function showWebinarNextStep(', 'async function windowCall')
        harness = r'''
const vm = require('node:vm'), assert = require('node:assert/strict');
class Element {
  constructor() { this.children=[]; this.value=''; this.classList={toggle(){}}; }
  set textContent(x){this.text=String(x);this.children=[];}
  get textContent(){return (this.text||'')+this.children.map(x=>x.textContent).join('');}
  append(...nodes){this.children.push(...nodes);}
  appendChild(node){this.append(node);}
}
function setup(search='') {
 const nodes=new Map(), calls=[], navigation=[];
 const get=id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);};
 const state={URLSearchParams,encodeURIComponent,location:{search,assign:url=>navigation.push(url)},
 document:{getElementById:get,createElement:()=>new Element(),querySelectorAll:()=>[]},
 banner:()=>{},explain:e=>e.message,placeWhere:()=>{},paintStepBar:()=>{},
 loadSkills:async()=>calls.push('loadSkills'),openSkill:async(id,focus)=>calls.push(['openSkill',id,focus]),
 loadWebinarSound:async()=>{},tick:async()=>{},fail:e=>{throw e},
 capture:async()=>({status:'completed',running:false}),calls};
 state.status=get('status');
 return {state,nodes,get,calls,navigation,context:vm.createContext(state)};
}
const payload={saved:true,summary:'Материал сохранён',next_step:{competencies:[
 {public_id:'id /&?',title:'<img src=x onerror=alert(1)>',status:'practice_ready'},
 {public_id:'theory',title:'Теория',status:'theory'}]}};
(async()=>{
 const main=setup();
 main.state.api=async path=>{assert.equal(path,'/v1/webinar');return payload;};
 vm.runInContext(APP,main.context);
 await main.get('webinar-stop').onclick();
 let box=main.get('webinar-status');
 assert.equal(box.children.length,1);
 assert.match(box.children[0].children[0].textContent, /<img/);
 assert.equal(box.children[0].children[1].textContent,'Применить');
 assert.equal(main.calls.length,0);
 box.children[0].children[1].onclick();
 await new Promise(resolve=>setImmediate(resolve));
 assert.equal(JSON.stringify(main.calls),JSON.stringify(['loadSkills',['openSkill','id /&?',true]]));
 await main.get('webinar-stop').onclick();
 assert.equal(box.children.length,1, 'повторный Стоп не удваивает кнопку');
 const deep=setup('?page=skills&practice_skill='+encodeURIComponent('id /&?'));
 vm.runInContext(APP,deep.context);vm.runInContext('show("skills")',deep.context);
 await new Promise(resolve=>setImmediate(resolve));
 assert.equal(JSON.stringify(deep.calls),JSON.stringify(['loadSkills',['openSkill','id /&?',true]]));
 vm.runInContext('show("skills")',deep.context);
 await new Promise(resolve=>setImmediate(resolve));
 assert.equal(deep.calls.filter(x=>Array.isArray(x)).length,1);
 const fl=setup();fl.state.post=async(path)=>path==='/v1/capture'?{status:'completed',running:false}:payload;
 vm.runInContext(FLOAT,fl.context);
 await fl.get('stop').onclick();assert.equal(fl.state.status.children.length,1);
 fl.state.status.children[0].children[1].onclick();
 assert.equal(fl.navigation[0],'/?page=skills&practice_skill='+encodeURIComponent('id /&?'));
 assert.equal(fl.calls.length,0);
 await fl.get('stop').onclick();assert.equal(fl.state.status.children.length,1);
 console.log('UI_DOM_OK: stop, repeat, escaping, click, deep-link, one-shot, no practice');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        script = 'const APP=' + json.dumps(code) + ',FLOAT=' + json.dumps(float_code) + ';\n' + harness
        result = subprocess.run([shutil.which('node'), '-e', script], capture_output=True, text=True, encoding='utf-8', timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('UI_DOM_OK', result.stdout)

    def test_syntax_app_and_float(self):
        app = subprocess.run([shutil.which('node'), '--check', str(UI / 'app.js')], capture_output=True, text=True)
        self.assertEqual(app.returncode, 0, app.stderr)
        html = (UI / 'float.html').read_text(encoding='utf-8')
        inline = html.split('<script>')[1].split('</script>')[0]
        result = subprocess.run([shutil.which('node'), '--check'], input=inline, capture_output=True, text=True, encoding='utf-8')
        self.assertEqual(result.returncode, 0, result.stderr)
