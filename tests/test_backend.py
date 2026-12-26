"""Backend tests: run with  python -m unittest discover -s tests -v"""
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'backend'))
ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
from ctrlspace import create_app  # noqa: E402
from ctrlspace.services import auth, demo, ingest, proxy  # noqa: E402
from ctrlspace.api import COOKIE as COOKIE_NAME
from ctrlspace.services.assistant import Provider, ProviderError  # noqa: E402
from ctrlspace.services.search import INDEX, tokens  # noqa: E402

PW = 'FlameSpread2026'


class FakeProvider(Provider):
    name = 'fake'

    def __init__(self, reply=None, exc=None):
        self.reply, self.exc, self.calls = reply, exc, []

    def generate(self, system, user):
        self.calls.append(user)
        if self.exc:
            raise self.exc
        return self.reply(user) if callable(self.reply) else self.reply


def make(provider=None, ntrs=None, **cfg):
    tmp = tempfile.mkdtemp()
    app = create_app({'DATABASE': ':memory:', 'STORAGE_DIR': os.path.join(tmp, 'orig'), **cfg}, provider=provider, ntrs_client=ntrs)
    return app, app.test_client()


def signup(c, email='a@example.com', name='Ada'):
    r = c.post('/api/auth/register', json={'email': email, 'name': name, 'password': PW})
    assert r.status_code == 201, r.get_json()
    return r


def make_admin(app, c, email='admin@example.com'):
    signup(c, email, 'Admin')
    app.extensions['db'].execute("UPDATE users SET role='admin' WHERE email=?", (email,))
    app.extensions['db'].commit()


