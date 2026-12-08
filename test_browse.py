import base64
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import ai_diag
import market_pc
import browse_skill as b

JPEG = b'\xff\xd8fixture'
SHOT = {'ok': True, 'image': base64.b64encode(JPEG).decode(), 'width': 800, 'height': 600,
        'url': 'https://kontur.ru/', 'title': 'Контур'}
NEW = {'capabilities': ['browse', 'browse-tabs'], 'version': '0.6.0'}


def cfg_env(**over):
    base = b.config({'browseSettings': over})
    return {'cfg': lambda: base}


class FakeExtension(threading.Thread):
    """Расширение 0.6.0: опрашивает сервер, ведёт свои вкладки и отвечает на задания."""

    def __init__(self, case, version='0.6.0', caps=('browse', 'browse-tabs'), override=None):
        super().__init__(daemon=True)
        self.case, self.version, self.caps, self.override = case, version, list(caps), override
        self.tabs, self.log, self.stopped, self.next_id = {}, [], False, 100
        self.foreign = {501: {'title': 'Лекция по праву', 'url': 'https://telemost.yandex.ru/j/1?token=SECRET', 'active': True, 'audible': True}}

    def owned(self):
        return [{'tab': key, 'id': rec['id'], 'name': rec['name']} for key, rec in self.tabs.items()]

    def handle(self, job):
        action = job['action']['action']
        key = job.get('tab')
        self.log.append((action, key, dict(job)))
        if self.override:
            custom = self.override(self, job)
            if custom is not None:
                return custom
        if action == 'open':
            if key not in self.tabs:
                self.next_id += 1
                self.tabs[key] = {'id': self.next_id, 'name': job.get('name', ''), 'foreground': job.get('foreground')}
            return {**SHOT, 'tab_id': self.tabs[key]['id'], 'url': job['action']['url'], 'title': 'Страница', 'playing': False}
        if action == 'tabs':
            rows = [{'tab': k, 'own': True, 'name': v['name'], 'title': 'Задание ' + k, 'url': 'https://kontur.ru/?token=SECRET', 'active': False,
                     'audible': k == 'lecture', 'muted': False, 'playing': k == 'lecture'} for k, v in self.tabs.items()]
            hidden = 0
            for tab_id, row in self.foreign.items():
                if job.get('others'):
                    rows.append({'tab': 'chrome:' + str(tab_id), 'own': False, **row})
                else:
                    hidden += 1
            return {'ok': True, 'tabs': rows, 'hidden': hidden}
        if action == 'capture':
            if key not in self.tabs and not str(key).startswith('chrome:'):
                return {'ok': False, 'error': 'Вкладка закрыта.'}
            return {**SHOT, 'title': 'Снимок ' + str(key), 'via': 'debugger'}
        if action == 'close':
            self.tabs.pop(key, None)
            return {'ok': True}
        return {**SHOT, 'tab_id': (self.tabs.get(key) or {}).get('id')}

    def run(self):
        while not self.stopped:
            payload = {'session': self.case.session, 'capabilities': self.caps, 'version': self.version, 'owned': self.owned()}
            code, answer = b.device_call('/api/browse/pc/poll', self.case.token, payload)
            job = answer.get('job') if code == 200 else None
            if job:
                result = self.handle(job)
                b.device_call('/api/browse/pc/result', self.case.token, {'session': self.case.session, 'id': job['id'], 'result': result})
            else:
                time.sleep(.003)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, DATA_DIR=self.tmp.name)
        self.env.start()
        b.reset()
        self.token = market_pc.pair()['token']
        self.session = 'browse-session-123456'
        self.notes = []
        self.photos = []
        self.exts = []
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.env.stop)
        self.addCleanup(self.shutdown)

    def shutdown(self):
        for ext in self.exts:
            ext.stopped = True
        b.stop()
        time.sleep(.02)
        b.reset()

    def ext(self, **kw):
        ext = FakeExtension(self, **kw)
        self.exts.append(ext)
        ext.start()
        for _ in range(400):
            if b._live.get('seen'):
                break
            time.sleep(.005)
        return ext

    def poll(self, **kw):
        payload = {'session': self.session, **NEW}
        payload.update(kw)
        return b.device_call('/api/browse/pc/poll', self.token, payload)

    def reply(self, job, result):
        return b.device_call('/api/browse/pc/result', self.token, {'session': self.session, 'id': job['id'], 'result': result})

    def job(self, run=None):
        for _ in range(400):
            found = self.poll()[1]['job']
            if found:
                return found
            time.sleep(.005)
        self.fail('no job')

    def runs(self):
        return list(b._runs.values())

    def wait_finished(self, run=None):
        run = run or self.runs()[-1]
        for _ in range(600):
            if run['status'] not in b.ACTIVE and (run.get('told') or not run.get('chat_id') or run['status'] == 'stopped'):
                time.sleep(.05)
                return run
            time.sleep(.005)
        self.fail('worker not finished: ' + run['status'])

    def wait_until(self, check, message='condition'):
        for _ in range(600):
            if check():
                return
            time.sleep(.005)
        self.fail(message)

    def notify(self, chat, text):
        self.notes.append((chat, text))
        return 77 + len(self.notes)

    def photo(self, chat, data, caption):
        self.photos.append((chat, data, caption))
        return True

    def start(self, actions, task='Зайди на https://kontur.ru/ и найди цены', url='https://kontur.ru/', chat_id=7, env=None, **extra):
        decide = actions if callable(actions) else (lambda *_a, it=iter(actions): next(it))
        inp = {'task': task, **extra}
        if url is not None:
            inp['url'] = url
        return b.execute('browse_start', inp, {'web_browse': True}, decide, lambda: True, self.notify, chat_id, env or cfg_env())

    def tool(self, name, inp=None, env=None, chat_id=7, decide=None):
        env = {'photo': self.photo, 'vision': True, **(env or cfg_env())}
        return b.execute(name, inp or {}, {'web_browse': True}, decide, lambda: True, self.notify, chat_id, env)

    def saved(self):
        return b._path().read_text()


