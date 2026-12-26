"""Temporary demo accounts: every visitor gets a private account that lives for 24 hours.

A temporary account is an ordinary `users` row with is_demo=1, role 'user', an address in the reserved
domain below and no usable password. No schema change is needed: everything a user owns already
references users(id) ON DELETE CASCADE.

The older shared demo account (LEGACY_EMAIL) is never modified or deleted here; it is only refused."""
import logging
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

DOMAIN = 'demo.ctrlspace.invalid'     # .invalid is reserved (RFC 2606): no real mailbox can exist
RESERVED_SUFFIX = '.ctrlspace.invalid'
LEGACY_EMAIL = 'demo.student@ctrlspace.local'
TTL_HOURS = 24
MAX_ACTIVE = 500
NO_PASSWORD = '!'                     # not a valid hash, so check_password() is always False

# SQL condition that matches temporary accounts and nothing else.
_TEMP = f"is_demo=1 AND role='user' AND email LIKE 'demo-%@{DOMAIN}'"


def _cutoff():
    return (datetime.now(timezone.utc) - timedelta(hours=TTL_HOURS)).replace(microsecond=0).isoformat()


def is_temp(email, role, is_demo):
    return bool(is_demo) and role == 'user' and email.startswith('demo-') and email.endswith('@' + DOMAIN)


def is_reserved(email):
    e = email.strip().lower()
    return e == LEGACY_EMAIL or e.endswith(RESERVED_SUFFIX)


def may_sign_in(row, enabled):
    """False for the old shared account, any other non-temporary demo account, and temporary accounts
    that are expired or belong to a server where the demo is switched off."""
    if row['email'].lower() == LEGACY_EMAIL:
        return False
    if not row['is_demo']:
        return True
    return enabled and is_temp(row['email'], row['role'], row['is_demo']) and row['created_at'] >= _cutoff()


def create(con):
    """Returns the new user id, or None when too many temporary accounts exist."""
    if con.execute(f'SELECT COUNT(*) FROM users WHERE {_TEMP}').fetchone()[0] >= MAX_ACTIVE:
        return None
    cur = con.execute('INSERT INTO users (email,name,pw_hash,role,created_at,category,is_demo) VALUES (?,?,?,?,?,?,1)',
                      (f'demo-{secrets.token_hex(12)}@{DOMAIN}', 'Demo Student', NO_PASSWORD, 'user',
                       datetime.now(timezone.utc).replace(microsecond=0).isoformat(), 'student'))
    con.commit()
    return cur.lastrowid


def purge(con):
    """Deletes expired temporary accounts; their data goes with them through the foreign keys.
    An account is kept if anyone else has replied under one of its posts, so that deleting it can
    never cascade into another person's content (the API does not allow such replies)."""
    n = con.execute(
        f'DELETE FROM users WHERE {_TEMP} AND created_at < ? AND NOT EXISTS ('
        'SELECT 1 FROM posts mine JOIN posts reply ON reply.parent_id=mine.id '
        'WHERE mine.user_id=users.id AND reply.user_id<>users.id)', (_cutoff(),)).rowcount
    con.commit()
    return n


def start_cleaner(con, lock, seconds):
    """Purges expired accounts on a timer, so deletion does not depend on anyone visiting the site.
    Returns the event that stops the thread. It also stops when the database is closed."""
    stop = threading.Event()

    def run():
        while not stop.wait(seconds):
            try:
                with lock:
                    purge(con)
            except sqlite3.ProgrammingError:      # connection closed
                return
            except Exception:                     # e.g. database busy: try again next time
                logging.getLogger(__name__).exception('demo cleanup failed')

    threading.Thread(target=run, name='demo-cleaner', daemon=True).start()
    return stop


def visible_posts(column='user_id', viewer_is_demo=False):
    """SQL condition (one parameter: the viewer's user id, or 0) that hides temporary visitors' posts
    from everyone except their author. Temporary visitors also do not see posts of the old shared demo
    account. It only filters what is read. `column` is a fixed column name, never user input."""
    hidden = f'SELECT id FROM users WHERE {_TEMP}'
    if viewer_is_demo:
        hidden += f" UNION SELECT id FROM users WHERE is_demo=1 AND lower(email)='{LEGACY_EMAIL}'"
    return f'({column}=? OR {column} NOT IN ({hidden}))'
