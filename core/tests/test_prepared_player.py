"""Подготовленный плеер: синтетический DOM в Node, без сети, аудио и устройств."""
import json
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch

from uchenik import browser, webinar_plan as plan

URL = 'https://school.invalid/lesson/TOKEN?note=URL'


class ScriptSession:
    """Выполняет именно переданный CDP-скрипт на искусственных элементах."""
    def __init__(self, players=1, *, locked=False, url=URL, reject=False, prepared=False, hidden=False):
        self.state = dict(count=players, locked=locked, url=url, reject=reject,
                          prepared=prepared, hidden=hidden)
        self.calls = []
        self.closed = False
        self.result = None

    def evaluate(self, expression, **kwargs):
        self.calls.append((expression, kwargs))
        node = shutil.which('node')
        if not node:
            raise unittest.SkipTest('Нужен установленный Node для синтетического DOM')
        script = r'''
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8')), s = input.state;
let attempts = 0;
global.location = {href: s.url};
const videos = Array.from({length:s.count}, () => ({
  paused:true, ended:false, error:null,
  __uchenikScheduleToken:s.prepared ? 'prepared-token' : undefined,
  getBoundingClientRect:() => ({width:s.hidden ? 0 : 640,height:360}),
  async play(){attempts++; if(s.reject) throw Error('blocked'); this.paused=false;}
}));
global.document = {
  querySelector: q => q === 'input[type=password]' && s.locked ? {} : null,
  querySelectorAll: q => {if(q !== 'video') throw Error('unknown selector'); return videos;}
};
(async () => {
 const value = await eval(input.expression);
 console.log(JSON.stringify({value,attempts,tokens:videos.map(v=>v.__uchenikScheduleToken)}));
})().catch(e => {console.error(e.message);process.exitCode=1;});
'''
        result = subprocess.run([node, '-e', script], input=json.dumps(dict(state=self.state, expression=expression)),
                                capture_output=True, text=True, check=True, timeout=10)
        self.result = json.loads(result.stdout)
        return self.result['value']

    def close(self):
        self.closed = True


class PreparedPlayerTests(unittest.TestCase):
    def test_prepare_single_video_marks_without_play(self):
        session = ScriptSession()
        with patch.object(browser, 'Cdp', return_value=session):
            token = plan._prepare_player({'webSocketDebuggerUrl':'synthetic'}, URL)
        self.assertEqual(session.result['tokens'], [token])
        self.assertEqual(session.result['attempts'], 0)
        self.assertTrue(session.closed)

    def test_prepare_refuses_missing_multiple_locked_hidden_or_navigated(self):
        for fields in ({'players':0}, {'players':2}, {'locked':True}, {'hidden':True}, {'url':URL+'/other'}):
            session = ScriptSession(**fields)
            with self.subTest(fields=fields), patch.object(browser, 'Cdp', return_value=session):
                with self.assertRaises(ValueError):
                    plan._prepare_player({'webSocketDebuggerUrl':'synthetic'}, URL)
            self.assertTrue(session.closed)
            self.assertEqual(session.result['attempts'], 0)

    def test_start_exact_prepared_video_plays_once_and_consumes_token(self):
        session = ScriptSession(prepared=True)
        plan._start_prepared_player(session, dict(lesson_url=URL,player_token='prepared-token',player_consent=True))
        self.assertEqual(session.result['attempts'], 1)
        self.assertEqual(session.result['tokens'], [None])

    def test_start_refuses_without_explicit_consent(self):
        session = Mock()
        for extra in ({}, {'player_consent':False}, {'player_consent':'true'}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                plan._start_prepared_player(session, dict(lesson_url=URL,player_token='prepared-token',**extra))
        session.evaluate.assert_not_called()

    def test_play_failure_not_retried_and_token_consumed(self):
        session = ScriptSession(prepared=True,reject=True)
        with self.assertRaises(ValueError):
            plan._start_prepared_player(session, dict(lesson_url=URL,player_token='prepared-token',player_consent=True))
        self.assertEqual(session.result['attempts'], 1)
        self.assertEqual(session.result['tokens'], [None])

    def test_start_rejects_unknown_missing_multiple_hidden_locked_navigated(self):
        for fields in ({}, {'players':0,'prepared':True}, {'players':2,'prepared':True},
                       {'prepared':True,'hidden':True}, {'prepared':True,'locked':True},
                       {'prepared':True,'url':URL+'/other'}):
            session = ScriptSession(**fields)
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                plan._start_prepared_player(session, dict(lesson_url=URL,player_token='prepared-token',player_consent=True))
            self.assertEqual(session.result['attempts'], 0)


class ExactTabTests(unittest.TestCase):
    def setUp(self):
        self.auth = dict(browser_target='exact-tab',lesson_url=URL,player_token='prepared-token',player_consent=True)
        self.target = dict(id='exact-tab',url=URL,webSocketDebuggerUrl='synthetic')
        self.meta = dict(url=URL,locked=False)

    def test_lost_or_changed_tab_does_not_connect(self):
        for pages in ([], [{**self.target,'url':URL+'/other'}], [{**self.target,'id':'other-tab'}]):
            with self.subTest(pages=pages), patch.object(browser,'_page_list',return_value=pages), patch.object(browser,'Cdp') as cdp:
                with self.assertRaises(ValueError): plan._connect_execution_source(self.auth)
                cdp.assert_not_called()

    def test_no_consent_reads_but_does_not_play(self):
        session = Mock()
        session.evaluate.side_effect = [self.meta, dict(url=URL,text='Учебная страница')]
        with patch.object(browser,'_page_list',return_value=[self.target]), patch.object(browser,'Cdp',return_value=session), patch.object(plan,'_start_prepared_player') as play:
            result = plan._connect_execution_source({**self.auth,'player_consent':False})
            self.assertEqual(result['url'],URL)
            play.assert_not_called()
        session.close.assert_called_once()

    def test_revoked_before_play_never_calls_play(self):
        session = Mock()
        session.evaluate.side_effect = [self.meta, dict(url=URL,text='Учебная страница')]
        with patch.object(browser,'_page_list',return_value=[self.target]), patch.object(browser,'Cdp',return_value=session), patch.object(plan,'execution_allowed',return_value=False), patch.object(plan,'_start_prepared_player') as play:
            with self.assertRaises(ValueError): plan._connect_execution_source(self.auth)
            play.assert_not_called()
        session.close.assert_called_once()

    def test_change_or_revocation_after_play_blocks_recording(self):
        for after, allowed in (({**self.meta,'locked':True},[True]),(self.meta,[True,False])):
            session = Mock()
            session.evaluate.side_effect = [self.meta,dict(url=URL,text='Учебная страница'),after]
            with self.subTest(after=after,allowed=allowed), patch.object(browser,'_page_list',return_value=[self.target]), patch.object(browser,'Cdp',return_value=session), patch.object(plan,'execution_allowed',side_effect=allowed), patch.object(plan,'_start_prepared_player') as play:
                with self.assertRaises(ValueError): plan._connect_execution_source(self.auth)
                play.assert_called_once()
            session.close.assert_called_once()