class BrowseRunTests(Base):
    def test_done_report_omits_screenshot_typed_secret_and_query_token(self):
        seen = {}

        def decide(_system, context, _shot):
            seen.setdefault('url', context['page']['url'])
            if not seen.get('typed'):
                seen['typed'] = True
                return {'action': 'type', 'text': 'p@ss-secret', 'seen': 'форма входа'}
            return {'action': 'done', 'answer': 'Цены на странице от 1000 ₽.'}

        self.poll()
        result = self.start(decide, url='https://kontur.ru/?token=SECRET')
        self.assertTrue(result['started'])
        self.assertTrue(result['background'])
        self.assertIn('фон', b.background_note(7).lower())
        self.assertEqual(b.background_note(8), '')
        opened = self.job()
        self.assertEqual(opened['action'], {'action': 'open', 'url': 'https://kontur.ru/?token=SECRET'})
        self.assertEqual(opened['tab'], result['tab'])
        self.assertIsNone(self.poll()[1]['job'])
        self.reply(opened, {**SHOT, 'url': 'https://kontur.ru/price?token=SECRET&q=1'})
        typed = self.job()
        self.assertEqual(typed['action']['text'], 'p@ss-secret')
        self.assertEqual(self.reply(typed, SHOT)[0], 200)
        self.assertEqual(self.reply(typed, SHOT)[0], 409)
        run = self.wait_finished()
        self.assertEqual(run['status'], 'completed')
        self.assertEqual(seen['url'], 'https://kontur.ru/price?q=1')
        saved = self.saved()
        self.assertIn('1000', saved)
        for secret in ('p@ss-secret', 'SECRET', SHOT['image'], self.token):
            self.assertNotIn(secret, saved)
        self.assertTrue(any('1000' in text for _chat, text in self.notes))

    def test_telegram_reply_continues_and_is_not_stored(self):
        self.poll()
        result = self.start([{'action': 'ask', 'question': 'Какой тариф смотреть?'}, {'action': 'done', 'answer': 'Стартовый тариф 1000 ₽.'}])
        self.assertTrue(result['started'])
        self.reply(self.job(), SHOT)
        run = self.runs()[-1]
        self.wait_until(lambda: (run.get('question') or {}).get('message_id'), 'question')
        question = run['question']
        self.assertIn('Какой тариф', self.notes[0][1])
        self.assertIn('как обычно', self.notes[0][1])
        waiting = b.background_note(7)
        self.assertIn('browse_status', waiting)
        self.assertIn('явно отвечает', waiting)
        self.assertIn('Какой тариф', waiting)
        self.assertIsNone(b.claim_reply(7, 'Смотри стартовый', None))
        self.assertIsNone(b.claim_reply(8, 'Смотри стартовый', question['message_id']))
        self.assertIn('Принял', b.claim_reply(7, 'Смотри стартовый', question['message_id']))
        self.reply(self.job(), SHOT)
        self.wait_finished()
        self.assertEqual(run['status'], 'completed')
        self.assertNotIn('Смотри стартовый', self.saved())
        self.assertEqual(b.pending_note(7), '')
        self.assertIn('уже закончилось', b.background_note(7))

    def test_reply_tool_continues_and_needs_id_for_several_questions(self):
        self.poll()
        self.start([{'action': 'ask', 'question': 'Продолжать?'}, {'action': 'done', 'answer': 'Стартовый тариф 1000 ₽.'}])
        self.reply(self.job(), SHOT)
        run = self.runs()[-1]
        self.wait_until(lambda: (run.get('question') or {}).get('message_id'), 'question')
        accepted = self.tool('browse_reply', {'text': 'да, стартовый'})
        self.assertTrue(accepted['accepted'])
        self.reply(self.job(), SHOT)
        self.wait_finished()
        self.assertEqual(run['status'], 'completed')
        self.assertNotIn('да, стартовый', self.saved())

    def test_stop_word_on_the_question_stops_without_another_action(self):
        self.poll()
        self.start([{'action': 'ask', 'question': 'Какой пароль?'}])
        self.reply(self.job(), SHOT)
        run = self.runs()[-1]
        self.wait_until(lambda: (run.get('question') or {}).get('message_id'), 'question')
        self.assertIn('Остановил', b.claim_reply('7', 'Стоп', run['question']['message_id']))
        self.wait_finished()
        self.assertEqual(run['status'], 'stopped')
        self.assertNotIn('пароль', self.saved().lower())
        self.assertTrue(all('По сайту' not in text for _chat, text in self.notes[1:]))

    def test_retryable_tab_error_is_returned_to_the_model(self):
        self.poll()
        self.start([{'action': 'click', 'x': 4, 'y': 5}, {'action': 'done', 'answer': 'Цены от 500 ₽.'}])
        self.reply(self.job(), SHOT)
        failed = self.job()
        self.assertEqual(failed['action']['action'], 'click')
        self.reply(failed, {'ok': False, 'error': 'Сначала кликните в поле.', 'retry': True})
        run = self.wait_finished()
        self.assertEqual(run['status'], 'completed')
        self.assertEqual(run['steps'], 0)

    def test_three_retries_stop(self):
        self.poll()
        self.start(lambda *_a: {'action': 'click', 'x': 4, 'y': 5})
        self.reply(self.job(), SHOT)
        for _ in range(3):
            self.reply(self.job(), {'ok': False, 'error': 'мимо', 'retry': True})
        run = self.wait_finished()
        self.assertEqual(run['status'], 'interrupted')
        self.assertIn('мимо', run['message'])

    def test_bad_screenshot_auth_and_session_change(self):
        self.assertEqual(b.device_call('/api/browse/pc/poll', 'bad', {'session': self.session})[0], 401)
        self.poll()
        self.start([{'action': 'wait'}])
        job = self.job()
        self.assertEqual(self.reply(job, {**SHOT, 'image': 'not-base64'})[0], 400)
        self.session = 'other-session-654321'
        self.poll()
        run = self.wait_finished()
        self.assertEqual(run['status'], 'interrupted')
        self.assertEqual(self.reply(job, SHOT)[0], 409)

    def test_validation_and_address_rules(self):
        self.assertFalse(b.execute('browse_start', {'task': 'x', 'url': 'https://kontur.ru/'}, {}, None, None, None, 7)['ok'])
        offline = b.execute('browse_start', {'task': 'https://kontur.ru/'}, {'web_browse': True}, None, lambda: True, lambda *_a: 1, 7)
        self.assertIn(b.TABS_VERSION_TEXT, offline['error'])
        self.assertIn('не на связи', offline['error'].lower())
        self.assertNotEqual(ai_diag.classify_error(offline), 'bad_args')
        self.poll()
        missing = b.execute('browse_start', {'task': 'найди цены'}, {'web_browse': True}, None, lambda: True, lambda *_a: 1, 7)
        self.assertFalse(missing['ok'])
        self.assertIn('url', missing['error'])
        self.assertTrue(missing.get('hint'))
        alias = b.execute('browse_start', {'task': 'найди цены', 'link': 'https://kontur.ru/'},
                          {'web_browse': True}, None, lambda: True, self.notify, 7)
        self.assertNotIn('Нужно указать url', alias.get('error') or '')
        self.assertFalse('адрес сайта' in (alias.get('error') or ''))
        for task, url in (('найди цены', None), ('x', 'javascript:alert(1)'), ('x', 'https://user:secret@kontur.ru/')):
            result = b.execute('browse_start', {'task': task} if url is None else {'task': task, 'url': url},
                               {'web_browse': True}, None, lambda: True, lambda *_a: 1, 7)
            self.assertFalse(result['ok'], result)
            self.assertNotIn('started', result)
        bad = self.tool('browse_start', {'task': 'x', 'url': 'https://kontur.ru/', 'max_actions': 'много'})
        self.assertFalse(bad['ok'])
        self.assertIn('max_actions', bad['error'])
        self.assertEqual(ai_diag.classify_error(bad), 'bad_args')
        coerced = b._int_arg('80', 1, 200, 'max_actions')
        self.assertEqual(coerced, (80, None))
        for raw in ({'action': 'eval'}, {'action': 'click', 'x': -1, 'y': 2}, {'action': 'type', 'text': ''},
                    {'action': 'key', 'key': 'F5'}, {'action': 'done'}):
            with self.assertRaises(ValueError):
                b.validate_action(raw, SHOT)
        self.assertEqual(b.validate_action({'action': 'scroll', 'delta': '5000'}, SHOT)['delta'], 480)
        self.assertEqual(b.public_url('https://kontur.ru/a?token=SECRET&q=1'), 'https://kontur.ru/a?q=1')
        self.assertEqual(b.clean_url('https://kontur.ru/prices'), 'https://kontur.ru/prices')
        self.assertEqual(b.clean_url('https://kontur.ru/app#/prices'), 'https://kontur.ru/app#/prices')

    def test_invalid_model_action_does_not_reach_the_browser(self):
        self.poll()
        self.start([{'action': 'fly'}, {'action': 'fly'}, {'action': 'fly'}])
        self.reply(self.job(), SHOT)
        run = self.wait_finished()
        self.assertIn('трижды', run['message'])
        self.assertIsNone(self.poll()[1]['job'])

    def test_open_page_uses_its_own_lesson_tab_and_hides_the_raw_link(self):
        self.poll()

        def answer():
            job = self.job()
            self.assertEqual(job['action'], {'action': 'open', 'url': 'https://telemost.yandex.ru/j/1?token=SECRET'})
            self.assertTrue(job['foreground'])
            self.reply(job, {**SHOT, 'url': 'https://telemost.yandex.ru/j/1?token=SECRET', 'title': 'Телемост'})

        threading.Thread(target=answer, daemon=True).start()
        result = b.open_page('https://telemost.yandex.ru/j/1?token=SECRET', 'Пара')
        self.assertTrue(result['ok'])
        self.assertEqual(result['title'], 'Телемост')
        self.assertNotIn('SECRET', result['page'])
        self.assertEqual(self.runs()[-1]['status'], 'completed')
        self.assertNotIn('SECRET', self.saved())
        again = []
        threading.Thread(target=lambda: again.append(b.open_page('https://example.com/next', 'Пара 2')), daemon=True).start()
        job = self.job()
        self.assertEqual(job['tab'], result['tab'])
        self.reply(job, SHOT)
        self.wait_until(lambda: again, 'second open')
        self.assertEqual(again[0]['tab'], result['tab'])

    def test_restart_marks_running_report_interrupted(self):
        b._path().write_text(json.dumps([{'id': 'old', 'status': 'running', 'task': 'x'}]))
        self.assertEqual(b.status()['reports'][0]['status'], 'interrupted')


