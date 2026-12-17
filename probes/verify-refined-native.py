"""Только собственный PID: настоящие Mac-кнопки, диалоги и отказ без записи."""
from pathlib import Path
import hashlib, json, os, subprocess, sys, time, sqlite3
pid, home, out = int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
report = {'status':'FAIL','pid':pid,'mechanism':'System Events AX, exact PID; no edit/document values'}
script = r'''function run(args) {
 var pid=Number(args[0]), action=args[1], wanted=args[2]||'', started=Date.now(), count=0;
 var se=Application('System Events'), matches=se.applicationProcesses.whose({unixId:pid})();
 if(matches.length!==1) throw Error('OWN_PROCESS_NOT_UNIQUE');
 var proc=matches[0]; proc.frontmost=true;
 var found=[], names=[], wins=proc.windows();
 function walk(node,depth) {
  if(++count>7000 || depth>35 || Date.now()-started>10000) throw Error('AX_SCAN_LIMIT');
  var role='';try{role=node.role();}catch(e){return;}
  if(['AXTextField','AXTextArea','AXSecureTextField','AXDocument'].indexOf(role)>=0)return;
  if(['AXButton','AXRadioButton','AXCheckBox','AXLink','AXMenuItem'].indexOf(role)>=0) {
   var labels=[];try{labels.push(String(node.name()||''));}catch(e){}
   try{labels.push(String(node.description()||''));}catch(e){}
   labels=labels.filter(function(x){return x.length>0;});
   names.push({role:role,labels:labels});
   if(labels.indexOf(wanted)>=0)found.push(node);
  }
  var children=[];try{children=node.uiElements();}catch(e){}
  for(var i=0;i<children.length;i++)walk(children[i],depth+1);
 }
 for(var i=0;i<wins.length;i++)walk(wins[i],0);
 if(action==='click'){
  if(found.length!==1)throw Error('OWN_CONTROL_MATCHES_'+found.length+'_'+wanted);
  found[0].click();
 }
 return JSON.stringify({windows:wins.length,controls:names,clicked:action==='click'?wanted:null});
}'''
js = out/'owned-native.jxa';js.write_text(script,encoding='utf-8')
def ax(action='inspect', name=''):
    done=subprocess.run(['osascript','-l','JavaScript',str(js),str(pid),action,name],capture_output=True,text=True,timeout=18)
    if done.returncode: raise RuntimeError(done.stderr[:1000])
    return json.loads(done.stdout)
def click(name):
    report['last_action']=name
    result=ax('click',name);time.sleep(1.5);return result

def shot(name):
    subprocess.run(['/usr/sbin/screencapture','-x',str(out/(name+'.png'))],check=True,timeout=15)

try:
    time.sleep(3)
    start=ax();(out/'native-controls.json').write_text(json.dumps(start,ensure_ascii=False,indent=2),encoding='utf-8')
    names=' '.join(s for c in start['controls'] for s in c['labels'])
    assert all(x in names for x in ['Позвать Ученика','Выбрать видео','Открыть платформу','Выбрать канал'])
    shot('native-home')
    click('Позвать Ученика');shot('native-webinar-together')
    click('Учится сам');shot('native-webinar-alone')
    click('Главная');click('Выбрать видео');shot('native-video')
    click('Выбрать видео на компьютере')
    found=ax();labels=[s for c in found['controls'] for s in c['labels']]
    cancel=next((x for x in ['Отменить','Отмена','Cancel'] if x in labels),None)
    assert cancel,'NATIVE_FILE_PICKER_NOT_FOUND'
    shot('native-video-picker');click(cancel)
    report['native_video_picker']='PASS'
    click('Знания агентам')
    click('Добавить')
    click('Разрешить эту правку в Ученике')
    found=ax();labels=[s for c in found['controls'] for s in c['labels']]
    assert 'Не менять' in labels,'NATIVE_CONSENT_NOT_FOUND'
    shot('native-local-consent');click('Не менять');shot('native-consent-declined')
    agent=home/'synthetic-agents/.claude/agents/writer.md'
    assert hashlib.sha256(agent.read_bytes()).hexdigest()==os.environ['SYNTHETIC_AGENT_SHA256']
    c=sqlite3.connect((home/'uchenik.sqlite').as_uri()+'?mode=ro',uri=True)
    assert c.execute('select count(*) from kb_change_executions').fetchone()[0]==0
    assert c.execute('select count(*) from kb_approval_grants').fetchone()[0]==0
    report.update(status='PASS',native_local_consent='PASS',declined_without_write=True,
                  applied_executions=0,webinar_modes='PASS',screenshots_are_native=True)
except Exception as exc:
    report['error']=type(exc).__name__+': '+str(exc)[:2000]
    try:
        (out/'native-failure-controls.json').write_text(json.dumps(ax(),ensure_ascii=False,indent=2),encoding='utf-8')
        shot('native-failure')
    except Exception as diagnostic:
        report['diagnostic_error']=str(diagnostic)[:1000]
    raise
finally:
    (out/'native-refined.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