class DemoAccounts(unittest.TestCase):
    """Every demo visitor gets a private temporary account; ordinary accounts must be unaffected."""
    QUESTION = 'What is the oxygen margin of safety for PMMA rods?'
    NOTE_REPORT = '20150019858'

    def setUp(self):
        auth.LIMITER.reset()
        self.app, self.anon = make()
        self.db = self.app.extensions['db']

    def client(self, ip='10.0.0.1'):
        c = self.app.test_client()
        c.environ_base['REMOTE_ADDR'] = ip
        return c

    def visitor(self, ip='10.0.0.1'):
        c = self.client(ip)
        r = c.post('/api/auth/demo', json={})
        self.assertEqual(r.status_code, 200, r.get_json())
        c.uid = r.get_json()['user']['id']
        return c

    def real(self, email='a@example.com'):
        c = self.client('10.0.0.9')
        c.uid = signup(c, email).get_json()['user']['id']
        return c

    def scalar(self, sql, *args):
        return self.db.execute(sql, args).fetchone()[0]

    def legacy(self, password='Demo@12345'):
        """The old shared account exactly as earlier versions created it."""
        cur = self.db.execute('INSERT INTO users (email,name,pw_hash,role,created_at,is_demo) VALUES (?,?,?,?,?,1)',
                              (demo.LEGACY_EMAIL, 'Demo Student', auth.hash_password(password), 'user', '2026-01-01T00:00:00+00:00'))
        self.db.commit()
        return cur.lastrowid

    def test_new_demo_visitors_do_not_see_the_old_shared_accounts_posts(self):
        old = self.legacy()
        real = self.real()
        add = lambda uid, parent, title: self.db.execute(
            'INSERT INTO posts (room_id,user_id,parent_id,title,body,ref_kind,ref_id,created_at) VALUES (?,?,?,?,?,?,?,?)',
            ('saffire', uid, parent, title, title or 'reply', 'report', self.NOTE_REPORT, '2026-01-02T00:00:00+00:00')).lastrowid
        lonely = add(old, None, 'OLD-lonely')
        answered = add(old, None, 'OLD-answered')
        add(real.uid, answered, None)
        other = add(real.uid, None, 'REAL-thread')
        add(old, other, None)
        self.db.commit()
        dump = lambda: [tuple(r) for t in ('posts', 'users') for r in self.db.execute(f'SELECT * FROM {t} WHERE id<=?', (99 if t == 'posts' else real.uid,))]
        before = dump()
        v = self.visitor()
        for path in ('/api/rooms/saffire/posts', '/api/community/recent'):
            self.assertNotIn('OLD-', v.get(path).get_data(as_text=True), path)
            self.assertIn('OLD-lonely', real.get(path).get_data(as_text=True), path)
            self.assertIn('OLD-lonely', self.client().get(path).get_data(as_text=True), path)   # signed out: unchanged
        for pid in (lonely, answered):
            self.assertEqual(v.get(f'/api/posts/{pid}').status_code, 404)
            self.assertEqual(v.post(f'/api/posts/{pid}/replies', json={'body': 'x'}).status_code, 404)
            self.assertEqual(real.get(f'/api/posts/{pid}').status_code, 200)
        self.assertEqual(v.get(f'/api/posts/{other}').get_json()['replies'], [])
        self.assertEqual(v.get(f'/api/posts/{other}').get_json()['post']['replies'], 0)
        self.assertEqual(len(real.get(f'/api/posts/{other}').get_json()['replies']), 1)
        threads = lambda c: {r['id']: r['threads'] for r in c.get('/api/rooms').get_json()['items']}['saffire']
        self.assertEqual((threads(v), threads(real)), (1, 3))
        self.assertEqual(dump(), before)

    def test_a_registered_account_with_the_old_address_keeps_its_posts(self):
        real = self.real()
        self.db.execute('UPDATE users SET email=? WHERE id=?', (demo.LEGACY_EMAIL, real.uid))
        self.db.execute("INSERT INTO posts (room_id,user_id,title,body,created_at) VALUES ('saffire',?,'MINE','b','2026-01-02T00:00:00+00:00')", (real.uid,))
        self.db.commit()
        self.assertIn('MINE', self.visitor().get('/api/rooms/saffire/posts').get_data(as_text=True))

    def age(self, uid, hours=25):
        then = (datetime.now(timezone.utc) - timedelta(hours=hours)).replace(microsecond=0).isoformat()
        self.db.execute('UPDATE users SET created_at=? WHERE id=?', (then, uid))
        self.db.commit()

    def room(self):
        return self.anon.get('/api/rooms').get_json()['items'][0]['id']

    def post(self, c, title='Hello there', **extra):
        r = c.post(f'/api/rooms/{self.room()}/posts', json={'title': title, 'body': 'A body that is long enough', **extra})
        self.assertEqual(r.status_code, 201, r.get_json())
        return r.get_json()['id']

    def titles(self, c):
        return [p['title'] for p in c.get(f'/api/rooms/{self.room()}/posts').get_json()['items']]

    def fill(self, c, tag):
        """One of every kind of private data."""
        cid = c.post('/api/collections', json={'name': f'{tag} collection'}).get_json()['id']
        self.assertLess(c.post(f'/api/collections/{cid}/items', json={'kind': 'report', 'id': self.NOTE_REPORT}).status_code, 300)
        self.assertEqual(c.put(f'/api/notes/{self.NOTE_REPORT}', json={'text': f'{tag} secret note'}).status_code, 200)
        eid = c.get('/api/experiments').get_json()['items'][0]['id']
        self.assertEqual(c.put(f'/api/experiment-notes/{eid}', json={'text': f'{tag} experiment note'}).status_code, 200)
        self.assertLess(c.post('/api/saved', json={'kind': 'report', 'id': self.NOTE_REPORT}).status_code, 300)
        self.assertEqual(c.post('/api/assistant/ask', json={'question': self.QUESTION}).status_code, 200)
        conv = c.get('/api/conversations').get_json()['items'][0]['id']
        msgs = c.get(f'/api/conversations/{conv}').get_json()['messages']
        mid = [m['id'] for m in msgs if m['role'] == 'assistant'][0]
        self.assertLess(c.post(f'/api/answers/{mid}/save', json={}).status_code, 300)
        return cid, eid, conv, mid

    # ---- isolation
    def test_each_visitor_gets_a_separate_account_and_keeps_it(self):
        a, b = self.visitor(), self.visitor()
        self.assertNotEqual(a.uid, b.uid)
        self.assertEqual(a.post('/api/auth/demo', json={}).get_json()['user']['id'], a.uid)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM users WHERE is_demo=1'), 2)

    def test_visitor_cannot_read_change_or_delete_another_visitors_data(self):
        a, b = self.visitor(), self.visitor('10.0.0.2')
        cid, eid, conv, mid = self.fill(a, 'ALPHA')
        before = a.get('/api/me/export').get_data(as_text=True)
        for path in ('/api/collections', '/api/notes', '/api/research-notes', '/api/saved', '/api/conversations',
                     '/api/answers/saved', '/api/me/activity', '/api/me/recent', '/api/me/export', '/api/notifications'):
            r = b.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertNotIn('ALPHA', r.get_data(as_text=True), path)
        self.assertEqual(b.get('/api/conversations').get_json()['items'], [])
        self.assertNotIn('ALPHA', b.get(f'/api/experiment-notes/{eid}').get_data(as_text=True))
        for method, path, body in (('get', f'/api/collections/{cid}', None), ('get', f'/api/collections/{cid}/export', None),
                                   ('patch', f'/api/collections/{cid}', {'name': 'taken'}), ('delete', f'/api/collections/{cid}', None),
                                   ('post', f'/api/collections/{cid}/items', {'kind': 'report', 'id': self.NOTE_REPORT}),
                                   ('delete', f'/api/collections/{cid}/items/report/{self.NOTE_REPORT}', None),
                                   ('get', f'/api/conversations/{conv}', None), ('get', f'/api/conversations/{conv}/export', None),
                                   ('delete', f'/api/conversations/{conv}', None), ('post', f'/api/answers/{mid}/save', {}),
                                   ('post', '/api/feedback', {'message_id': mid, 'rating': 'down'}),
                                   ('post', '/api/assistant/ask', {'question': self.QUESTION, 'conversation_id': conv})):
            r = getattr(b, method)(path, **({'json': body} if body is not None else {}))
            self.assertEqual(r.status_code, 404, (method, path, r.get_json()))
        # the same calls on B's own, empty, data leave A untouched
        b.put(f'/api/notes/{self.NOTE_REPORT}', json={'text': ''})
        b.put(f'/api/experiment-notes/{eid}', json={'text': ''})
        b.delete(f'/api/saved/report/{self.NOTE_REPORT}')
        b.delete(f'/api/answers/{mid}/save')
        b.delete('/api/me/activity')
        b.patch('/api/me', json={'name': 'Bee', 'prefs': {'theme': 'light', 'history': False}})
        after = a.get('/api/me/export').get_data(as_text=True)
        strip = lambda s: {k: v for k, v in json.loads(s).items() if k != 'exported_at'}
        self.assertEqual(strip(after), strip(before))

    def test_sessions_are_private(self):
        a, b = self.visitor(), self.visitor('10.0.0.2')
        mine = a.get('/api/me/sessions').get_json()['items']
        self.assertEqual(len(mine), 1)
        self.assertEqual(b.delete('/api/me/sessions/' + mine[0]['id']).status_code, 404)
        self.assertEqual(a.get('/api/me').status_code, 200)
        self.assertEqual(b.post('/api/auth/logout').status_code, 200)
        self.assertEqual(a.get('/api/me').status_code, 200)

    def test_visitor_posts_are_visible_only_to_their_author(self):
        a, b, u = self.visitor(), self.visitor('10.0.0.2'), self.real()
        threads = lambda c: c.get('/api/rooms').get_json()['items'][0]['threads']
        base = threads(self.anon)
        pid = self.post(a, 'ALPHA post', ref_kind='report', ref_id=self.NOTE_REPORT)
        self.assertEqual(a.post(f'/api/posts/{pid}/replies', json={'body': 'ALPHA reply'}).status_code, 201)
        self.assertIn('ALPHA post', self.titles(a))
        self.assertEqual(a.get(f'/api/posts/{pid}').status_code, 200)
        self.assertEqual(threads(a), base + 1)
        for who in (b, u, self.anon):
            self.assertNotIn('ALPHA post', self.titles(who))
            self.assertEqual(threads(who), base)
            self.assertEqual(who.get(f'/api/posts/{pid}').status_code, 404)
            self.assertNotIn('ALPHA', who.get('/api/community/recent').get_data(as_text=True))
            self.assertEqual(who.get(f'/api/users/{a.uid}').status_code, 404)
        for who in (b, u):
            self.assertEqual(who.patch(f'/api/posts/{pid}', json={'title': 'mine now', 'body': 'changed by someone'}).status_code, 404)
            self.assertEqual(who.delete(f'/api/posts/{pid}').status_code, 404)
            self.assertEqual(who.post(f'/api/posts/{pid}/replies', json={'body': 'intrusion'}).status_code, 404)
        self.assertEqual(u.post(f'/api/posts/{pid}/report', json={'reason': 'spam'}).status_code, 404)
        self.assertEqual(a.get(f'/api/posts/{pid}').get_json()['post']['title'], 'ALPHA post')

    def test_visitor_reply_to_a_real_post_stays_private_and_sends_nothing(self):
        u, a = self.real(), self.visitor()
        pid = self.post(u, 'Real thread')
        notes = lambda: self.scalar('SELECT COUNT(*) FROM notifications WHERE user_id=?', u.uid)
        n = notes()
        self.assertEqual(a.post(f'/api/posts/{pid}/replies', json={'body': 'ALPHA private reply'}).status_code, 201)
        self.assertEqual(notes(), n)
        for who, expected in ((a, 1), (u, 0), (self.anon, 0), (self.visitor('10.0.0.2'), 0)):
            d = who.get(f'/api/posts/{pid}').get_json()
            self.assertEqual((len(d['replies']), d['post']['replies']), (expected, expected))
        self.assertEqual(a.post(f'/api/posts/{pid}/report', json={'reason': 'spam'}).status_code, 403)
        self.assertEqual(a.delete(f'/api/posts/{pid}').status_code, 404)

    def test_challenges_are_per_visitor(self):
        a, b = self.visitor(), self.visitor('10.0.0.2')
        ch = a.get('/api/challenges').get_json()['items'][0]['id']
        body = a.get(f'/api/challenges/{ch}').get_json()
        answers = {q['id']: 0 for q in body['questions']}
        self.assertEqual(a.post(f'/api/challenges/{ch}/attempts', json={'answers': answers}).status_code, 201)
        self.assertEqual(len(a.get(f'/api/challenges/{ch}').get_json()['history']), 1)
        self.assertEqual(b.get(f'/api/challenges/{ch}').get_json().get('history', []), [])

    # ---- limits
    def test_one_visitor_cannot_use_up_anothers_limits(self):
        a, b = self.visitor(), self.visitor()          # same network address on purpose
        ch = a.get('/api/challenges').get_json()['items'][0]['id']
        attempt = lambda c: c.post(f'/api/challenges/{ch}/attempts', json={'answers': {}}).status_code
        publish = lambda c: c.post(f'/api/rooms/{self.room()}/posts', json={'title': 'limit', 'body': 'long enough body'}).status_code
        ask = lambda c: c.post('/api/assistant/ask', json={'question': self.QUESTION}).status_code
        for action, limit in ((publish, 10), (attempt, 30), (ask, 20)):
            for _ in range(limit):
                action(a)
            self.assertEqual(action(a), 429)
            self.assertNotEqual(action(b), 429)
        self.assertNotEqual(self.client().post('/api/assistant/ask', json={'question': self.QUESTION}).status_code, 429)

    def test_demo_creation_is_limited_per_address_and_capped(self):
        codes = [self.client().post('/api/auth/demo', json={}).status_code for _ in range(21)]
        self.assertEqual((codes[:20], codes[20]), ([200] * 20, 429))
        self.visitor('10.0.0.2')
        with mock.patch.object(demo, 'MAX_ACTIVE', 21):
            self.assertEqual(self.client('10.0.0.3').post('/api/auth/demo', json={}).status_code, 503)

    # ---- old shared account and reserved addresses
    def test_old_shared_account_cannot_be_reached_and_is_not_modified(self):
        for password in ('Demo@12345', 'SomethingElse123'):
            self.db.execute('DELETE FROM users WHERE email=?', (demo.LEGACY_EMAIL,))
            uid = self.legacy(password)
            token = auth.create_session(self.db, uid, 12)           # a session left over from before
            row = dict(self.db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone())
            for flag in (1, 0):
                self.db.execute('UPDATE users SET is_demo=? WHERE id=?', (flag, uid))
                auth.LIMITER.reset()
                r = self.client().post('/api/auth/login', json={'email': demo.LEGACY_EMAIL, 'password': password})
                self.assertEqual(r.status_code, 401)
                c = self.client()
                c.set_cookie(COOKIE_NAME, token)
                self.assertIsNone(c.get('/api/auth/me').get_json()['user'])
                self.assertEqual(c.get('/api/me').status_code, 401)
                self.assertEqual(self.anon.get(f'/api/users/{uid}').status_code, 404)
            self.db.execute('UPDATE users SET is_demo=1 WHERE id=?', (uid,))
            self.assertEqual(dict(self.db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()), row)

    def test_reserved_addresses_cannot_be_registered_or_signed_in(self):
        for email in (demo.LEGACY_EMAIL, demo.LEGACY_EMAIL.upper(), 'demo-abc@' + demo.DOMAIN, 'x@other.ctrlspace.invalid'):
            auth.LIMITER.reset()
            r = self.client().post('/api/auth/register', json={'email': email, 'name': 'X', 'password': PW})
            self.assertEqual(r.status_code, 422, email)
        a = self.visitor()
        email = self.scalar('SELECT email FROM users WHERE id=?', a.uid)
        for password in ('!', '', 'Demo@12345'):
            self.assertEqual(self.client().post('/api/auth/login', json={'email': email, 'password': password}).status_code, 401)

    def test_demo_account_has_no_password_and_admin_cannot_promote_it(self):
        a = self.visitor()
        self.assertEqual(a.post('/api/me/password', json={'current_password': 'x', 'new_password': PW}).status_code, 403)
        self.assertEqual(a.delete('/api/me', json={'password': 'x'}).status_code, 403)
        adm = self.client('10.0.0.8')
        make_admin(self.app, adm)
        self.assertEqual(adm.post(f'/api/admin/users/{a.uid}', json={'role': 'admin'}).status_code, 404)
        self.assertEqual(adm.post(f'/api/admin/users/{a.uid}/reset-link', json={}).status_code, 403)
        self.assertNotIn(a.uid, [x['id'] for x in adm.get('/api/admin/users').get_json()['items']])

    # ---- expiry and cleanup
    def test_cleanup_removes_only_expired_demo_accounts_and_their_data(self):
        old, fresh, u = self.visitor(), self.visitor('10.0.0.2'), self.real()
        self.fill(old, 'OLD'), self.fill(fresh, 'FRESH'), self.fill(u, 'REAL')
        self.post(old, 'old post'), self.post(u, 'real post')
        legacy = self.legacy()
        self.age(old.uid), self.age(u.uid, 9000), self.age(fresh.uid, 23)
        tables = ('collections', 'notes', 'experiment_notes', 'saved_items', 'conversations', 'saved_answers', 'activity', 'sessions', 'posts', 'notifications')
        count = lambda uid: {t: self.scalar(f'SELECT COUNT(*) FROM {t} WHERE user_id=?', uid) for t in tables}
        keep = {uid: count(uid) for uid in (fresh.uid, u.uid)}
        self.assertEqual(old.get('/api/me').status_code, 401)      # refused even before cleanup runs
        self.assertEqual(demo.purge(self.db), 1)
        self.assertEqual(count(old.uid), {t: 0 for t in tables})
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM users WHERE id IN (?,?,?)', fresh.uid, u.uid, legacy), 3)
        self.assertEqual({uid: count(uid) for uid in keep}, keep)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM messages m LEFT JOIN conversations c ON c.id=m.conversation_id WHERE c.id IS NULL'), 0)
        self.assertEqual(self.db.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_cleanup_never_cascades_into_another_persons_reply(self):
        a, u = self.visitor(), self.real()
        pid = self.post(a)
        self.db.execute('INSERT INTO posts (room_id,user_id,parent_id,body,created_at) VALUES (?,?,?,?,?)',
                        (self.room(), u.uid, pid, 'written by a real person', '2026-01-01T00:00:00+00:00'))
        self.age(a.uid)
        self.assertEqual(demo.purge(self.db), 0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM posts WHERE user_id=?', u.uid), 1)
        self.assertEqual(a.get('/api/me').status_code, 401)

    def test_cleanup_runs_by_itself_on_a_later_request(self):
        a = self.visitor()
        self.age(a.uid)
        self.app.extensions['demo_purged_at'] -= 601
        self.anon.get('/api/health')
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM users WHERE id=?', a.uid), 0)

    # ---- concurrency
    def test_concurrent_visitors_stay_isolated(self):
        visitors = [self.visitor(f'10.1.0.{i}') for i in range(6)]
        failures = []

        def run(i, c):
            try:
                for n in range(4):
                    assert c.post('/api/collections', json={'name': f'v{i}-{n}'}).status_code == 201
                    names = [x['name'] for x in c.get('/api/collections').get_json()['items']]
                    assert names == [f'v{i}-{k}' for k in range(n + 1)], names
                    assert c.get('/api/me').get_json()['user']['id'] == c.uid
            except Exception as e:      # collected so the test thread can report it
                failures.append((i, repr(e)))

        threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(visitors)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(failures, [])


class DemoByEnvironment(unittest.TestCase):
    """Development and production, on a database file that survives a restart."""

    def setUp(self):
        auth.LIMITER.reset()
        self.path = os.path.join(tempfile.mkdtemp(), 't.db')
        os.environ.pop('CTRLSPACE_SEED_DEMO', None)

    def start(self, env, **cfg):
        app = create_app({'DATABASE': self.path, 'ENV': env, 'COOKIE_SECURE': env == 'production', **cfg})
        self.addCleanup(app.extensions['db'].close)
        c = app.test_client()
        c.environ_base['wsgi.url_scheme'] = 'https'
        return app, c

    def test_development_offers_private_demos_and_creates_no_shared_account(self):
        app, c = self.start('development')
        self.assertEqual(app.extensions['db'].execute('SELECT COUNT(*) FROM users').fetchone()[0], 0)
        self.assertEqual(c.post('/api/auth/demo', json={}).status_code, 200)

    def test_production_has_no_demo_and_refuses_accounts_left_from_development(self):
        app, c = self.start('development')
        r = c.post('/api/auth/demo', json={})
        token = r.headers['Set-Cookie'].split(';')[0].split('=', 1)[1]
        app.extensions['db'].execute('INSERT INTO users (email,name,pw_hash,role,created_at,is_demo) VALUES (?,?,?,?,?,1)',
                                     (demo.LEGACY_EMAIL, 'Demo Student', auth.hash_password('Demo@12345'), 'user', '2026-01-01T00:00:00+00:00'))
        app.extensions['db'].commit()
        app, c = self.start('production')
        self.assertEqual(c.post('/api/auth/demo', json={}).status_code, 404)
        self.assertEqual(c.post('/api/auth/login', json={'email': demo.LEGACY_EMAIL, 'password': 'Demo@12345'}).status_code, 401)
        c.set_cookie(COOKIE_NAME, token)
        self.assertEqual(c.get('/api/me').status_code, 401)
        self.assertEqual(app.extensions['db'].execute('SELECT COUNT(*) FROM users').fetchone()[0], 2)   # nothing deleted

    def test_production_opt_in_gives_private_demos_only(self):
        with mock.patch.dict(os.environ, {'CTRLSPACE_SEED_DEMO': 'true'}):
            app, c = self.start('production')
        self.assertEqual(c.post('/api/auth/demo', json={}).status_code, 200)
        self.assertEqual(c.post('/api/auth/login', json={'email': demo.LEGACY_EMAIL, 'password': 'Demo@12345'}).status_code, 401)

    def test_switching_the_demo_off_leaves_registered_users_working(self):
        with mock.patch.dict(os.environ, {'CTRLSPACE_SEED_DEMO': 'true'}):
            app, c = self.start('production')
        self.assertEqual(signup(c, 'kept@example.com').status_code, 201)
        app, c = self.start('production')
        self.assertEqual(c.post('/api/auth/login', json={'email': 'kept@example.com', 'password': 'FlameSpread2026'}).status_code, 200)
        self.assertEqual(c.get('/api/me').status_code, 200)
        self.assertEqual(c.post('/api/collections', json={'name': 'Mine'}).status_code, 201)
        self.assertEqual(c.put('/api/notes/20150019858', json={'text': 'note'}).status_code, 200)
        self.assertEqual(c.post('/api/assistant/ask', json={'question': 'oxygen margin for PMMA rods?'}).status_code, 200)
        self.assertEqual(c.post('/api/rooms/saffire/posts', json={'title': 'Hello', 'body': 'b'}).status_code, 201)
        self.assertEqual(c.get('/api/me/export').status_code, 200)
        self.assertEqual(c.post('/api/auth/logout', json={}).status_code, 200)

    def test_demo_stays_off_unless_explicitly_enabled(self):
        for env, value in (('production', None), ('production', 'TRUE'), ('production', '1'), ('Production', None), ('prod', None), ('', None)):
            extra = {'CTRLSPACE_SEED_DEMO': value} if value else {}
            with mock.patch.dict(os.environ, extra):
                app, c = self.start(env)
            self.assertEqual(c.post('/api/auth/demo', json={}).status_code, 404, (env, value))

    def test_deployment_entry_point_needs_the_opt_in_even_when_env_was_forgotten(self):
        code = ("import sys; sys.path.insert(0, r'%s'); import wsgi; "
                "print(wsgi.app.test_client().post('/api/auth/demo', json={}).status_code)") % ROOT_DIR
        for extra, expected in (({}, '404'), ({'CTRLSPACE_SEED_DEMO': 'true'}, '200')):
            env = {k: v for k, v in os.environ.items() if k not in ('CTRLSPACE_ENV', 'CTRLSPACE_SEED_DEMO')}
            env.update(extra, CTRLSPACE_DATABASE=self.path)
            r = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, cwd=tempfile.mkdtemp())
            self.assertEqual(r.stdout.strip().splitlines()[-1:], [expected], r.stderr[-800:])

    def test_switching_the_demo_off_ends_existing_demo_sessions_at_once(self):
        with mock.patch.dict(os.environ, {'CTRLSPACE_SEED_DEMO': 'true'}):
            app, c = self.start('production')
        r = c.post('/api/auth/demo', json={})
        token = r.headers['Set-Cookie'].split(';')[0].split('=', 1)[1]
        app, c = self.start('production')
        c.set_cookie(COOKIE_NAME, token)
        self.assertEqual(c.get('/api/me').status_code, 401)

    def test_timer_deletes_expired_accounts_with_no_requests_at_all(self):
        app, c = self.start('development', DEMO_PURGE_SECONDS=0.2)
        self.addCleanup(app.extensions['demo_cleaner'].set)
        db = app.extensions['db']
        c.post('/api/auth/demo', json={})
        db.execute("UPDATE users SET created_at='2026-01-01T00:00:00+00:00'")
        db.commit()
        for _ in range(100):
            time.sleep(0.1)
            with app.extensions['db_lock']:
                left = db.execute('SELECT COUNT(*) FROM users').fetchone()[0]
            if not left:
                break
        self.assertEqual(left, 0)

    def test_cleanup_ignores_accounts_that_only_look_temporary(self):
        app, c = self.start('development')
        db = app.extensions['db']
        old = '2026-01-01T00:00:00+00:00'
        rows = [('demo-real@example.com', 'user', 1), ('demo-x@' + demo.DOMAIN, 'user', 0), ('demo-y@' + demo.DOMAIN, 'admin', 1),
                (demo.LEGACY_EMAIL, 'user', 1), ('person@example.com', 'user', 0), ('demo-z@not' + demo.DOMAIN, 'user', 1)]
        for email, role, flag in rows:
            db.execute('INSERT INTO users (email,name,pw_hash,role,created_at,is_demo) VALUES (?,?,?,?,?,?)', (email, 'N', '!', role, old, flag))
        db.commit()
        self.assertEqual(demo.purge(db), 0)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM users').fetchone()[0], len(rows))

    def test_registered_users_are_untouched_by_concurrent_demo_visitors_and_cleanup(self):
        app, _ = self.start('development')
        db = app.extensions['db']

        def client(i):
            c = app.test_client()
            c.environ_base['REMOTE_ADDR'] = f'10.2.0.{i}'
            return c

        u = client(1)
        signup(u)
        u.post('/api/collections', json={'name': 'mine'})
        u.put('/api/notes/20150019858', json={'text': 'keep me'})
        u.post('/api/rooms/saffire/posts', json={'title': 'real post', 'body': 'a body long enough'})
        uid = db.execute("SELECT id FROM users WHERE email='a@example.com'").fetchone()[0]
        tables = ('users', 'collections', 'notes', 'posts', 'activity', 'sessions', 'notifications')
        snap = lambda: {t: [tuple(r) for r in db.execute(f'SELECT * FROM {t} WHERE {"id" if t == "users" else "user_id"}=? ORDER BY rowid', (uid,))] for t in tables}
        before = snap()
        failures = []

        def visit(i):
            try:
                c = client(10 + i)
                assert c.post('/api/auth/demo', json={}).status_code == 200
                for n in range(3):
                    assert c.post('/api/collections', json={'name': f'v{i}-{n}'}).status_code == 201
                    assert c.post('/api/rooms/saffire/posts', json={'title': 'demo post', 'body': 'a body long enough'}).status_code == 201
                c.put('/api/notes/20150019858', json={'text': ''})
                c.delete('/api/me/activity')
            except Exception as e:
                failures.append(repr(e))

        threads = [threading.Thread(target=visit, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(failures, [])
        db.execute("UPDATE users SET created_at='2026-01-01T00:00:00+00:00' WHERE is_demo=1")
        db.commit()
        self.assertEqual(demo.purge(db), 8)
        self.assertEqual(snap(), before)
        self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])


class TrustedProxies(unittest.TestCase):
    """X-Forwarded-For counts only when the connection comes from a listed proxy."""
    PROXY, ALICE, BOB = '10.0.0.5', '203.0.113.10', '203.0.113.20'

    def setUp(self):
        auth.LIMITER.reset()

    def app(self, trusted):
        app, _ = make(TRUSTED_PROXIES=trusted, DEMO_ENABLED=True)
        return app

    def post(self, app, path, data, peer, xff=None):
        headers = {'X-Forwarded-For': xff} if xff else {}
        return app.test_client().post(path, json=data, headers=headers, environ_base={'REMOTE_ADDR': peer}).status_code

    def demo_until_limited(self, app, peer, xff=None):
        codes = [self.post(app, '/api/auth/demo', {}, peer, xff) for _ in range(21)]
        self.assertEqual(codes, [200] * 20 + [429])

    def test_one_visitor_behind_the_proxy_does_not_block_another(self):
        app = self.app(self.PROXY)
        with app.test_client() as c:
            signup(c, 'kept@example.com')
        auth.LIMITER.reset()
        rows = lambda: [tuple(r) for r in app.extensions['db'].execute('SELECT * FROM users WHERE is_demo=0')]
        before = rows()
        good = {'email': 'kept@example.com', 'password': 'FlameSpread2026'}
        self.demo_until_limited(app, self.PROXY, self.ALICE)
        for i in range(10):
            self.post(app, '/api/auth/register', {'email': f'a{i}@x.test', 'name': 'A', 'password': 'short'}, self.PROXY, self.ALICE)
            self.post(app, '/api/auth/login', {'email': f'a{i}@x.test', 'password': 'wrong'}, self.PROXY, self.ALICE)
        self.assertEqual(self.post(app, '/api/auth/register', {}, self.PROXY, self.ALICE), 429)
        self.assertEqual(self.post(app, '/api/auth/login', good, self.PROXY, self.ALICE), 429)
        self.assertEqual(self.post(app, '/api/auth/demo', {}, self.PROXY, self.BOB), 200)
        self.assertEqual(self.post(app, '/api/auth/login', good, self.PROXY, self.BOB), 200)
        self.assertEqual(self.post(app, '/api/auth/register', {'email': 'bob@x.test', 'name': 'Bob', 'password': 'FlameSpread2026'}, self.PROXY, self.BOB), 201)
        self.assertEqual(rows()[:len(before)], before)

    def test_text_added_by_the_visitor_is_ignored(self):
        app = self.app(self.PROXY)
        codes = [self.post(app, '/api/auth/demo', {}, self.PROXY, f'198.51.100.{i}, {self.ALICE}') for i in range(21)]
        self.assertEqual(codes[-1], 429)

    def test_header_from_an_untrusted_peer_is_ignored(self):
        for trusted in ('', self.PROXY):
            auth.LIMITER.reset()
            app = self.app(trusted)
            codes = [self.post(app, '/api/auth/demo', {}, self.ALICE, f'198.51.100.{i}') for i in range(21)]
            self.assertEqual(codes[-1], 429, trusted)

    def test_an_unlisted_proxy_changes_nothing(self):
        app = self.app('10.0.0.99')
        self.demo_until_limited(app, self.PROXY, self.ALICE)
        self.assertEqual(self.post(app, '/api/auth/demo', {}, self.PROXY, self.BOB), 429)

    def test_chains_ranges_and_bad_headers(self):
        seen = []

        def wsgi(environ, start_response):
            seen.append(environ['REMOTE_ADDR'])

        mw = proxy.TrustedProxy(wsgi, proxy.parse_trusted('10.0.0.0/24, ::1'))
        for peer, xff, want in (
                ('10.0.0.5', f'{self.ALICE}, 10.0.0.7', self.ALICE),
                ('::ffff:10.0.0.5', self.ALICE, self.ALICE),
                ('::1', '2001:db8::1', '2001:db8::1'),
                ('10.0.0.5', '', '10.0.0.5'),
                ('10.0.0.5', f'{self.ALICE}, junk', '10.0.0.5'),
                ('10.0.0.5', '10.0.0.8', '10.0.0.5'),
                ('192.0.2.1', self.ALICE, '192.0.2.1')):
            mw({'REMOTE_ADDR': peer, 'HTTP_X_FORWARDED_FOR': xff}, None)
            self.assertEqual(seen[-1], want, (peer, xff))

    def test_one_ipv6_network_counts_as_one_visitor(self):
        app = self.app('')
        codes = [self.post(app, '/api/auth/demo', {}, f'2001:db8:1:2::{i:x}') for i in range(1, 22)]
        self.assertEqual(codes[-1], 429)
        self.assertEqual(self.post(app, '/api/auth/demo', {}, '2001:db8:1:3::1'), 200)

    def test_wide_or_impossible_values_stop_the_app(self):
        for bad in ('0.0.0.0/1', '10.0.0.0/8', '192.168.0.0/16', '2001:db8::/64', '0.0.0.0', '::', '224.0.0.1',
                    '::ffff:10.0.0.5', '10.0.0.5/24', ',', '127.0.0.1;10.0.0.1', '"127.0.0.1"', '127.0.0.1  # proxy'):
            with self.assertRaises(RuntimeError, msg=bad):
                proxy.parse_trusted(bad)
        for good in ('', ' ', '127.0.0.1', '127.0.0.1, ::1', '10.0.0.0/24', '203.0.113.7,'):
            proxy.parse_trusted(good)

    def test_setups_that_look_wrong_are_logged_once(self):
        def warnings(trusted, peer, xff, needle):
            mw = proxy.TrustedProxy(lambda e, s: None, proxy.parse_trusted(trusted))
            with mock.patch.object(proxy.log, 'warning') as w:
                for _ in range(3):
                    mw({'REMOTE_ADDR': peer, **({'HTTP_X_FORWARDED_FOR': xff} if xff else {})}, None)
            self.assertEqual(w.call_count, 1 if needle else 0, (trusted, peer, xff))
            if needle:
                self.assertIn(needle, w.call_args[0][0])
        warnings('', '127.0.0.1', self.ALICE, 'is not set')                 # proxy in front, setting forgotten
        warnings('10.0.0.99', self.PROXY, self.ALICE, 'not in CTRLSPACE')   # wrong address listed
        warnings(self.PROXY, self.PROXY, '', 'no usable')                   # proxy (or Waitress) drops the header
        warnings(self.PROXY, self.PROXY, f'{self.ALICE}:5000', 'no usable')
        warnings(self.PROXY, self.PROXY, self.ALICE, None)                  # correct setup
        warnings(self.PROXY, self.ALICE, '', None)                          # direct request
        warnings('', '127.0.0.1', '', None)                                 # local use

    def test_unsafe_setting_stops_the_app(self):
        for bad in ('*', '0.0.0.0/0', '::/0', 'localhost'):
            with self.assertRaises(RuntimeError, msg=bad):
                self.app(bad)


class HealthAndReports(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make()

    def test_health_and_stats(self):
        h = self.c.get('/api/health').get_json()
        self.assertEqual((h['status'], h['database'], h['indexed_passages']), ('ok', 'ok', 36))
        s = self.c.get('/api/stats').get_json()
        self.assertEqual((s['reports'], s['verified_passages'], s['experiments']), (6, 36, 8))
        self.assertEqual(s['programs'], ['BASS-II', 'Saffire'])

    def test_reports_pagination_sort_filter_search(self):
        r = self.c.get('/api/reports?limit=2&offset=0&sort=title').get_json()
        self.assertEqual((len(r['items']), r['total']), (2, 6))
        self.assertLessEqual(r['items'][0]['title'].lower(), r['items'][1]['title'].lower())
        self.assertTrue(all(x['program'] == 'Saffire' for x in self.c.get('/api/reports?program=Saffire').get_json()['items']))
        hits = [h['id'] for h in self.c.get('/api/reports?q=carbon monoxide').get_json()['items']]
        self.assertEqual(set(hits), {'20240002981', '20150019858'})     # both CO sources, nothing unrelated
        self.assertEqual(self.c.get('/api/reports?q=global equivalence ratio').get_json()['items'][0]['id'], '20150019858')
        self.assertEqual(self.c.get('/api/reports?q=test matrix slide').get_json()['items'][0]['id'], '20240007488')
        for bad in ('limit=0', 'limit=101', 'limit=abc', 'offset=-1', 'sort=evil'):
            self.assertEqual(self.c.get('/api/reports?' + bad).status_code, 422, bad)

    def test_report_detail_never_leaks_raw_metadata(self):
        d = self.c.get('/api/reports/20150019858').get_json()
        self.assertEqual(len(d['passages']), 11)
        self.assertNotIn('raw_metadata', d)
        self.assertNotIn('file_sha256', d)
        self.assertEqual(self.c.get('/api/reports/123').status_code, 400)
        self.assertEqual(self.c.get('/api/reports/99999999').status_code, 404)

    def test_pending_report_hidden_from_public(self):
        con = self.app.extensions['db']
        con.execute("UPDATE reports SET status='pending' WHERE id='20150019858'")
        con.commit()
        INDEX.build(con)
        self.assertEqual(self.c.get('/api/reports/20150019858').status_code, 404)
        self.assertEqual(self.c.get('/api/stats').get_json()['reports'], 5)
        ids = {h['report_id'] for h in self.c.get('/api/search?q=carbon monoxide ppm').get_json()['items']}
        self.assertNotIn('20150019858', ids)

    def test_error_shape_and_request_id(self):
        r = self.c.get('/api/nope', headers={'X-Request-ID': 'abc123'})
        e = r.get_json()['error']
        self.assertEqual((r.status_code, e['code'], e['request_id']), (404, 'not_found', 'abc123'))
        self.assertEqual(r.headers['X-Request-ID'], 'abc123')


class Search(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make()

    def test_normalisation(self):
        self.assertEqual(tokens('Flames'), tokens('flame'))
        self.assertEqual(tokens('O2 airflow'), ['oxygen', 'flow'])
        self.assertIn('extinction', tokens('self-extinguish'))

    def test_ranked_results_and_validation(self):
        r = self.c.get('/api/search?q=radiative quenching low flow').get_json()
        self.assertEqual(r['items'][0]['id'], 'B6')
        scores = [i['score'] for i in r['items']]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(self.c.get('/api/search?q=a').status_code, 422)
        self.assertEqual(self.c.get('/api/search?q=flame&kind=bogus').status_code, 422)
        self.assertTrue(all(i['kind'] == 'hypothesis' for i in self.c.get('/api/search?q=microgravity&kind=hypothesis').get_json()['items']))

    def test_unverified_passages_not_searchable(self):
        con = self.app.extensions['db']
        con.execute("INSERT INTO passages (id,report_id,locator,kind,text,verified,origin,created_at) VALUES "
                    "('X1','20150019858','p. 3','unreviewed','zebra unicorn passage text',0,'auto','t')")
        con.commit()
        INDEX.build(con)
        self.assertEqual(self.c.get('/api/search?q=zebra unicorn').get_json()['total'], 0)


class Assistant(unittest.TestCase):
    Q = 'How does oxygen concentration affect flame spread in microgravity?'

    def ask(self, provider, q=None):
        app, c = make(provider=provider)
        return c.post('/api/ask', json={'question': q or self.Q})

    def test_grounded_answer_and_fabricated_citation_removed(self):
        def reply(user):
            ids = [l.split(']')[0][1:] for l in user.splitlines() if l.startswith('[')]
            return json.dumps({'status': 'answered', 'summary': 'Spread rate rose with oxygen in the MIST tests.',
                               'points': [{'text': 'Rate rose with oxygen.', 'sources': [ids[0], 'Z999']},
                                          {'text': 'Invented claim.', 'sources': ['FAKE1']}], 'limits': 'Only PMMA rods.'})
        r = self.ask(FakeProvider(reply)).get_json()
        self.assertEqual(r['status'], 'answered')
        self.assertEqual(len(r['points']), 1)                     # point with only fake citations dropped
        cit = r['points'][0]['citations']
        self.assertEqual(len(cit), 1)
        self.assertTrue(cit[0]['source_url'].startswith('https://ntrs.nasa.gov/citations/'))
        self.assertIn('2 citation(s) were removed', r['warnings'][0])

    def test_gate_blocks_llm_for_unsupported_questions(self):
        p = FakeProvider('{"status":"answered"}')
        r = self.ask(p, 'What is the best pizza topping in Cairo?').get_json()
        self.assertEqual(r['status'], 'insufficient_evidence')
        self.assertEqual(p.calls, [])                             # hard gate BEFORE any LLM call

    def test_model_says_insufficient(self):
        r = self.ask(FakeProvider('{"status":"insufficient_evidence","points":[],"limits":"No pressure data."}')).get_json()
        self.assertEqual((r['status'], r['reason']), ('insufficient_evidence', 'No pressure data.'))

    def test_bad_json_and_provider_failures_are_honest(self):
        r = self.ask(FakeProvider('Sure! Here is an answer without JSON')).get_json()
        self.assertEqual((r['status'], r['error_code'], r['answer']), ('evidence_only', 'bad_output', None))
        r = self.ask(FakeProvider(exc=ProviderError('upstream_unavailable', 'AI provider could not be reached or timed out.'))).get_json()
        self.assertEqual(r['status'], 'evidence_only')
        self.assertGreaterEqual(len(r['evidence']), 2)

    def test_no_provider_returns_evidence_only(self):
        r = self.ask(None).get_json()
        self.assertEqual((r['status'], r['error_code'], r['provider']), ('evidence_only', 'not_configured', 'none'))

    def test_prompt_contains_only_verified_passages_and_rules(self):
        p = FakeProvider('{"status":"insufficient_evidence","points":[]}')
        self.ask(p)
        self.assertIn('Passages:', p.calls[0])
        self.assertNotIn('unreviewed', p.calls[0].lower().replace('(unreviewed)', 'X'))

    def test_validation(self):
        _, c = make()
        self.assertEqual(c.post('/api/ask', json={'question': 'hi'}).status_code, 422)
        self.assertEqual(c.post('/api/ask', json={'question': 'x' * 401}).status_code, 422)
        self.assertEqual(c.post('/api/ask', json={'question': self.Q, 'top_k': 99}).status_code, 422)
        self.assertEqual(c.post('/api/ask', data='question=hi', content_type='text/plain').status_code, 415)
        self.assertEqual(c.post('/api/ask', data='[1]', content_type='application/json').status_code, 400)

    def test_rate_limit(self):
        _, c = make()
        codes = [c.post('/api/ask', json={'question': self.Q}).status_code for _ in range(21)]
        self.assertEqual(codes[-1], 429)


class Experiments(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make()

    def test_list_and_detail_states(self):
        items = self.c.get('/api/experiments').get_json()['items']
        self.assertEqual(len(items), 8)
        e = self.c.get('/api/experiments/bass2-smmrf').get_json()
        self.assertEqual(e['fields']['pressure']['state'], 'not_reported')
        self.assertIsNone(e['fields']['pressure']['number'])      # missing is never zero
        self.assertEqual(e['fields']['result']['source']['passage_id'], 'B12')
        self.assertEqual(self.c.get('/api/experiments/NOPE!').status_code, 400)
        self.assertEqual(self.c.get('/api/experiments/nope').status_code, 404)

    def test_compare_warnings_units_and_chartable(self):
        r = self.c.post('/api/compare', json={'experiment_ids': ['bass2-mist', 'saffire6-3', 'saffire6-4']}).get_json()
        codes = {w['code'] for w in r['warnings']}
        self.assertTrue({'different_programs', 'missing_values', 'unit_mismatch'} <= codes)
        tests = next(x for x in r['rows'] if x['field'] == 'tests')
        self.assertFalse(tests['numeric_comparable'])
        self.assertIn('size', r['chartable_fields'])
        same = self.c.post('/api/compare', json={'experiment_ids': ['saffire6-3', 'saffire6-4']}).get_json()
        flow = next(x for x in same['rows'] if x['field'] == 'flow')
        self.assertEqual((flow['numeric_comparable'], flow['unit']), (True, 'cm/s'))

    def test_flow_configuration_warning(self):
        r = self.c.post('/api/compare', json={'experiment_ids': ['bass2-rtfs', 'bass2-gel']}).get_json()
        self.assertIn('flow_configuration', {w['code'] for w in r['warnings']})

    def test_compare_validation(self):
        for ids in (['bass2-mist'], ['a', 'b', 'c', 'd', 'e'], ['bass2-mist', 'bass2-mist'], 'x', [1, 2]):
            self.assertEqual(self.c.post('/api/compare', json={'experiment_ids': ids}).status_code, 422, ids)
        r = self.c.post('/api/compare', json={'experiment_ids': ['bass2-mist', 'ghost']})
        self.assertEqual((r.status_code, r.get_json()['error']['details']['missing']), (404, ['ghost']))


class SchemaIntegrity(unittest.TestCase):
    def setUp(self):
        self.app, _ = make()
        self.con = self.app.extensions['db']

    def test_reported_value_requires_source(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("INSERT INTO experiment_fields (experiment_id,field,state,value_text) VALUES ('bass2-mist','x','reported','5')")

    def test_number_requires_unit_and_reported_state(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("INSERT INTO experiment_fields (experiment_id,field,state,value_text,num_value,passage_id) VALUES ('bass2-mist','y','reported','5',5,'B8')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("INSERT INTO experiment_fields (experiment_id,field,state,num_value,num_unit) VALUES ('bass2-mist','z','not_reported',0,'cm')")

    def test_invalid_states_and_ids_rejected(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("INSERT INTO experiment_fields (experiment_id,field,state) VALUES ('bass2-mist','w','guessed')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.con.execute("INSERT INTO reports (id,title,source_url,retrieved_at,created_at) VALUES ('abc','t','u','t','t')")

    def test_seed_is_idempotent(self):
        from ctrlspace.db import seed
        self.assertEqual(seed(self.con, self.app.config['CORPUS']), {'reports': 0, 'passages': 0, 'experiments': 0})


class Auth(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make()

    def test_password_hashing(self):
        h = auth.hash_password(PW)
        self.assertTrue(h.startswith('pbkdf2_sha256$'))
        self.assertTrue(auth.check_password(PW, h))
        self.assertFalse(auth.check_password(PW + 'x', h))
        self.assertFalse(auth.check_password(PW, 'garbage'))

    def test_register_validation_and_duplicates(self):
        r = self.c.post('/api/auth/register', json={'email': 'bad', 'name': '', 'password': 'short'})
        self.assertEqual(set(r.get_json()['error']['details']), {'email', 'name', 'password'})
        self.assertEqual(self.c.post('/api/auth/register', json={'email': 'a@b.co', 'name': 'A', 'password': 'alllowercase1'}).status_code, 422)
        signup(self.c)
        self.assertEqual(self.c.post('/api/auth/register', json={'email': 'A@example.com', 'name': 'B', 'password': PW}).status_code, 409)

    def test_signup_category_saved_and_validated(self):
        r = self.c.post('/api/auth/register', json={'email': 'stu@example.com', 'name': 'Stu', 'password': PW, 'category': 'student'})
        self.assertEqual((r.status_code, r.get_json()['user']['category']), (201, 'student'))
        self.assertEqual(self.c.get('/api/auth/me').get_json()['user']['category'], 'student')
        bad = self.c.post('/api/auth/register', json={'email': 'x@example.com', 'name': 'X', 'password': PW, 'category': 'admin'})
        self.assertEqual((bad.status_code, bad.get_json()['error']['details']), (422, {'category': 'Choose a valid category.'}))
        no_cat = self.c.post('/api/auth/register', json={'email': 'y@example.com', 'name': 'Y', 'password': PW})
        self.assertEqual((no_cat.status_code, no_cat.get_json()['user']['category']), (201, None))  # category stays optional server-side

    def test_session_cookie_flags_and_lifecycle(self):
        r = signup(self.c)
        cookie = r.headers['Set-Cookie']
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Strict', cookie)
        self.assertEqual(self.c.get('/api/auth/me').get_json()['user']['email'], 'a@example.com')
        self.c.post('/api/auth/logout')
        self.assertIsNone(self.c.get('/api/auth/me').get_json()['user'])
        row = self.app.extensions['db'].execute('SELECT token_hash FROM sessions').fetchone()
        self.assertIsNone(row)                                   # server-side session revoked

    def test_login_wrong_password_and_rate_limit(self):
        signup(self.c)
        self.c.post('/api/auth/logout')
        self.assertEqual(self.c.post('/api/auth/login', json={'email': 'a@example.com', 'password': 'Wrong12345X'}).status_code, 401)
        self.assertEqual(self.c.post('/api/auth/login', json={'email': 'nobody@example.com', 'password': 'Wrong12345X'}).get_json()['error']['code'], 'invalid_credentials')
        codes = [self.c.post('/api/auth/login', json={'email': 'a@example.com', 'password': 'x'}).status_code for _ in range(6)]
        self.assertIn(429, codes)

    def test_tokens_stored_hashed(self):
        r = signup(self.c)
        token = r.headers['Set-Cookie'].split('cs_session=')[1].split(';')[0]
        stored = self.app.extensions['db'].execute('SELECT token_hash FROM sessions').fetchone()[0]
        self.assertNotEqual(stored, token)
        self.assertEqual(stored, auth.tok_hash(token))


class CollectionsAndNotes(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make()

    def test_requires_login(self):
        self.assertEqual(self.c.get('/api/collections').status_code, 401)
        self.assertEqual(self.c.put('/api/notes/20150019858', json={'text': 'x'}).status_code, 401)

    def test_crud_export_and_isolation(self):
        signup(self.c)
        col = self.c.post('/api/collections', json={'name': 'Reading'}).get_json()
        self.assertEqual(self.c.post('/api/collections', json={'name': 'Reading'}).status_code, 409)
        self.assertEqual(self.c.post(f'/api/collections/{col["id"]}/items', json={'kind': 'report', 'id': '20150019858'}).status_code, 201)
        self.assertEqual(self.c.post(f'/api/collections/{col["id"]}/items', json={'kind': 'experiment', 'id': 'bass2-smmrf'}).status_code, 201)
        self.assertEqual(self.c.post(f'/api/collections/{col["id"]}/items', json={'kind': 'report', 'id': '11111111'}).status_code, 404)
        self.c.put('/api/notes/20150019858', json={'text': '<script>alert(1)</script> check p. 7'})
        md = self.c.get(f'/api/collections/{col["id"]}/export').get_data(as_text=True)
        self.assertIn('check p. 7', md)
        self.assertIn('Not reported', md)                        # missing values exported honestly
        self.assertIn('(NTRS 20160000593, Spacecraft Materials Microgravity Research on Flammability)', md)
        self.assertLess(md.index('NTRS: https://ntrs.nasa.gov/citations/20150019858'), md.index('## Spacecraft Materials'))  # insertion order
        # another user cannot see or touch it
        other = self.app.test_client()
        signup(other, 'b@example.com', 'Bo')
        self.assertEqual(other.get(f'/api/collections/{col["id"]}/export').status_code, 404)
        self.assertEqual(other.delete(f'/api/collections/{col["id"]}').status_code, 404)
        self.assertEqual(other.get('/api/collections').get_json()['items'], [])
        self.assertEqual(other.get('/api/reports/20150019858').get_json()['my_note'], '')
        self.assertEqual(self.c.delete(f'/api/collections/{col["id"]}').status_code, 200)

    def test_note_limits(self):
        signup(self.c)
        self.assertEqual(self.c.put('/api/notes/20150019858', json={'text': 'x' * 5001}).status_code, 422)


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def pdf_bytes(pages):
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    cv = canvas.Canvas(buf)
    for text in pages:
        y = 800
        for line in text.split('\n'):
            cv.drawString(50, y, line)
            y -= 14
        cv.showPage()
    cv.save()
    return buf.getvalue()


class FakeNTRS:
    """Scripted stand-in for urlopen: maps URL suffix -> bytes | HTTPError code."""
    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def __call__(self, req, timeout=None):
        url = req.full_url
        self.seen.append(url)
        for suffix, val in self.routes.items():
            if url.endswith(suffix):
                if isinstance(val, int):
                    raise urllib.error.HTTPError(url, val, 'x', {}, None)
                return FakeResp(val if isinstance(val, bytes) else json.dumps(val).encode())
        raise urllib.error.HTTPError(url, 404, 'x', {}, None)


META = {'id': 20990000001, 'title': 'Test Flame Report', 'distribution': 'PUBLIC', 'disseminated': 'DOCUMENT_AND_METADATA', 'stiType': 'TECHNICAL_MEMORANDUM'}


class Ingestion(unittest.TestCase):
    def client(self, routes):
        fake = FakeNTRS(routes)
        return ingest.NTRSClient('https://ntrs.test/api', min_interval=0, retries=1, opener=fake), fake

    def run_admin(self, routes):
        cl, fake = self.client(routes)
        app, c = make(ntrs=cl)
        make_admin(app, c)
        return app, c, fake

    def test_full_import_creates_pending_report_and_unverified_passages(self):
        pdf = pdf_bytes(['Flame spread over PMMA was measured in the flow duct during the test campaign.\nOxygen was reduced by nitrogen dilution before each burn.',
                         'Page two discusses extinction at low flow velocity and radiative losses in detail here.'])
        app, c, fake = self.run_admin({'/citations/20990000001': {**META, 'id': '20990000001'},
                                       '/downloads': [{'mimetype': 'application/pdf', 'links': {'pdf': '/api/citations/20990000001/downloads/r.pdf'}}],
                                       'r.pdf': pdf})
        r = c.post('/api/admin/ingest', json={'ntrs_id': '20990000001'})
        self.assertEqual(r.status_code, 201, r.get_json())
        d = r.get_json()
        self.assertEqual((d['pages'], d['document']), (2, 'stored'))
        con = app.extensions['db']
        self.assertEqual(con.execute("SELECT status FROM reports WHERE id='20990000001'").fetchone()[0], 'pending')
        self.assertEqual(con.execute("SELECT COUNT(*) FROM passages WHERE report_id='20990000001' AND verified=1").fetchone()[0], 0)
        self.assertEqual(con.execute("SELECT page_number FROM report_pages WHERE report_id='20990000001' ORDER BY 1").fetchall()[-1][0], 2)
        self.assertEqual(c.get('/api/reports/20990000001').status_code, 200)       # admin can preview pending
        anon = app.test_client()
        self.assertEqual(anon.get('/api/reports/20990000001').status_code, 404)    # public cannot
        # review workflow: verify one passage, approve report, then it is searchable
        pend = c.get('/api/admin/passages').get_json()['items']
        self.assertEqual(c.post(f'/api/admin/passages/{pend[0]["id"]}/review', json={'action': 'verify'}).status_code, 422)
        self.assertEqual(c.post(f'/api/admin/passages/{pend[0]["id"]}/review', json={'action': 'verify', 'kind': 'method'}).status_code, 200)
        c.post('/api/admin/reports/20990000001/status', json={'status': 'approved'})
        self.assertEqual(anon.get('/api/search?q=nitrogen dilution burn').get_json()['items'][0]['report_id'], '20990000001')
        actions = [a['action'] for a in c.get('/api/admin/audit').get_json()['items']]
        self.assertTrue({'ingest.ok', 'passage.verify', 'report.approved'} <= set(actions))
        stored = os.listdir(app.config['STORAGE_DIR'])
        self.assertEqual(len(stored), 1)
        self.assertRegex(stored[0], r'^[0-9a-f]{24}\.pdf$')                        # random storage name

    def test_rejects_non_pdf_and_metadata_only_and_bad_ids(self):
        app, c, _ = self.run_admin({'/citations/20990000001': {**META, 'id': '20990000001'},
                                    '/downloads': [{'mimetype': 'application/pdf', 'links': {'pdf': '/x/r.pdf'}}], 'r.pdf': b'<html>not a pdf</html>'})
        r = c.post('/api/admin/ingest', json={'ntrs_id': '20990000001'})
        self.assertEqual((r.status_code, r.get_json()['error']['code']), (502, 'not_pdf'))
        self.assertEqual(c.post('/api/admin/ingest', json={'ntrs_id': '../../etc'}).status_code, 400)
        app, c, _ = self.run_admin({'/citations/20990000002': {**META, 'id': '20990000002', 'disseminated': 'METADATA_ONLY'}})
        d = c.post('/api/admin/ingest', json={'ntrs_id': '20990000002'}).get_json()
        self.assertEqual(d['document'], 'not_stored')
        self.assertIn('metadata only', d['message'])

    def test_not_found_and_id_mismatch(self):
        app, c, _ = self.run_admin({'/citations/20990000003': 404, '/citations/20990000004': {**META, 'id': '11111111'}})
        self.assertEqual(c.post('/api/admin/ingest', json={'ntrs_id': '20990000003'}).status_code, 404)
        self.assertEqual(c.post('/api/admin/ingest', json={'ntrs_id': '20990000004'}).get_json()['error']['code'], 'id_mismatch')

    def test_retries_then_fails_cleanly(self):
        cl, fake = self.client({'/citations/20990000005': 503})
        with self.assertRaises(ingest.IngestError) as ctx:
            cl.citation('20990000005')
        self.assertEqual(ctx.exception.code, 'upstream_error')
        self.assertEqual(len(fake.seen), 2)                                      # 1 retry

    def test_chunking_keeps_page_locator(self):
        chunks = ingest.chunk('Sentence one is here. ' * 80)
        self.assertTrue(all(40 <= len(x) <= 720 for x in chunks))


class AdminSecurity(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make()

    def test_admin_routes_require_admin(self):
        routes = [('get', '/api/admin/overview'), ('get', '/api/admin/audit'), ('get', '/api/admin/users'),
                  ('post', '/api/admin/reindex'), ('post', '/api/admin/ingest'), ('get', '/api/admin/passages')]
        for m, p in routes:
            self.assertEqual(getattr(self.c, m)(p, json={}).status_code, 401, p)
        signup(self.c)
        for m, p in routes:
            self.assertEqual(getattr(self.c, m)(p, json={}).status_code, 403, p)
        users = self.app.test_client()
        make_admin(self.app, users)
        u = users.get('/api/admin/users').get_json()['items'][0]
        self.assertNotIn('pw_hash', u)

    def test_cannot_reject_passage_used_by_experiment(self):
        make_admin(self.app, self.c)
        self.assertEqual(self.c.post('/api/admin/passages/B12/review', json={'action': 'reject'}).status_code, 409)

    def test_security_headers_and_spa_fallback(self):
        r = self.c.get('/')
        self.assertEqual(r.status_code, 200)
        for h in ('Content-Security-Policy', 'X-Content-Type-Options', 'X-Frame-Options', 'Referrer-Policy'):
            self.assertIn(h, r.headers)
        self.assertIn("script-src 'self'", r.headers['Content-Security-Policy'])
        self.assertEqual(self.c.get('/api/health').headers['Cache-Control'], 'no-store')
        self.assertEqual(self.c.get('/../backend/ctrlspace/db.py').status_code in (200, 404), True)
        self.assertNotIn(b'SCHEMA', self.c.get('/../backend/ctrlspace/db.py').data)   # no source disclosure
        self.assertNotIn(b'CREATE TABLE', self.c.get('/%2e%2e/backend/ctrlspace/db.py').data)

    def test_payload_limit(self):
        r = self.c.post('/api/ask', data=json.dumps({'question': 'x' * 70000}), content_type='application/json')
        self.assertEqual(r.status_code, 413)

    def test_production_requires_secure_cookie(self):
        with self.assertRaises(RuntimeError):
            make(ENV='production')


if __name__ == '__main__':
    unittest.main()


# ======================= v2 platform features =======================
class Platform(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make()
        signup(self.c)

    def test_categories_temperature_and_new_passages(self):
        s = self.c.get('/api/stats').get_json()
        self.assertIn('Combustion products', s['categories'])
        self.assertEqual((s['lessons'], s['challenges'], s['verified_passages']), (5, 3, 36))
        ids = {r['id'] for r in self.c.get('/api/reports?category=Combustion products').get_json()['items']}
        self.assertEqual(ids, {'20150019858', '20240002981'})
        t = self.c.get('/api/experiments/bass2-mist').get_json()['fields']['temperature']
        self.assertEqual((t['state'], t['number']), ('not_reported', None))

    def test_profile_prefs_password_and_delete(self):
        p = self.c.patch('/api/me', json={'name': 'Ada L', 'prefs': {'theme': 'dark'}}).get_json()
        self.assertEqual((p['user']['name'], p['prefs']['theme']), ('Ada L', 'dark'))
        self.assertEqual(self.c.patch('/api/me', json={'prefs': {'theme': 'neon'}}).status_code, 422)
        self.assertEqual(self.c.patch('/api/me', json={'prefs': {'evil': 1}}).status_code, 422)
        other = self.app.test_client()
        other.post('/api/auth/login', json={'email': 'a@example.com', 'password': PW})
        self.assertEqual(self.c.post('/api/me/password', json={'current_password': 'Wrong12345X', 'new_password': 'NewFlame2027x'}).status_code, 422)
        self.assertEqual(self.c.post('/api/me/password', json={'current_password': PW, 'new_password': 'weak'}).status_code, 422)
        self.assertEqual(self.c.post('/api/me/password', json={'current_password': PW, 'new_password': 'NewFlame2027x'}).status_code, 200)
        self.assertIsNotNone(self.c.get('/api/auth/me').get_json()['user'])        # this session kept
        self.assertIsNone(other.get('/api/auth/me').get_json()['user'])            # other device signed out
        self.assertEqual(self.c.delete('/api/me', json={'password': 'bad'}).status_code, 422)
        self.assertEqual(self.c.delete('/api/me', json={'password': 'NewFlame2027x'}).status_code, 200)
        self.assertEqual(self.app.extensions['db'].execute('SELECT COUNT(*) FROM users').fetchone()[0], 0)

    def test_activity_recent_and_notes_list(self):
        self.c.get('/api/reports/20160000593')
        self.c.get('/api/experiments/bass2-gel')
        self.c.post('/api/ask', json={'question': 'How does oxygen affect flame spread in microgravity?'})
        acts = [a['action'] for a in self.c.get('/api/me/activity').get_json()['items']]
        self.assertEqual(acts, ['asked', 'viewed_experiment', 'viewed_report'])
        self.assertEqual([i['id'] for i in self.c.get('/api/me/recent').get_json()['items']], ['bass2-gel', '20160000593'])
        anon = self.app.test_client()
        self.assertEqual(anon.get('/api/me/activity').status_code, 401)
        self.c.put('/api/notes/20150019858', json={'text': 'check CO'})
        self.assertEqual(self.c.get('/api/notes').get_json()['items'][0]['report_id'], '20150019858')
        self.c.delete('/api/me/activity')
        self.assertEqual(self.c.get('/api/me/activity').get_json()['items'], [])

    def test_lessons_cite_only_verified_passages(self):
        for l in self.c.get('/api/lessons').get_json()['items']:
            d = self.c.get(f'/api/lessons/{l["id"]}').get_json()
            for s in d['sections']:
                self.assertTrue(s['evidence'], f'{l["id"]} section without evidence')
                self.assertTrue(all(e['source_url'].startswith('https://ntrs.nasa.gov/citations/') for e in s['evidence']))
        self.assertEqual(self.c.post('/api/lessons/why-microgravity/complete').status_code, 200)
        self.assertTrue(self.c.get('/api/lessons').get_json()['items'][0]['completed'])
        self.assertEqual(self.c.get('/api/lessons/nope').status_code, 404)

    def test_seed_rejects_lessons_with_unknown_evidence(self):
        from ctrlspace.db import seed_learning
        bad = os.path.join(tempfile.mkdtemp(), 'l.json')
        json.dump({'lessons': [{'id': 'x', 'title': 't', 'level': 'l', 'minutes': 1, 'summary': 's', 'sections': [{'heading': 'h', 'explanation': 'e', 'evidence': ['NOPE']}]}],
                   'challenges': [], 'rooms': []}, open(bad, 'w'))
        with self.assertRaises(ValueError):
            seed_learning(self.app.extensions['db'], bad)

    def test_challenges_hide_answers_grade_and_track(self):
        c = self.c.get('/api/challenges/products').get_json()
        self.assertNotIn('answer', json.dumps(c['questions']))
        self.assertEqual(self.c.post('/api/challenges/products/attempts', json={'answers': {'q1': 0}}).status_code, 422)
        self.assertEqual(self.c.post('/api/challenges/products/attempts', json={'answers': {'q1': 9, 'q2': 0, 'q3': 0, 'q4': 0}}).status_code, 422)
        r = self.c.post('/api/challenges/products/attempts', json={'answers': {'q1': 0, 'q2': 2, 'q3': 0, 'q4': 2}}).get_json()
        self.assertEqual((r['score'], r['passed']), (3, True))
        self.assertEqual(r['results'][2]['source']['id'], 'S6')
        prog = next(x for x in self.c.get('/api/challenges').get_json()['items'] if x['id'] == 'products')['progress']
        self.assertEqual((prog['best_score'], prog['attempts'], prog['passed']), (3, 1, True))
        anon = self.app.test_client()
        self.assertEqual(anon.post('/api/challenges/products/attempts', json={'answers': {}}).status_code, 401)

    def test_community_posts_replies_reports_moderation(self):
        self.assertEqual(self.c.post('/api/rooms/bass-ii/posts', json={'title': 'x', 'body': 'b'}).status_code, 422)
        self.assertEqual(self.c.post('/api/rooms/bass-ii/posts', json={'title': 'Good', 'body': 'b', 'ref_kind': 'report', 'ref_id': '11111111'}).status_code, 422)
        p = self.c.post('/api/rooms/bass-ii/posts', json={'title': 'SMMRF margin', 'body': '<b>bold?</b>', 'ref_kind': 'experiment', 'ref_id': 'bass2-smmrf'}).get_json()
        self.assertEqual(p['body'], '<b>bold?</b>')                          # stored as text; frontend escapes
        self.assertEqual(p['ref']['title'], 'Spacecraft Materials Microgravity Research on Flammability')
        self.assertEqual(self.c.post(f'/api/posts/{p["id"]}/replies', json={'body': 'Agreed'}).status_code, 201)
        self.assertEqual(self.c.post(f'/api/posts/{p["id"]}/report', json={'reason': 'spam'}).status_code, 422)   # own post
        bob = self.app.test_client()
        signup(bob, 'b@example.com', 'Bob')
        self.assertEqual(bob.post(f'/api/posts/{p["id"]}/report', json={'reason': 'bogus'}).status_code, 422)
        self.assertEqual(bob.post(f'/api/posts/{p["id"]}/report', json={'reason': 'misinformation'}).status_code, 200)
        self.assertEqual(bob.delete(f'/api/posts/{p["id"]}').status_code, 404)  # not the author
        adm = self.app.test_client()
        make_admin(self.app, adm, 'mod@example.com')
        q = adm.get('/api/admin/moderation').get_json()['items']
        self.assertEqual((q[0]['id'], q[0]['reasons']), (p['id'], 'misinformation'))
        adm.post(f'/api/admin/posts/{p["id"]}/moderate', json={'action': 'hide'})
        d = bob.get(f'/api/posts/{p["id"]}').get_json()['post']
        self.assertEqual((d['status'], d['title'], d['ref']), ('hidden', None, None))
        self.assertEqual(adm.get('/api/admin/moderation').get_json()['items'], [])
        self.assertIn('post.hide', [a['action'] for a in adm.get('/api/admin/audit').get_json()['items']])
        self.assertEqual(self.c.delete(f'/api/posts/{p["id"]}').status_code, 200)
        self.assertEqual(self.c.get('/api/rooms/bass-ii/posts').get_json()['total'], 0)

    def test_admin_user_management_and_last_admin(self):
        adm = self.app.test_client()
        make_admin(self.app, adm, 'boss@example.com')
        uid = self.app.extensions['db'].execute("SELECT id FROM users WHERE email='a@example.com'").fetchone()[0]
        me = self.app.extensions['db'].execute("SELECT id FROM users WHERE email='boss@example.com'").fetchone()[0]
        self.assertEqual(adm.post(f'/api/admin/users/{me}', json={'role': 'user'}).status_code, 409)   # not yourself
        self.assertEqual(adm.post(f'/api/admin/users/{uid}', json={'disabled': True}).status_code, 200)
        self.assertIsNone(self.c.get('/api/auth/me').get_json()['user'])                                # sessions revoked
        r = self.c.post('/api/auth/login', json={'email': 'a@example.com', 'password': PW})
        self.assertEqual((r.status_code, r.get_json()['error']['code']), (403, 'account_disabled'))
        adm.post(f'/api/admin/users/{uid}', json={'disabled': False, 'role': 'admin'})
        self.assertEqual(self.c.post('/api/auth/login', json={'email': 'a@example.com', 'password': PW}).status_code, 200)
        self.assertEqual(adm.post(f'/api/admin/users/{uid}', json={'role': 'user'}).status_code, 200)   # boss still admin
        self.assertEqual(self.c.post(f'/api/admin/users/{me}', json={'role': 'user'}).status_code, 403)

    def test_experiment_approval_requires_verified_evidence(self):
        adm = self.app.test_client()
        make_admin(self.app, adm, 'boss@example.com')
        self.assertEqual(adm.post('/api/admin/experiments/bass2-gel/status', json={'status': 'draft'}).status_code, 200)
        self.assertEqual(len(self.c.get('/api/experiments').get_json()['items']), 7)                   # drafts hidden
        self.assertEqual(self.c.get('/api/experiments/bass2-gel').status_code, 404)
        con = self.app.extensions['db']
        con.execute("UPDATE passages SET verified=0 WHERE id='B15'"); con.commit()
        r = adm.post('/api/admin/experiments/bass2-gel/status', json={'status': 'published'})
        self.assertEqual((r.status_code, r.get_json()['error']['details']['fields']), (409, ['geometry', 'material', 'size', 'tests']))
        con.execute("UPDATE passages SET verified=1 WHERE id='B15'"); con.commit()
        self.assertEqual(adm.post('/api/admin/experiments/bass2-gel/status', json={'status': 'published'}).status_code, 200)

    def test_analytics_are_aggregate_only(self):
        self.c.get('/api/search?q=oxygen flame')
        self.c.post('/api/compare', json={'experiment_ids': ['bass2-mist', 'bass2-gel']})
        adm = self.app.test_client()
        make_admin(self.app, adm, 'boss@example.com')
        a = adm.get('/api/admin/analytics?days=7').get_json()
        self.assertEqual((a['totals']['search'], a['totals']['compare'], a['totals']['signup']), (1, 1, 2))
        cols = {r[1] for r in self.app.extensions['db'].execute('PRAGMA table_info(metrics)')}
        self.assertEqual(cols, {'day', 'name', 'count'})                                                # no user id, no text
        self.assertEqual(self.c.get('/api/admin/analytics').status_code, 403)


class Migration(unittest.TestCase):
    def test_v1_database_upgrades_in_place(self):
        path = os.path.join(tempfile.mkdtemp(), 'old.db')
        con = sqlite3.connect(path)
        con.executescript("""CREATE TABLE schema_version (version INTEGER NOT NULL); INSERT INTO schema_version VALUES (1);
            CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE COLLATE NOCASE, name TEXT NOT NULL,
            pw_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', created_at TEXT NOT NULL);
            INSERT INTO users (email,name,pw_hash,role,created_at) VALUES ('old@example.com','Old','x','user','2026-01-01');""")
        con.commit(); con.close()
        app = create_app({'DATABASE': path})
        db = app.extensions['db']
        self.assertEqual(db.execute('SELECT version FROM schema_version').fetchone()[0], 7)
        self.assertEqual(db.execute("SELECT disabled, prefs FROM users WHERE email='old@example.com'").fetchone()[:], (0, '{}'))
        self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='posts'").fetchone())


# ======================= v3 spec alignment =======================
class V3(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make()
        signup(self.c)

    def test_discovery_filters(self):
        g = lambda q: [r['id'] for r in self.c.get('/api/reports?' + q).get_json()['items']]
        self.assertEqual(g('evidence=metadata_only'), ['20210011385', '20170008805'])
        self.assertEqual(set(g('material=SIBAL')), {'20160000593', '20240007488'})
        self.assertEqual(g('year_to=2016&sort=oldest'), ['20160000593', '20150019858'])
        self.assertEqual(self.c.get('/api/reports?evidence=maybe').status_code, 422)
        self.assertEqual(self.c.get('/api/reports?material=_').get_json()['total'], 0)           # LIKE wildcard escaped (no material contains '_')
        self.assertEqual(self.c.get('/api/reports?material=75%25').get_json()['total'], 1)      # literal % matches SIBAL 75% cotton

    def test_experiment_fields_v3(self):
        e = self.c.get('/api/experiments/bass2-mist').get_json()
        keys = [f['key'] for f in e['field_order']]
        self.assertTrue({'oxygenBasis', 'apparatus', 'temperature'} <= set(keys))
        self.assertEqual({f['key'] for f in e['field_order'] if f['group'] == 'measurement'}, {'tests', 'result'})
        self.assertEqual(e['fields']['oxygenBasis']['state'], 'not_reported')
        self.assertTrue(e['fields']['apparatus']['verified'])
        con = self.app.extensions['db']
        con.execute("UPDATE passages SET verified=0 WHERE id='B8'"); con.commit()
        self.assertEqual(self.c.get('/api/experiments/bass2-mist').get_json()['fields']['material']['state'], 'needs_verification')

    def test_saved_items_and_experiment_notes(self):
        self.assertEqual(self.c.post('/api/saved', json={'kind': 'report', 'id': '11111111'}).status_code, 422)
        self.c.post('/api/saved', json={'kind': 'report', 'id': '20160000593'})
        self.c.post('/api/saved', json={'kind': 'experiment', 'id': 'saffire6-3'})
        items = self.c.get('/api/saved').get_json()['items']
        self.assertEqual({i['kind'] for i in items}, {'report', 'experiment'})
        self.assertTrue(all(i['saved_at'] for i in items))
        self.c.delete('/api/saved/report/20160000593')
        self.assertEqual(len(self.c.get('/api/saved').get_json()['items']), 1)
        self.c.put('/api/experiment-notes/saffire6-3', json={'text': 'flow cut at 1120 s'})
        self.c.put('/api/notes/20150019858', json={'text': 'CO data'})
        kinds = [n['kind'] for n in self.c.get('/api/research-notes').get_json()['items']]
        self.assertEqual(sorted(kinds), ['experiment', 'report'])

    def test_comparison_export(self):
        r = self.c.post('/api/compare/export', json={'experiment_ids': ['saffire6-3', 'saffire6-4']})
        md = r.get_data(as_text=True)
        self.assertIn('## Conditions', md); self.assertIn('## Measurements and results', md)
        self.assertIn('20 cm/s (NTRS 20240007488, slide 11)', md)
        self.assertIn('Not reported', md)

    def test_sessions_privacy_and_export(self):
        other = self.app.test_client()
        other.post('/api/auth/login', json={'email': 'a@example.com', 'password': PW})
        ss = self.c.get('/api/me/sessions').get_json()['items']
        self.assertEqual((len(ss), sum(s['current'] for s in ss)), (2, 1))
        foreign = next(s['id'] for s in ss if not s['current'])
        self.assertEqual(self.c.delete(f'/api/me/sessions/{foreign}').status_code, 200)
        self.assertIsNone(other.get('/api/auth/me').get_json()['user'])
        self.c.get('/api/reports/20160000593')
        self.c.patch('/api/me', json={'prefs': {'history': False}})
        self.assertEqual(self.c.get('/api/me/activity').get_json()['items'], [])
        self.c.get('/api/reports/20150019858')
        self.assertEqual(self.c.get('/api/me/activity').get_json()['items'], [])            # tracking off
        data = json.loads(self.c.get('/api/me/export').get_data(as_text=True))
        self.assertEqual(data['user']['email'], 'a@example.com'); self.assertNotIn('pw_hash', json.dumps(data))

    def test_lessons_challenges_meta(self):
        l = self.c.get('/api/lessons/flow-and-extinction').get_json()
        self.assertTrue(l['objectives'] and l['topic'] and l['related_reports'])
        self.assertEqual((l['prev']['id'], l['next']['id']), ('why-microgravity', 'oxygen-and-flammability'))
        c = self.c.get('/api/challenges/products').get_json()
        self.assertTrue(c['objective'] and c['background'] and c['instructions'] and c['difficulty'])
        self.assertEqual({r['id'] for r in c['related_reports']}, {'20150019858', '20240002981'})
        self.assertEqual(next(x for x in self.c.get('/api/challenges').get_json()['items'] if x['id'] == 'products')['status'], 'not_started')

    def test_community_recent_and_edit(self):
        p = self.c.post('/api/rooms/saffire/posts', json={'title': 'VI-3 flow change', 'body': 'v1', 'ref_kind': 'experiment', 'ref_id': 'saffire6-3'}).get_json()
        e = self.c.patch(f'/api/posts/{p["id"]}', json={'body': 'v2'}).get_json()
        self.assertEqual((e['body'], bool(e['edited_at'])), ('v2', True))
        bob = self.app.test_client(); signup(bob, 'b@example.com', 'Bob')
        self.assertEqual(bob.patch(f'/api/posts/{p["id"]}', json={'body': 'hack'}).status_code, 404)
        r = self.c.get('/api/community/recent').get_json()
        self.assertEqual((r['posts'][0]['room_name'], r['shared'][0]['ref']['id']), ('Saffire', 'saffire6-3'))

    def test_admin_health_flag_reject(self):
        adm = self.app.test_client(); make_admin(self.app, adm, 'boss@example.com')
        h = adm.get('/api/admin/health').get_json()
        self.assertEqual((h['database'], h['schema_version'], h['ntrs']), ('ok', 7, 'not_checked'))
        self.assertEqual(adm.post('/api/admin/passages/B12/flag', json={'reason': 'x'}).status_code, 422)
        adm.post('/api/admin/passages/B12/flag', json={'reason': 'Value differs from PDF'})
        self.assertIn('Value differs', adm.get('/api/admin/passages').get_json()['items'][0]['flag_reason'])
        self.assertEqual(adm.get('/api/admin/experiments').get_json()['items'][[x['id'] for x in adm.get('/api/admin/experiments').get_json()['items']].index('bass2-smmrf')]['blocking_fields'], ['gravity', 'result', 'size'])
        self.assertEqual(adm.post('/api/admin/experiments/bass2-smmrf/reject', json={'reason': 'Recheck B12'}).status_code, 200)
        self.assertEqual(self.c.get('/api/experiments/bass2-smmrf').status_code, 404)
        self.assertIn('experiment.rejected', [a['action'] for a in adm.get('/api/admin/audit').get_json()['items']])
        self.assertEqual(adm.get('/api/admin/failed-imports').get_json()['items'], [])

    def test_upgrade_never_restores_rejected_passages(self):
        path = os.path.join(tempfile.mkdtemp(), 'u.db')
        app = create_app({'DATABASE': path})
        con = app.extensions['db']
        con.execute("DELETE FROM passages WHERE id='B19'")      # simulate an older DB where it was removed
        con.execute("DELETE FROM experiment_fields WHERE field='apparatus'"); con.commit()
        app2 = create_app({'DATABASE': path})
        con2 = app2.extensions['db']
        self.assertIsNone(con2.execute("SELECT 1 FROM passages WHERE id='B19'").fetchone())
        self.assertEqual(con2.execute("SELECT COUNT(*) FROM experiment_fields WHERE field='apparatus'").fetchone()[0], 8)


# ======================= competition release: scientific intelligence =======================
from ctrlspace.services import intelligence as intel  # noqa: E402


class Intelligence(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make()

    def test_question_analysis(self):
        a = intel.analyze_question
        self.assertEqual(a('Compare BASS-II and Saffire airflow')['type'], 'comparison')
        self.assertEqual(a('What will happen at 10% oxygen?')['type'], 'prediction')
        self.assertEqual(a('Why do flames quench at low flow?')['type'], 'interpretation')
        self.assertEqual(a('What oxygen range was tested?')['type'], 'fact')
        x = a('How does oxygen affect PMMA flame spread in microgravity on BASS-II?')
        self.assertEqual(x['variables'], ['gravity', 'material', 'oxygen', 'spread']); self.assertEqual(x['programs'], ['BASS-II'])

    def test_coverage_rules(self):
        an = intel.analyze_question('How does oxygen affect flame spread?')
        f = lambda kind, text, rid='1': {'kind': kind, 'text': text, 'report_id': rid}
        self.assertEqual(intel.evaluate_evidence(an, [])['level'], 'insufficient')
        good = intel.evaluate_evidence(an, [f('finding', 'spread rate rose with oxygen'), f('finding', 'oxygen raised spread', '2')])
        self.assertEqual(good['level'], 'well_supported')
        hyp = intel.evaluate_evidence(an, [f('hypothesis', 'oxygen may change spread'), f('condition', 'oxygen 16 to 21%')])
        self.assertEqual(hyp['level'], 'partially_supported'); self.assertTrue(any('hypothesis' in n for n in hyp['notes']))
        miss = intel.evaluate_evidence(intel.analyze_question('How does pressure affect flame spread?'), [f('finding', 'spread rate rose'), f('finding', 'spread fell', '2')])
        self.assertIn('pressure', miss['variables_missing'])
        pred = intel.evaluate_evidence(intel.analyze_question('What will spread rate be at 10% oxygen?'), [f('finding', 'oxygen spread'), f('finding', 'oxygen spread', '2')])
        self.assertEqual(pred['level'], 'partially_supported')
        self.assertIn('not a probability', good['definition'])

    def test_numeric_grounding(self):
        self.assertEqual(intel.numeric_grounding('Steady spread at 13.6% oxygen', ['steady spreading at 13.6% oxygen']), [])
        self.assertEqual(intel.numeric_grounding('Spread at 12.1% oxygen and 40 cm/s', ['13.6% oxygen', 'crosses 40 cm/s']), ['12.1'])

    def test_normalization_keeps_original(self):
        n = intel.normalize({'value': 20.0, 'unit': 'cm/s'})
        self.assertEqual((n['value'], n['unit'], n['original']['unit']), (0.2, 'm/s', 'cm/s'))
        self.assertIsNone(intel.normalize({'value': 54, 'unit': 'flame spread rates'}))
        f = self.c.get('/api/experiments/saffire6-4').get_json()['fields']
        self.assertEqual((f['flow']['value_type'], f['flow']['normalized']['value'], f['flow']['number']['unit']), ('reported', 0.2, 'cm/s'))
        self.assertEqual(f['oxygen']['value_type'], 'missing')

    def test_structured_answer_with_numeric_check(self):
        def reply(user):
            ids = [l.split(']')[0][1:] for l in user.splitlines() if l.startswith('[')]
            return json.dumps({'status': 'answered', 'direct_answer': {'text': 'Spread rate rose with oxygen.', 'sources': [ids[0]]},
                               'explanation': [{'text': 'Higher oxygen raised spread at 99.9% certainty.', 'sources': [ids[0]]}],
                               'evidence': [{'text': 'A finding.', 'sources': ['FAKE']}], 'conditions': [{'text': 'PMMA rods.', 'sources': [ids[1]]}],
                               'limitations': 'Only PMMA.'})
        _, c = make(provider=FakeProvider(reply))
        r = c.post('/api/ask', json={'question': 'How does oxygen concentration affect flame spread in microgravity?'}).get_json()
        self.assertEqual((r['status'], r['mode']), ('answered', 'ai'))
        self.assertEqual(r['sections']['evidence'], [])                                 # only-fake-citation item dropped
        self.assertEqual(r['sections']['explanation'][0]['ungrounded_numbers'], ['99.9'])
        self.assertTrue(any('99.9' in w for w in r['warnings']))
        self.assertEqual(r['coverage']['level'], 'well_supported'); self.assertEqual(r['analysis']['type'], 'interpretation')

    def test_answer_without_cited_direct_answer_is_refused(self):
        _, c = make(provider=FakeProvider('{"status":"answered","direct_answer":{"text":"Yes","sources":["NOPE"]},"explanation":[]}'))
        r = c.post('/api/ask', json={'question': 'How does oxygen concentration affect flame spread in microgravity?'}).get_json()
        self.assertEqual(r['status'], 'insufficient_evidence')

    def test_retrieval_only_brief(self):
        r = self.c.post('/api/ask', json={'question': 'What happens to flames at very low airflow?'}).get_json()
        self.assertEqual((r['status'], r['mode']), ('evidence_only', 'retrieval_only'))
        b = r['brief']
        self.assertTrue(b['findings'] and b['sources'])
        self.assertTrue(all(e['kind'] == 'finding' for e in b['findings']))

    def test_comparison_levels(self):
        r = self.c.post('/api/compare', json={'experiment_ids': ['bass2-smmrf', 'saffire6-3']}).get_json()
        titles = {w['title'] for w in r['levels']['level2']}
        self.assertTrue({'Different materials', 'Different experimental platforms'} <= titles)
        types = {f['statement_type'] for f in r['levels']['level3']['findings']}
        self.assertEqual(types, {'Reported experimental finding', 'Reported test condition'})
        self.assertEqual(r['levels']['level3']['relationships'], [])             # a condition is never treated as a finding
        self.assertIn('does not infer', r['levels']['level3']['rule'])

    def test_gaps_are_corpus_scoped(self):
        g = self.c.get('/api/gaps').get_json()
        cats = {x['category'] for x in g['gaps']}
        self.assertTrue({'data_not_reported', 'data_not_extracted', 'topic_not_found', 'no_data_in_db'} <= cats)
        self.assertNotIn('verified_absence', cats)
        self.assertIn('never proves', g['scope'])
        nf = next(x for x in g['gaps'] if x['category'] == 'topic_not_found')
        self.assertIn('NOT evidence that NASA never studied it', nf['question_note'])

    def test_brief_and_preflight(self):
        b = self.c.post('/api/brief', json={'question': 'What is the oxygen margin of safety for PMMA rods?', 'experiment_ids': ['bass2-smmrf', 'saffire6-3']})
        md = b.get_data(as_text=True)
        for part in ('Mode: retrieval-only', 'Evidence coverage', 'Reported findings (verbatim)', 'Why these results are hard to compare', 'ntrs.nasa.gov/citations/20160000593'):
            self.assertIn(part, md)
        self.assertEqual(self.c.post('/api/brief', json={}).status_code, 422)
        p = self.c.get('/api/demo/preflight').get_json()
        self.assertEqual((p['status'], p['mode']), ('warn', 'retrieval_only'))
        self.assertTrue(all(c['status'] == 'ok' for c in p['checks'] if c['check'] != 'AI provider configured'))

    def test_ai_check(self):
        adm = self.app.test_client(); make_admin(self.app, adm)
        self.assertEqual(adm.post('/api/admin/ai/check').get_json()['status'], 'not_configured')
        _, c2 = make(provider=FakeProvider('{"ok": true}'))
        app2 = c2.application; adm2 = app2.test_client(); make_admin(app2, adm2)
        self.assertEqual(adm2.post('/api/admin/ai/check').get_json()['status'], 'ok')
        self.assertEqual(self.c.post('/api/admin/ai/check').status_code, 401)


# ======================= mobile app backend (v5) =======================
NASA_SAMPLE = {'collection': {'metadata': {'total_hits': 2}, 'items': [
    {'data': [{'nasa_id': 'GRC-2016-C-01234', 'title': 'Flame in microgravity', 'description': '<p>A flame burning on the ISS.</p>', 'date_created': '2016-03-01T00:00:00Z', 'center': 'GRC'}],
     'links': [{'href': 'https://images-assets.nasa.gov/image/GRC-2016-C-01234/GRC-2016-C-01234~thumb.jpg', 'render': 'image'}]},
    {'data': [{'nasa_id': 'BAD', 'title': 'Off-site thumb'}], 'links': [{'href': 'https://evil.example/x.jpg', 'render': 'image'}]}]}}


class MediaOpener:
    def __init__(self, payload=None, fail=False):
        self.payload, self.fail, self.urls = payload, fail, []

    def __call__(self, req, timeout=None):
        self.urls.append(req.full_url)
        if self.fail:
            raise urllib.error.URLError('offline')
        return FakeResp(json.dumps(self.payload).encode())


PSI_SAMPLE = {'hits': {'total': 1, 'hits': [{'_source': {
    'Accession': 'PSI-117', 'Title': 'Cool Flame Dynamics', 'Person': {'First Name': 'Tanvir', 'Middle Initials': 'Mike', 'Last Name': 'Farouk Hicks'},
    'Keywords': 'Cool Flames     Droplet combustion     FLEX', 'Research Area': 'Combustion Science', 'SubResearch Area': 'Droplet',
    'Project Type': 'Ground Investigation', 'Investigation Start Date': '02-15-2017', 'Investigation End Date': '02-14-2022',
    'Sponsoring Agency': 'NASA', 'Monitoring Center': 'Glenn Research Center (GRC)', 'Objectives': 'Study cool-flame dynamics.', 'Approach': 'CFD modeling.'}}]}}


class PsiOpener:
    def __init__(self, payload=None, fail=False):
        self.payload, self.fail, self.urls = payload, fail, []

    def __call__(self, req, timeout=None):
        self.urls.append(req.full_url)
        if self.fail:
            raise urllib.error.URLError('offline')
        return FakeResp(json.dumps(self.payload).encode())


class Mobile(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make()
        signup(self.c)

    def test_conversation_history_context_and_export(self):
        r = self.c.post('/api/assistant/ask', json={'question': 'What happens to flames at very low airflow?'}).get_json()
        cid = r['conversation_id']
        f = self.c.post('/api/assistant/ask', json={'question': 'and at high flow?', 'conversation_id': cid}).get_json()
        self.assertTrue(f['context_used']['follow_up'])
        self.assertIn('very low airflow', f['retrieval_query'])
        conv = self.c.get(f'/api/conversations/{cid}').get_json()
        self.assertEqual([m['role'] for m in conv['messages']], ['user', 'assistant', 'user', 'assistant'])
        md = self.c.get(f'/api/conversations/{cid}/export').get_data(as_text=True)
        self.assertIn('## Q: and at high flow?', md); self.assertIn('NTRS', md)
        other = self.app.test_client(); signup(other, 'b@example.com', 'Bo')
        self.assertEqual(other.get(f'/api/conversations/{cid}').status_code, 404)
        self.assertEqual(other.post('/api/assistant/ask', json={'question': 'flames?', 'conversation_id': cid}).status_code, 404)
        self.assertEqual(self.c.delete(f'/api/conversations/{cid}').status_code, 200)

    def test_report_scoped_question(self):
        r = self.c.post('/api/assistant/ask', json={'question': 'Summarize the carbon monoxide findings', 'report_id': '20150019858'}).get_json()
        self.assertEqual(r['report_scope'], '20150019858')
        self.assertTrue(r['evidence'] and all(e['report_id'] == '20150019858' for e in r['evidence']))
        self.assertEqual(self.c.post('/api/assistant/ask', json={'question': 'x y z', 'report_id': '11111111'}).status_code, 404)

    def test_anonymous_ask_not_persisted(self):
        anon = self.app.test_client()
        r = anon.post('/api/assistant/ask', json={'question': 'What happens to flames at very low airflow?'}).get_json()
        self.assertNotIn('conversation_id', r)

    def test_notifications_from_real_events(self):
        n = self.c.get('/api/notifications').get_json()
        self.assertEqual((n['unread'], n['items'][0]['title']), (1, 'Welcome to CTRL+SPACE'))
        p = self.c.post('/api/rooms/bass-ii/posts', json={'title': 'Quenching question', 'body': 'b'}).get_json()
        bob = self.app.test_client(); signup(bob, 'b@example.com', 'Bob')
        bob.post(f'/api/posts/{p["id"]}/replies', json={'body': 'Reply'})
        n = self.c.get('/api/notifications').get_json()
        self.assertEqual(n['items'][0]['kind'], 'replies'); self.assertIn('Bob replied', n['items'][0]['title'])
        self.c.post('/api/notifications/read', json={'ids': 'all'})
        self.assertEqual(self.c.get('/api/notifications').get_json()['unread'], 0)
        self.c.patch('/api/me', json={'prefs': {'notify': {'replies': False}}})
        bob.post(f'/api/posts/{p["id"]}/replies', json={'body': 'Again'})
        self.assertEqual(self.c.get('/api/notifications').get_json()['unread'], 0)                      # preference respected
        self.assertEqual(self.c.post('/api/notifications/read', json={'ids': 'x'}).status_code, 422)

    def test_moderation_notifies_author(self):
        p = self.c.post('/api/rooms/general/posts', json={'title': 'Hello there', 'body': 'b'}).get_json()
        adm = self.app.test_client(); make_admin(self.app, adm, 'boss@example.com')
        adm.post(f'/api/admin/posts/{p["id"]}/moderate', json={'action': 'hide'})
        self.assertEqual(self.c.get('/api/notifications').get_json()['items'][0]['kind'], 'moderation')

    def test_password_reset_flow(self):
        adm = self.app.test_client(); make_admin(self.app, adm, 'boss@example.com')
        r = self.app.test_client().post('/api/auth/forgot', json={'email': 'a@example.com'}).get_json()
        self.assertIn('no email service', r['message'])
        same = self.app.test_client().post('/api/auth/forgot', json={'email': 'nobody@example.com'}).get_json()
        self.assertEqual(r['message'], same['message'])                                               # no account enumeration
        self.assertIn('Password reset requested', adm.get('/api/notifications').get_json()['items'][0]['title'])
        uid = self.app.extensions['db'].execute("SELECT id FROM users WHERE email='a@example.com'").fetchone()[0]
        self.assertEqual(self.c.post(f'/api/admin/users/{uid}/reset-link').status_code, 403)
        link = adm.post(f'/api/admin/users/{uid}/reset-link').get_json()
        token = link['url'].split('token=')[1]
        anon = self.app.test_client()
        self.assertEqual(anon.post('/api/auth/reset', json={'token': token, 'password': 'weak'}).status_code, 422)
        self.assertEqual(anon.post('/api/auth/reset', json={'token': token, 'password': 'Reset2027Pass'}).status_code, 200)
        self.assertEqual(anon.post('/api/auth/reset', json={'token': token, 'password': 'Reset2027Pass'}).status_code, 400)    # single use
        self.assertIsNone(self.c.get('/api/auth/me').get_json()['user'])                                # old sessions revoked
        self.assertEqual(anon.post('/api/auth/login', json={'email': 'a@example.com', 'password': 'Reset2027Pass'}).status_code, 200)
        stored = self.app.extensions['db'].execute('SELECT token_hash FROM password_resets').fetchone()[0]
        self.assertNotEqual(stored, token)                                                              # token stored hashed

    def test_nasa_media_search_cache_and_offline(self):
        op = MediaOpener(NASA_SAMPLE)
        app, c = make(MEDIA_OPENER=op)
        r = c.get('/api/media/search?q=flame microgravity').get_json()
        self.assertTrue(op.urls[0].startswith('https://images-api.nasa.gov/search?') and 'media_type=image' in op.urls[0])
        self.assertEqual(len(r['items']), 1)                                                            # off-site thumbnail rejected
        it = r['items'][0]
        self.assertEqual((it['nasa_id'], it['description'], it['details_url']), ('GRC-2016-C-01234', 'A flame burning on the ISS.', 'https://images.nasa.gov/details/GRC-2016-C-01234'))
        self.assertIn('images-api.nasa.gov', r['source']); self.assertTrue(r['retrieved_at'])
        self.assertTrue(c.get('/api/media/search?q=flame microgravity').get_json()['cached'])           # served from cache
        app2, c2 = make(MEDIA_OPENER=MediaOpener(fail=True))
        e = c2.get('/api/media/search?q=saturn')
        self.assertEqual((e.status_code, e.get_json()['error']['code']), (503, 'requires_internet'))
        self.assertEqual(c2.get('/api/media/search?q=x').status_code, 422)
        self.assertIn('https://images-assets.nasa.gov', c.get('/').headers['Content-Security-Policy'])

    def test_impact_dashboard_counts_real_usage(self):
        before = self.c.get('/api/impact').get_json()
        self.assertEqual((before['research']['verified_passages'], before['research']['experiments']), (36, 8))
        self.c.post('/api/assistant/ask', json={'question': 'What happens to flames at very low airflow?'})
        after = self.c.get('/api/impact').get_json()
        self.assertEqual(after['research']['questions_processed'], before['research']['questions_processed'] + 1)
        self.assertGreaterEqual(after['research']['evidence_grounded_answers'] + after['research']['insufficient_evidence_answers'], 1)
        self.assertIn('No efficiency comparison', after['disclaimer'])
        if after['validation']:
            self.assertIn('recall_at_6', after['validation'])

    def test_psi_search_cache_and_offline(self):
        op = PsiOpener(PSI_SAMPLE)
        app, c = make(PSI_OPENER=op)
        r = c.get('/api/psi/search?q=combustion').get_json()
        self.assertTrue(op.urls[0].startswith('https://psi.nasa.gov/geode-py/ws/repo/search?') and 'term=combustion' in op.urls[0])
        self.assertEqual(len(r['items']), 1)
        it = r['items'][0]
        self.assertEqual((it['accession'], it['pi'], it['research_area']), ('PSI-117', 'Tanvir Mike Farouk Hicks', 'Combustion Science'))
        self.assertEqual(it['keywords'], ['Cool Flames', 'Droplet combustion', 'FLEX'])
        self.assertEqual(it['landing_url'], 'https://psi.nasa.gov/physci/repo/data/investigations/PSI-117')
        self.assertTrue(r['retrieved_at'])
        self.assertTrue(c.get('/api/psi/search?q=combustion').get_json()['cached'])
        app2, c2 = make(PSI_OPENER=PsiOpener(fail=True))
        e = c2.get('/api/psi/search?q=saturn')
        self.assertEqual((e.status_code, e.get_json()['error']['code']), (503, 'requires_internet'))
        self.assertEqual(c2.get('/api/psi/search?q=x').status_code, 422)

    def test_public_profile(self):
        self.c.post('/api/rooms/saffire/posts', json={'title': 'VI-3 flow', 'body': 'b', 'ref_kind': 'report', 'ref_id': '20240007488'})
        uid = self.app.extensions['db'].execute("SELECT id FROM users WHERE email='a@example.com'").fetchone()[0]
        p = self.app.test_client().get(f'/api/users/{uid}').get_json()
        self.assertEqual((p['name'], p['contributions']['discussions'], p['contributions']['shared_research']), ('Ada', 1, 1))
        self.assertNotIn('email', p)
        self.assertEqual(self.app.test_client().get('/api/users/9999').status_code, 404)

    def test_ai_comparison(self):
        r = self.c.post('/api/compare/ai', json={'experiment_ids': ['bass2-smmrf', 'saffire6-3']}).get_json()
        self.assertEqual(r['status'], 'retrieval_only'); self.assertTrue(r['evidence'] and r['context_warnings'])
        def reply(user):
            ids = [l.split(']')[0][1:] for l in user.splitlines() if l.startswith('[')]
            return json.dumps({'status': 'answered', 'direct_answer': {'text': 'They differ in scale and material.', 'sources': [ids[0], 'FAKE']},
                               'explanation': [], 'evidence': [{'text': 'x', 'sources': ['FAKE']}], 'conditions': [], 'limitations': 'Different hardware.'})
        _, c = make(provider=FakeProvider(reply))
        a = c.post('/api/compare/ai', json={'experiment_ids': ['bass2-smmrf', 'saffire6-3']}).get_json()
        self.assertEqual(a['status'], 'answered'); self.assertEqual(a['sections']['evidence'], [])
        self.assertEqual(len(a['sections']['direct_answer'][0]['citations']), 1)


class MobileV51(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make()
        signup(self.c)

    def test_answer_feedback_owner_only(self):
        r = self.c.post('/api/assistant/ask', json={'question': 'What happens to flames at very low airflow?'}).get_json()
        mid = r['message_id']
        self.assertEqual(self.c.post('/api/feedback', json={'message_id': mid, 'rating': 'up'}).status_code, 200)
        self.assertEqual(self.c.post('/api/feedback', json={'message_id': mid, 'rating': 'meh'}).status_code, 422)
        other = self.app.test_client(); signup(other, 'b@example.com', 'Bo')
        self.assertEqual(other.post('/api/feedback', json={'message_id': mid, 'rating': 'down'}).status_code, 404)
        conv = self.c.get(f"/api/conversations/{r['conversation_id']}").get_json()
        self.assertEqual(conv['messages'][1]['content']['message_id'], mid)

    def test_collection_rename_description(self):
        col = self.c.post('/api/collections', json={'name': 'A', 'description': 'first'}).get_json()
        self.assertEqual(col['description'], 'first')
        u = self.c.patch(f"/api/collections/{col['id']}", json={'name': 'B', 'description': 'second'}).get_json()
        self.assertEqual((u['name'], u['description']), ('B', 'second'))
        self.assertEqual(self.c.patch(f"/api/collections/{col['id']}", json={'name': ''}).status_code, 422)
        other = self.app.test_client(); signup(other, 'b@example.com', 'Bo')
        self.assertEqual(other.patch(f"/api/collections/{col['id']}", json={'name': 'X'}).status_code, 404)
        self.assertEqual(self.c.get(f"/api/collections/{col['id']}").get_json()['name'], 'B')

    def test_bio_interests_and_onboarded_pref(self):
        p = self.c.patch('/api/me', json={'bio': 'Student', 'interests': ['flame spread', 'PMMA'], 'prefs': {'onboarded': True}}).get_json()
        self.assertEqual((p['user']['bio'], p['user']['interests'], p['prefs']['onboarded']), ('Student', ['flame spread', 'PMMA'], True))
        self.assertEqual(self.c.patch('/api/me', json={'interests': ['x'] * 9}).status_code, 422)

    def test_category_update_and_rejects_invalid(self):
        self.assertEqual(self.c.patch('/api/me', json={'category': 'researcher'}).get_json()['user']['category'], 'researcher')
        self.assertEqual(self.c.get('/api/me').get_json()['user']['category'], 'researcher')
        self.assertEqual(self.c.patch('/api/me', json={'category': 'not-a-real-category'}).status_code, 422)
        self.assertEqual(self.c.patch('/api/me', json={'bio': 'x' * 501}).status_code, 422)

    def test_mobile_routes_served(self):
        for path in ('/app', '/app/research', '/app/report/20150019858', '/app/assistant/3'):
            r = self.c.get(path)
            self.assertEqual(r.status_code, 200, path); self.assertIn(b'/app/js/main.js', r.data)
        self.assertIn(b'"start_url": "/app?source=pwa"', self.c.get('/manifest.webmanifest').data)


class MobileV53(unittest.TestCase):
    def setUp(self):
        self.app, self.c = make(); signup(self.c)

    def test_save_answer_owner_only(self):
        r = self.c.post('/api/assistant/ask', json={'question': 'What happens to flames at very low airflow?'}).get_json()
        mid = r['message_id']
        self.assertEqual(self.c.post(f'/api/answers/{mid}/save').status_code, 200)
        s = self.c.get('/api/answers/saved').get_json()['items']
        self.assertEqual((s[0]['message_id'], s[0]['question'], s[0]['mode']), (mid, 'What happens to flames at very low airflow?', 'retrieval_only'))
        other = self.app.test_client(); signup(other, 'b@example.com', 'Bo')
        self.assertEqual(other.post(f'/api/answers/{mid}/save').status_code, 404)
        self.c.delete(f'/api/answers/{mid}/save'); self.assertEqual(self.c.get('/api/answers/saved').get_json()['items'], [])

    def test_client_error_monitoring(self):
        anon = self.app.test_client()
        self.assertEqual(anon.post('/api/client-errors', json={'message': 'TypeError: x is null', 'source': 'main.js:10', 'route': '/app'}).status_code, 201)
        self.assertEqual(anon.post('/api/client-errors', json={}).status_code, 422)
        self.assertEqual(self.c.get('/api/admin/client-errors').status_code, 403)
        adm = self.app.test_client(); make_admin(self.app, adm, 'boss@example.com')
        self.assertEqual(adm.get('/api/admin/client-errors').get_json()['items'][0]['message'], 'TypeError: x is null')