class BrowseLimitTests(Base):
    def test_default_and_requested_limits_are_clamped_by_the_setting(self):
        ext = self.ext()
        env = cfg_env(maxActions=120, defaultActions=30)
        stopper = lambda *_a: {'action': 'wait'}
        first = self.start(stopper, env=env)
        self.assertEqual(first['max_actions'], 30)
        b.stop()
        self.wait_finished()
        second = self.start(stopper, env=env, max_actions=500)
        self.assertEqual(second['max_actions'], 120)
        self.assertIn('120', second['warnings'][0])
        b.stop()
        self.wait_finished()
        third = self.start(stopper, env=env, max_actions=90)
        self.assertEqual(third['max_actions'], 90)
        self.assertNotIn('warnings', third)
        b.stop()
        self.assertEqual(b.config(None)['maxActions'], 200)
        self.assertEqual(b.config({'browseSettings': {'maxActions': 99999, 'maxTabs': 'x', 'viewOthers': 'yes'}})['maxActions'], 1000)
        self.assertFalse(b.config({'browseSettings': {'viewOthers': 'yes'}})['viewOthers'])
        self.assertTrue(ext.is_alive())

    def test_step_limit_reports_what_was_seen_and_continue_adds_actions(self):
        self.ext()
        env = cfg_env(defaultActions=5, maxActions=60, maxContinues=1)
        self.start(lambda *_a: {'action': 'click', 'x': 10, 'y': 10, 'seen': 'блок цен'}, env=env, max_actions=5)
        run = self.wait_finished()
        self.assertEqual(run['status'], 'interrupted')
        self.assertEqual(run['limit'], 'steps')
        self.assertIn('5 из 5', run['message'])
        self.assertIn('блок цен', run['message'])
        self.assertTrue(any('продолжай' in text for _c, text in self.notes))
        opens = [entry for entry in self.exts[0].log if entry[0] == 'open']
        resumed = self.tool('browse_continue', {'id': run['id'], 'extra_actions': 3}, env=env,
                            decide=lambda *_a: {'action': 'done', 'answer': 'Нашёл: цены от 100 ₽.'})
        self.assertTrue(resumed['ok'], resumed)
        self.assertEqual(resumed['tab'], run['tab'])
        self.assertNotEqual(resumed['id'], run['id'])
        second = self.wait_finished()
        self.assertEqual(second['status'], 'completed')
        self.assertEqual([entry for entry in self.exts[0].log if entry[0] == 'open'], opens)
        self.assertIn('блок цен', second['seen'])
        again = self.tool('browse_continue', {'id': run['id']}, env=env)
        self.assertFalse(again['ok'])
        done = self.tool('browse_continue', {'id': second['id']}, env=env)
        self.assertIn('выполнено', done['error'])

    def test_continue_limit_and_closed_tab(self):
        self.ext()
        env = cfg_env(defaultActions=2, maxContinues=0)
        self.start(lambda *_a: {'action': 'wait'}, env=env, max_actions=2)
        run = self.wait_finished()
        self.assertIn('Продолжений', self.tool('browse_continue', {'id': run['id']}, env=env)['error'])
        b._tabs[run['tab']]['open'] = False
        self.assertIn('закрыта', self.tool('browse_continue', {'id': run['id']}, env=cfg_env(maxContinues=3))['error'])
        self.assertFalse(self.tool('browse_continue', {'id': 'nope'})['ok'])

    def test_task_cost_cap_stops_the_run(self):
        self.ext()
        spent = []

        def usd():
            spent.append(1)
            return True, 0.4

        env = {**cfg_env(maxCostUsd=1.0), 'usd': usd}
        self.start(lambda *_a: {'action': 'wait'}, env=env)
        run = self.wait_finished()
        self.assertEqual(run['limit'], 'cost')
        self.assertEqual(len(spent), 3)
        self.assertIn('потолок цены', run['message'])
        self.assertAlmostEqual(run['cost_usd'], 1.2)
        self.assertIn('cost_usd', self.saved())

    def test_unpriced_model_is_marked_and_not_blocked_by_cost(self):
        self.ext()
        env = {**cfg_env(maxCostUsd=0.01), 'usd': lambda: (True, None)}
        self.start([{'action': 'wait'}, {'action': 'done', 'answer': 'Готово: 1 ₽.'}], env=env)
        run = self.wait_finished()
        self.assertEqual(run['status'], 'completed')
        self.assertTrue(run['unpriced'])
        self.assertTrue(b._public(run)['unpriced'])

    def test_day_cost_cap_blocks_start_and_continue(self):
        self.ext()
        b._write_rows([{'id': 'x', 'status': 'completed', 'started': time.time(), 'cost_usd': 6.0}])
        self.assertEqual(b.day_cost(), 6.0)
        blocked = self.start([{'action': 'wait'}], env=cfg_env(dayCostUsd=5))
        self.assertFalse(blocked['ok'])
        self.assertIn('Суточный', blocked['error'])
        self.assertTrue(self.start([{'action': 'done', 'answer': 'Готово: 1 ₽.'}], env=cfg_env(dayCostUsd=0))['ok'])
        self.wait_finished()

    def test_day_cap_reached_during_run_is_not_continuable(self):
        self.ext()
        b._write_rows([{'id': 'x', 'status': 'completed', 'started': time.time(), 'cost_usd': 4.99}])
        env = {**cfg_env(dayCostUsd=5), 'usd': lambda: (True, 0.05)}
        self.start(lambda *_a: {'action': 'wait'}, env=env)
        run = self.wait_finished()
        self.assertEqual(run['limit'], 'day')
        self.assertIn('Суточный', self.tool('browse_continue', {'id': run['id']}, env=env)['error'])

    def test_repeated_action_with_unchanged_screen_is_stopped(self):
        self.ext()
        contexts = []

        def decide(_system, context, _shot):
            contexts.append(context['validation_error'])
            return {'action': 'click', 'x': 10, 'y': 10}

        self.start(decide, max_actions=100, env=cfg_env(maxActions=100))
        run = self.wait_finished()
        self.assertEqual(run['limit'], 'loop')
        self.assertIn('Зациклилось', run['message'])
        self.assertTrue(any('повторяются' in text for text in contexts))
        self.assertLess(run['steps'], 12)


