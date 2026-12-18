"""Свой PID и точный системный диалог macOS: настоящие кнопки и отказ без записи."""
from pathlib import Path
import hashlib, json, os, subprocess, sys, time, sqlite3
pid, home, out = int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
report = {'status':'FAIL','pid':pid,'mechanism':'Native AX from exact app window; system WebKit descendants only; no edit/document values'}
helper = Path(os.environ['UCHENIK_NATIVE_AX']).resolve(strict=True)
def ax(action='inspect', name=''):
    done=subprocess.run([str(helper),str(pid),action,name],capture_output=True,text=True,timeout=22)
    if done.returncode: raise RuntimeError(done.stderr[:1000])
    return json.loads(done.stdout)
def click(name):
    report['last_action']=name
    result=ax('click',name);time.sleep(1.5);return result

def shot(name):
    subprocess.run(['/usr/sbin/screencapture','-x',str(out/(name+'.png'))],check=True,timeout=15)

def check_home(tree):
    labels=['Позвать Ученика','Выбрать видео','Открыть платформу','Выбрать канал']
    buttons=[]
    for label in labels:
        matches=[c for c in tree['controls'] if label in c['labels']]
        assert len(matches)==1, 'HOME_CONTROL_'+label
        buttons.append(matches[0]['frame'])
    window=tree['window_frames'][0]
    for b in buttons:
        assert b['width']>0 and b['height']>0
        assert window['x'] <= b['x'] and b['x']+b['width'] <= window['x']+window['width']+1
        assert window['y'] <= b['y'] and b['y']+b['height'] <= window['y']+window['height']+1
    assert buttons[0]['x'] < buttons[1]['x'] and buttons[2]['x'] < buttons[3]['x'], 'HOME_NOT_TWO_COLUMNS'
    assert buttons[0]['y'] < buttons[2]['y'] and buttons[1]['y'] < buttons[3]['y'], 'HOME_NOT_TWO_ROWS'
    assert not [b for b in tree['scrollbars'] if b.get('height',0)>100 and b.get('width',0)>0], 'HOME_VERTICAL_SCROLLBAR'
    return {'status':'PASS','window':window,'buttons':buttons,'vertical_scrollbars':0}

try:
    time.sleep(3)
    start=ax();(out/'native-controls.json').write_text(json.dumps(start,ensure_ascii=False,indent=2),encoding='utf-8')
    names=' '.join(s for c in start['controls'] for s in c['labels'])
    assert all(x in names for x in ['Позвать Ученика','Выбрать видео','Открыть платформу','Выбрать канал'])
    report['home_light']=check_home(start)
    shot('native-home')
    click('Тёмная')
    dark=ax();(out/'native-home-dark-controls.json').write_text(json.dumps(dark,ensure_ascii=False,indent=2),encoding='utf-8')
    report['home_dark']=check_home(dark)
    shot('native-home-dark');click('Светлая')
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
    before=ax('consent-inspect')
    assert not before['consent_found'],'CONSENT_ALREADY_OPEN_BEFORE_REQUEST'
    click('Разрешить эту правку в Ученике')
    deadline=time.monotonic()+20
    while True:
        found=ax('consent-inspect')
        if found['consent_found'] or time.monotonic()>=deadline: break
        time.sleep(1)
    (out/'native-consent-controls.json').write_text(json.dumps(found,ensure_ascii=False,indent=2),encoding='utf-8')
    assert found['consent_found'],'NATIVE_CONSENT_NOT_FOUND: '+json.dumps(found)
    shot('native-local-consent')
    decline=ax('consent-decline');time.sleep(1.5)
    assert decline['clicked']=='Не менять'
    shot('native-consent-declined')
    after=ax('consent-inspect')
    assert not after['consent_found'],'NATIVE_CONSENT_NOT_DISMISSED'
    report['native_consent_decline']=decline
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
        shot('native-failure')
        (out/'native-failure-controls.json').write_text(json.dumps(ax(),ensure_ascii=False,indent=2),encoding='utf-8')
    except Exception as diagnostic:
        report['diagnostic_error']=str(diagnostic)[:1000]
    raise
finally:
    (out/'native-refined.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