class BrowseTabsTests(Base):
    def test_second_tab_is_new_background_and_does_not_touch_the_first(self):
        ext = self.ext()
        gate = threading.Event()

        def slow(_system, _context, _shot, state={'n': 0}):
            state['n'] += 1
            if state['n'] == 1:
                gate.wait(3)
            return {'action': 'done', 'answer': 'Готово: ответ 1.'}

        env = cfg_env(maxTabs=3, maxParallel=2)
        first = self.start(slow, env=env, url='https://lecture.example/', name='лекция')
        self.assertTrue(first['in_background_tab'])
        second = self.start([{'action': 'done', 'answer': 'Готово: ответ 2.'}], env=env, url='https://other.example/', name='справка', task='вторая вкладка')
        self.assertTrue(second['ok'], second)
        self.assertNotEqual(first['tab'], second['tab'])
        self.assertNotEqual(first['id'], second['id'])
        self.assertIn('Джарвис-', first['name'])
        self.assertIn('лекция', first['name'])
        self.assertNotEqual(first['name'], second['name'])
        self.wait_until(lambda: len({k for a, k, _j in ext.log if a == 'open'}) == 2, 'both tabs')
        opens = [(job['tab'], job['foreground'], job['action']['url']) for a, _k, job in ext.log if a == 'open']
        self.assertTrue(all(foreground is False for _t, foreground, _u in opens))
        gate.set()
        self.wait_until(lambda: all(r['status'] == 'completed' for r in self.runs()), 'both done')
        first_navigations = [job['action'].get('url') for a, k, job in ext.log if a == 'open' and k == first['tab']]
        self.assertEqual(first_navigations, ['https://lecture.example/'])
        self.assertTrue(all(job.get('tab') in (first['tab'], second['tab']) for _a, _k, job in ext.log))

    def test_background_setting_off_opens_in_front(self):
        ext = self.ext()
        self.start([{'action': 'done', 'answer': 'Готово: 5.'}], env=cfg_env(background=False))
        self.wait_finished()
        self.assertTrue([job for a, _k, job in ext.log if a == 'open'][0]['foreground'])

    def test_tab_and_parallel_limits(self):
        self.ext()
        env = cfg_env(maxTabs=2, maxParallel=1)
        hold = threading.Event()
        self.start(lambda *_a: (hold.wait(3), {'action': 'done', 'answer': 'Готово: 1.'})[1], env=env)
        busy = self.start([{'action': 'wait'}], env=env, url='https://b.example/')
        self.assertFalse(busy['ok'])
        self.assertIn('максимум 1', busy['error'])
        hold.set()
        self.wait_finished()
        env = cfg_env(maxTabs=2, maxParallel=2)
        second = self.start([{'action': 'done', 'answer': 'Готово: 2.'}], env=env, url='https://b.example/')
        self.assertTrue(second['ok'])
        self.wait_finished()
        third = self.start([{'action': 'wait'}], env=env, url='https://c.example/')
        self.assertFalse(third['ok'])
        self.assertIn('максимум 2', third['error'])
        reuse = self.start([{'action': 'done', 'answer': 'Готово: 3.'}], env=env, tab=second['tab'], task='ещё раз', url=None)
        self.assertTrue(reuse['ok'], reuse)
        self.assertEqual(reuse['tab'], second['tab'])
        self.assertFalse(self.start([{'action': 'wait'}], env=env, tab='nope', task='x', url=None)['ok'])

    def test_tabs_list_hides_foreign_tabs_unless_allowed_and_asked(self):
        self.ext()
        self.start([{'action': 'done', 'answer': 'Готово: 1.'}], env=cfg_env())
        run = self.wait_finished()
        plain = self.tool('browse_tabs')
        self.assertTrue(plain['ok'], plain)
        self.assertEqual([row['tab'] for row in plain['tabs']], [run['tab']])
        self.assertEqual(plain['others_hidden'], 1)
        self.assertEqual(plain['tabs'][0]['busy'], 'свободна')
        self.assertNotIn('SECRET', json.dumps(plain))
        denied = self.tool('browse_tabs', {'others': True}, env=cfg_env(viewOthers=False))
        self.assertIn('others_note', denied)
        self.assertEqual(len(denied['tabs']), 1)
        allowed = self.tool('browse_tabs', {'others': True}, env=cfg_env(viewOthers=True))
        keys = {row['tab']: row for row in allowed['tabs']}
        self.assertIn('chrome:501', keys)
        self.assertFalse(keys['chrome:501']['own'])
        self.assertTrue(keys['chrome:501']['audible'])
        self.assertNotIn('SECRET', json.dumps(allowed))
        self.assertIn('только просмотр', keys['chrome:501']['busy'])

    def test_tabs_list_shows_what_each_tab_is_doing(self):
        self.ext()
        hold = threading.Event()
        started = self.start(lambda *_a: (hold.wait(3), {'action': 'done', 'answer': 'Готово: 1.'})[1])
        self.wait_until(lambda: self.exts[0].tabs, 'tab opened')
        row = self.tool('browse_tabs')['tabs'][0]
        self.assertIn('шаг 0 из', row['busy'])
        self.assertEqual(row['run'], started['id'])
        status = self.tool('browse_status')
        self.assertEqual(status['active'][0]['id'], started['id'])
        self.assertEqual(self.tool('browse_status', {'id': started['tab']})['run']['id'], started['id'])
        hold.set()
        self.wait_finished()

    def test_closed_tab_is_noticed_from_the_extension_report(self):
        ext = self.ext()
        self.start([{'action': 'done', 'answer': 'Готово: 1.'}])
        run = self.wait_finished()
        ext.tabs.clear()
        self.wait_until(lambda: not b._tabs[run['tab']]['open'], 'tab closed')
        self.assertEqual(b.status()['tabs'], [])

    def test_extension_restart_is_adopted_from_owned_report(self):
        self.ext()
        self.poll(owned=[{'tab': 'abc123', 'id': 9, 'name': 'Джарвис-1 · лекция'}])
        tabs = b.status()['tabs']
        self.assertEqual(tabs[0]['tab'], 'abc123')
        self.assertEqual(tabs[0]['name'], 'Джарвис-1 · лекция')

    def test_stop_by_run_or_tab_and_ambiguity(self):
        self.ext()
        env = cfg_env(maxParallel=2, maxTabs=3)
        hold = threading.Event()
        slow = lambda *_a: (hold.wait(3), {'action': 'done', 'answer': 'Готово: 1.'})[1]
        one = self.start(slow, env=env, url='https://a.example/')
        two = self.start(slow, env=env, url='https://b.example/')
        self.assertIn('укажите id', self.tool('browse_stop')['error'])
        self.assertFalse(self.tool('browse_stop', {'id': 'zzz'})['ok'])
        stopped = self.tool('browse_stop', {'id': one['id']})
        self.assertEqual(stopped['stopped'], [one['id']])
        self.assertEqual(b._runs[one['id']]['status'], 'stopped')
        self.assertEqual(b._runs[two['id']]['status'], 'running')
        by_tab = self.tool('browse_stop', {'id': two['tab'], 'close_tab': True})
        self.assertEqual(by_tab['stopped'], [two['id']])
        self.assertEqual(by_tab['closed_tabs'], [two['tab']])
        self.assertNotIn(two['tab'], self.exts[0].tabs)
        hold.set()
        self.assertEqual(self.tool('browse_stop')['stopped'], [])

    def test_waiting_runs_need_an_id_to_reply(self):
        self.ext()
        env = cfg_env(maxParallel=2, maxTabs=3)
        for url in ('https://a.example/', 'https://b.example/'):
            self.start([{'action': 'ask', 'question': 'Что именно? ' + url}], env=env, url=url)
        self.wait_until(lambda: len([r for r in self.runs() if (r.get('question') or {}).get('message_id')]) == 2, 'two questions')
        ambiguous = self.tool('browse_reply', {'text': 'да'})
        self.assertIn('несколько', ambiguous['error'])
        first = self.runs()[0]
        self.assertIn('Принял', b.claim_reply(7, 'вариант 1', first['question']['message_id']))
        self.assertTrue(self.tool('browse_reply', {'text': 'стоп', 'id': self.runs()[1]['id']})['stopped'])


class BrowseScreenshotTests(Base):
    def make_tab(self):
        self.ext()
        self.start([{'action': 'done', 'answer': 'Готово: 1.'}])
        return self.wait_finished()

    def test_screenshot_goes_to_telegram_and_chat_and_is_not_kept(self):
        run = self.make_tab()
        shot = self.tool('browse_screenshot', {'tab': run['tab']})
        self.assertTrue(shot['ok'], shot)
        self.assertTrue(shot['sent_to_telegram'])
        self.assertEqual(self.photos[0][0], 7)
        self.assertEqual(self.photos[0][1], JPEG)
        self.assertIn('Снимок', self.photos[0][2])
        self.assertEqual(shot['_image']['media_type'], 'image/jpeg')
        self.assertNotIn(SHOT['image'], json.dumps({k: v for k, v in shot.items() if k != '_image'}))
        for path in Path(self.tmp.name).rglob('*'):
            if path.is_file():
                self.assertNotIn(SHOT['image'].encode(), path.read_bytes(), path)
                self.assertNotIn(JPEG, path.read_bytes(), path)
        self.assertEqual(self.exts[0].log[-1][0], 'capture')
        self.assertNotIn('open', [entry[0] for entry in self.exts[0].log[-1:]])
        by_run_id = self.tool('browse_screenshot', {'tab': run['id'], 'send': 'telegram'})
        self.assertTrue(by_run_id['sent_to_telegram'])
        self.assertNotIn('_image', by_run_id)
        only_chat = self.tool('browse_screenshot', {'send': 'chat'})
        self.assertIn('_image', only_chat)
        self.assertEqual(len(self.photos), 2)
        blind = self.tool('browse_screenshot', {'send': 'both'}, env={**cfg_env(), 'vision': False})
        self.assertNotIn('_image', blind)
        self.assertIn('chat_note', blind)

    def test_telegram_can_be_switched_off(self):
        run = self.make_tab()
        shot = self.tool('browse_screenshot', {'tab': run['tab']}, env=cfg_env(sendShots=False))
        self.assertFalse(shot['sent_to_telegram'])
        self.assertIn('выключена', shot['telegram_note'])
        self.assertEqual(self.photos, [])
        nowhere = self.tool('browse_screenshot', {'tab': run['tab']}, chat_id=None)
        self.assertFalse(nowhere['sent_to_telegram'])

    def test_foreign_tab_needs_the_setting_and_an_explicit_request(self):
        self.make_tab()
        off = self.tool('browse_screenshot', {'tab': 'chrome:501', 'others': True}, env=cfg_env(viewOthers=False))
        self.assertFalse(off['ok'])
        self.assertIn('выключен', off['error'])
        silent = self.tool('browse_screenshot', {'tab': 'chrome:501'}, env=cfg_env(viewOthers=True))
        self.assertFalse(silent['ok'])
        self.assertIn('явной просьбе', silent['error'])
        bad = self.tool('browse_screenshot', {'tab': 'chrome:abc', 'others': True}, env=cfg_env(viewOthers=True))
        self.assertFalse(bad['ok'])
        calls = len([entry for entry in self.exts[0].log if entry[0] == 'capture'])
        self.assertEqual(calls, 0)
        ok = self.tool('browse_screenshot', {'tab': 'chrome:501', 'others': True}, env=cfg_env(viewOthers=True))
        self.assertTrue(ok['ok'], ok)
        job = [entry[2] for entry in self.exts[0].log if entry[0] == 'capture'][0]
        self.assertTrue(job['others'])
        self.assertFalse(job['activate'])

    def test_activate_fallback_only_for_own_tabs_and_follows_the_setting(self):
        run = self.make_tab()
        self.tool('browse_screenshot', {'tab': run['tab']}, env=cfg_env(bgFallback=True))
        self.tool('browse_screenshot', {'tab': run['tab']}, env=cfg_env(bgFallback=False))
        jobs = [entry[2] for entry in self.exts[0].log if entry[0] == 'capture']
        self.assertEqual([job['activate'] for job in jobs], [True, False])

    def test_unknown_tab_and_extension_errors_are_clear(self):
        self.make_tab()
        self.assertIn('browse_tabs', self.tool('browse_screenshot', {'tab': 'zzz'})['error'])
        self.exts[0].tabs.clear()
        gone = self.tool('browse_screenshot', {'tab': list(b._tabs)[0]})
        self.assertFalse(gone['ok'])

    def test_capture_result_is_validated(self):
        self.poll()
        out = []
        b._tabs['t1'] = {'key': 't1', 'name': 'x', 'open': True, 'created': time.time(), 'confirmed': True}
        threading.Thread(target=lambda: out.append(b.capture_tab('t1', b.config(None), False)), daemon=True).start()
        job = self.job()
        self.assertEqual(job['action'], {'action': 'capture'})
        self.assertEqual(self.reply(job, {**SHOT, 'width': 99999})[0], 400)
        self.assertEqual(self.reply(job, {**SHOT, 'image': base64.b64encode(b'GIF89a').decode()})[0], 400)
        self.assertEqual(self.reply(job, {**SHOT, 'via': 'x', 'url': 'https://a.example/?token=SECRET'})[0], 200)
        self.wait_until(lambda: out, 'capture result')
        self.assertTrue(out[0]['ok'])
        self.assertEqual(out[0]['url'], 'https://a.example/')


class BrowseLegacyExtensionTests(Base):
    def test_old_extension_works_single_tab_and_new_features_explain_update(self):
        self.ext(version='0.5.1', caps=('browse',))
        self.assertFalse(b._tabs_capable_locked())
        hold = threading.Event()
        first = self.start(lambda *_a: (hold.wait(3), {'action': 'done', 'answer': 'Готово: 1.'})[1])
        self.assertTrue(first['ok'], first)
        self.assertIn('старое', first['warnings'][0])
        self.assertFalse(first['in_background_tab'])
        second = self.start([{'action': 'wait'}], url='https://b.example/')
        self.assertFalse(second['ok'])
        self.assertIn(b.TABS_VERSION_TEXT, second['error'])
        self.assertIn(b.TABS_VERSION_TEXT, self.tool('browse_start', {'task': 'x', 'tab': 'abc'})['error'])
        listing = self.tool('browse_tabs')
        self.assertIn(b.TABS_VERSION_TEXT, listing['note'])
        shot = self.tool('browse_screenshot', {'tab': first['tab']})
        self.assertFalse(shot['ok'])
        self.assertIn(b.TABS_VERSION_TEXT, shot['error'])
        hold.set()
        self.wait_finished()
        self.assertEqual(self.photos, [])

    def test_new_capability_without_version_is_treated_as_old(self):
        self.ext(version='', caps=('browse', 'browse-tabs'))
        self.assertFalse(b._tabs_capable_locked())

    def test_old_extension_still_obeys_action_limit(self):
        self.ext(version='0.5.1', caps=('browse',))
        self.start(lambda *_a: {'action': 'wait'}, max_actions=3)
        run = self.wait_finished()
        self.assertEqual(run['limit'], 'steps')
        self.assertEqual(run['steps'], 3)


class BrowseIntegrationTests(unittest.TestCase):
    def test_catalog_toggle_group_voice_and_executor(self):
        import jarvis
        import tool_groups
        off, on = {'telegramSkills': {'web_browse': False}}, {'telegramSkills': {'web_browse': True}}
        self.assertIn('web_browse', {s['id'] for s in jarvis.assistant_skills_catalog()})
        skill = [s for s in jarvis.assistant_skills_catalog() if s['id'] == 'web_browse'][0]
        self.assertEqual(skill['risk'], 'danger')
        self.assertFalse(skill['default'])
        self.assertEqual(set(skill['tools']), b.TOOL_NAMES)
        self.assertFalse(b.TOOL_NAMES & {t['name'] for t in jarvis._assistant_tool_list(off, False)})
        self.assertTrue(b.TOOL_NAMES <= {t['name'] for t in jarvis._assistant_tool_list(on, False)})
        self.assertEqual(tool_groups.unassigned(jarvis._assistant_tool_list(on, False)), [])
        for name in b.TOOL_NAMES:
            self.assertEqual(tool_groups.group_of(name), 'browse')
        self.assertTrue(b.TOOL_NAMES <= jarvis._owner_only_tools())
        self.assertIn('browse', tool_groups.pick('зайди на https://kontur.ru/ и найди цены'))
        self.assertIn('browse', tool_groups.pick('пришли скриншот второй вкладки'))
        self.assertIn('browse', tool_groups.pick('что сейчас открыто в браузере'))
        self.assertNotIn('browse', tool_groups.pick('какая погода завтра'))
        self.assertEqual(b.prompt_section(off['telegramSkills']), '')
        text = b.prompt_section(on['telegramSkills'])
        for marker in ('browse_reply', 'browse_tabs', 'browse_screenshot', 'browse_continue', 'не останавливай'):
            self.assertIn(marker, text)
        self.assertEqual(b.voice_payload(off['telegramSkills'])['tools'], [])
        self.assertEqual({t['name'] for t in b.voice_payload(on['telegramSkills'])['tools']}, b.TOOL_NAMES)
        for name in ('browse_start', 'browse_tabs', 'browse_screenshot', 'browse_status', 'browse_stop', 'browse_continue'):
            self.assertFalse(jarvis.execute_assistant_tool(name, {'task': 'https://kontur.ru/'}, off, '')['ok'])
        with open('index (9).html', encoding='utf-8') as handle:
            page = handle.read()
        for marker in ('loadBrowseTools', '/api/browse/tool', 'BROWSE_AGENT_TOOLS', "startsWith('browse_')", 'output.background',
                       'download-pc-extension', 'Скачайте расширение 0.6.0', "name === 'study_join'", '/api/study/join',
                       'BrowseBlock', 'browseSettings', '/api/browse/status', "post('shot'", "data-testid={'browse-' + key}"):
            self.assertIn(marker, page)
        gitignore = Path('.gitignore').read_text()
        self.assertIn('jarvis_browse.json', gitignore)
        self.assertIn('"jarvis_browse.json"', Path('jarvis.py').read_text(encoding='utf-8'))

    def test_vision_adapter_passes_image_and_reports_cost(self):
        import jarvis
        shot = SHOT.copy()
        with patch.object(jarvis, 'load_app_data', return_value={}), \
             patch.object(jarvis, '_ai_conf', return_value=('openai', 'key', 'gpt-test', '', '', 'main')), \
             patch.object(jarvis, '_openai_step', return_value={'content': '{"action":"wait"}', 'usage': {}}) as api, \
             patch.object(jarvis, '_log_call'), \
             patch.object(jarvis.ai_usage, 'priced_usd', return_value=0.25):
            self.assertEqual(jarvis._browse_decide('system', {}, shot), {'action': 'wait'})
            self.assertIn(shot['image'], api.call_args.args[3][1]['content'][1]['image_url']['url'])
            self.assertEqual(jarvis._log_call.call_args.args[3], 'browse')
            self.assertEqual(jarvis._pop_vision_cost(), (True, 0.25))
            self.assertIsNone(jarvis._pop_vision_cost())
        response = Mock(ok=True)
        response.json.return_value = {'content': [{'type': 'text', 'text': '{"action":"done","answer":"1000"}'}], 'usage': {}}
        with patch.object(jarvis, 'load_app_data', return_value={}), \
             patch.object(jarvis, '_ai_conf', return_value=('claude', 'key', 'claude-test', '', '', 'main')), \
             patch.object(jarvis.requests, 'post', return_value=response), \
             patch.object(jarvis, '_log_call'):
            self.assertEqual(jarvis._browse_decide('system', {}, shot)['answer'], '1000')
            self.assertEqual(jarvis._pop_vision_cost(), (True, None))

    def test_browse_start_releases_the_chat_turn(self):
        import jarvis
        calls = []

        def post(url, **kwargs):
            body = kwargs.get('json') or {}
            calls.append(body.get('tools'))
            resp = Mock(ok=True)
            if len(calls) == 1:
                resp.json.return_value = {
                    'content': [{'type': 'tool_use', 'id': 't1', 'name': 'browse_start',
                                 'input': {'task': 'цены', 'url': 'https://kontur.ru/'}}],
                    'usage': {}, 'stop_reason': 'tool_use'}
            else:
                self.assertNotIn('tools', body)
                resp.json.return_value = {'content': [{'type': 'text', 'text': 'Смотрю сайт в фоне.'}],
                                          'usage': {}, 'stop_reason': 'end_turn'}
            return resp

        app = {'telegramSkills': {'web_browse': True}, 'settings': {}}
        with patch.object(jarvis.requests, 'post', side_effect=post), \
             patch.object(jarvis, 'execute_assistant_tool', return_value={'ok': True, 'started': True, 'background': True}), \
             patch.object(jarvis, '_log_call'):
            answer, _links = jarvis._assistant_loop_claude(
                [{'role': 'user', 'content': 'Зайди на https://kontur.ru/'}], 'key', 'claude-test', app, '', False)
        self.assertEqual(answer, 'Смотрю сайт в фоне.')
        self.assertEqual(len(calls), 2)

    def test_study_join_opens_the_current_lesson(self):
        import jarvis
        import tool_groups
        from datetime import datetime
        now = datetime(2026, 11, 19, 18, 0, tzinfo=jarvis.MSK)
        lessons = [
            {'date': '2026-11-19', 'pair': '6', 'start': '17:20', 'end': '18:50', 'subject': 'Риски',
             'link': 'https://telemost.yandex.ru/j/1?token=SECRET'},
            {'date': '2026-11-19', 'pair': '7', 'start': '19:00', 'end': '20:30', 'subject': 'Позже',
             'link': 'https://example.com/later'},
        ]
        self.assertEqual(jarvis.study_current_lesson(lessons, now)[1], 'current')
        self.assertEqual(jarvis.study_current_lesson(lessons, datetime(2026, 11, 19, 16, 0, tzinfo=jarvis.MSK))[0]['subject'], 'Риски')
        self.assertIsNone(jarvis.study_current_lesson(lessons, datetime(2026, 11, 19, 21, 0, tzinfo=jarvis.MSK))[0])
        self.assertIn('study', tool_groups.pick('подключи на пару сейчас'))
        with patch.object(jarvis.browse_skill, 'skill_on', return_value=True), \
             patch.object(jarvis, 'study_lessons', return_value={'lessons': lessons}), \
             patch.object(jarvis, 'now_msk', return_value=now), \
             patch.object(jarvis.browse_skill, 'open_page', return_value={'ok': True, 'title': 'Телемост'}) as opened:
            result = jarvis.study_join()
        self.assertTrue(result['ok'])
        self.assertEqual(result['relation'], 'current')
        self.assertEqual(opened.call_args.args[0], lessons[0]['link'])
        self.assertNotIn('SECRET', json.dumps(result, ensure_ascii=False))
        with patch.object(jarvis.browse_skill, 'skill_on', return_value=False):
            self.assertFalse(jarvis.study_join()['ok'])


class BrowseEndToEndTests(Base):
    """Ход ассистента с подменой ответов модели и Telegram API: старт задания, итог, скриншот, второй ход."""

    def test_assistant_turn_starts_background_task_then_sends_screenshot(self):
        import jarvis
        import tg_bot
        self.ext()
        app = {'telegramSkills': {'web_browse': True}, 'settings': {}, 'browseSettings': {'maxActions': 150, 'defaultActions': 40}}
        sent_text, sent_photos, claude_turns, vision_calls = [], [], [], []

        def fake_post(url, **kwargs):
            body = kwargs.get('json') or {}
            resp = Mock(ok=True, status_code=200)
            if str(body.get('system', '')).startswith('Ты управляешь реальной вкладкой'):
                vision_calls.append(body)
                steps = len(vision_calls)
                answer = {'action': 'click', 'x': 20, 'y': 20, 'seen': 'меню'} if steps == 1 else {'action': 'done', 'answer': 'Курс 1000 ₽.'}
                resp.json.return_value = {'content': [{'type': 'text', 'text': json.dumps(answer)}], 'usage': {}, 'stop_reason': 'end_turn'}
                return resp
            claude_turns.append(body)
            n = len(claude_turns)
            if n == 1:
                block = [{'type': 'tool_use', 'id': 'a', 'name': 'browse_start',
                          'input': {'task': 'найти цену', 'url': 'https://kontur.ru/', 'max_actions': 120, 'name': 'цены'}}]
                stop = 'tool_use'
            elif n == 2:
                block, stop = [{'type': 'text', 'text': 'Смотрю в отдельной вкладке.'}], 'end_turn'
            elif n == 3:
                tab = list(b._tabs)[0]
                block = [{'type': 'tool_use', 'id': 'b', 'name': 'browse_screenshot', 'input': {'tab': tab}}]
                stop = 'tool_use'
            else:
                block, stop = [{'type': 'text', 'text': 'Вот снимок.'}], 'end_turn'
            resp.json.return_value = {'content': block, 'usage': {}, 'stop_reason': stop}
            return resp

        def fake_api(token, method, payload=None, files=None, timeout=30):
            if method == 'sendPhoto':
                sent_photos.append((payload['chat_id'], files['photo'][1]))
            return {'message_id': 5}

        def fake_send_text(token, chat_id, text, *a, **k):
            sent_text.append((chat_id, text))
            return [900 + len(sent_text)]

        conf = ('claude', 'key', 'claude-sonnet-5', '', '', 'main')
        with patch.object(jarvis.requests, 'post', side_effect=fake_post), \
             patch.object(jarvis, 'load_app_data', return_value=app), \
             patch.object(jarvis, '_ai_conf', return_value=conf), \
             patch.object(jarvis, 'get_token', return_value='tok'), \
             patch.object(tg_bot, 'api', side_effect=fake_api), \
             patch.object(tg_bot, 'send_text', side_effect=fake_send_text), \
             patch.object(jarvis, '_log_call'), \
             patch.object(jarvis, '_chat_role', return_value='owner'), \
             patch.object(jarvis, '_turn_role', return_value='owner'), \
             patch.object(jarvis.tg_user, 'is_owner_chat', return_value=True):
            ctx = tg_bot.Ctx('tok', 7, 1)
            tg_bot.set_ctx(ctx)
            try:
                answer, _links = jarvis._assistant_loop_claude([{'role': 'user', 'content': 'Открой kontur.ru в новой вкладке'}], 'key', 'claude-sonnet-5', app, '', False)
                self.assertEqual(answer, 'Смотрю в отдельной вкладке.')
                run = self.wait_finished()
                self.assertEqual(run['status'], 'completed')
                self.assertEqual(run['max_steps'], 120)
                self.assertIn('Джарвис-', run['name'])
                for _ in range(100):
                    if any('1000' in text for _c, text in sent_text):
                        break
                    time.sleep(.02)
                self.assertTrue(any('1000' in text for _c, text in sent_text))
                self.assertNotIn('1000', json.dumps(claude_turns[0]))
                answer, _links = jarvis._assistant_loop_claude([{'role': 'user', 'content': 'Пришли скриншот вкладки'}], 'key', 'claude-sonnet-5', app, '', False)
            finally:
                tg_bot.set_ctx(None)
        self.assertEqual(answer, 'Вот снимок.')
        self.assertEqual(sent_photos, [(7, JPEG)])
        last = claude_turns[-1]['messages'][-1]['content'][0]['content']
        self.assertTrue(any(part.get('type') == 'image' for part in last if isinstance(part, dict)))
        self.assertEqual(len(vision_calls), 2)
        for path in Path(self.tmp.name).rglob('*'):
            if path.is_file():
                self.assertNotIn(SHOT['image'].encode(), path.read_bytes())

    def test_disabled_skill_removes_tools_from_the_model_request(self):
        import jarvis
        seen = []

        def fake_post(url, **kwargs):
            seen.append(kwargs['json'].get('tools') or [])
            resp = Mock(ok=True, status_code=200)
            resp.json.return_value = {'content': [{'type': 'text', 'text': 'Ок'}], 'usage': {}, 'stop_reason': 'end_turn'}
            return resp

        for flag, expect in ((False, False), (True, True)):
            app = {'telegramSkills': {'web_browse': flag}, 'settings': {}}
            with patch.object(jarvis.requests, 'post', side_effect=fake_post), patch.object(jarvis, '_log_call'):
                jarvis._assistant_loop_claude([{'role': 'user', 'content': 'привет'}], 'key', 'claude-test', app, '', False)
            names = {t['name'] for t in seen[-1]}
            self.assertEqual(bool(b.TOOL_NAMES & names), expect)
            self.assertEqual(b.TOOL_NAMES <= names, expect)


if __name__ == '__main__':
    unittest.main()
