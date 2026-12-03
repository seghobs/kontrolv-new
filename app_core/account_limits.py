"""Persistent account-wide budgets. Local limits are not Instagram safety guarantees."""
import hashlib
import json
import os
import time
import uuid
from contextlib import contextmanager, asynccontextmanager
from email.utils import parsedate_to_datetime

from app_core.jobs import ControlStopped, transaction


class AccountLimited(ControlStopped):
    status = 429

    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


@contextmanager
def active_request(account):
    """Bound concurrent transports across processes, releasing after failures too."""
    if not account or account == '_default_':
        yield
        return
    lease = uuid.uuid4().hex
    now = time.time()
    with transaction() as conn:
        key = _key(account)
        state = _load(conn, key)
        active = {k: v for k, v in state.get('active', {}).items() if v > now}
        if state.get('blocked_until', 0) > now or len(active) >= 4:
            raise AccountLimited('Hesap beklemede veya eşzamanlı istek sınırı doldu.')
        active[lease] = now + 120
        state['active'] = active
        _save(conn, key, state)
    try:
        yield
    finally:
        with transaction() as conn:
            state = _load(conn, key)
            state.setdefault('active', {}).pop(lease, None)
            _save(conn, key, state)


@asynccontextmanager
async def async_request(request, username, *args, **kwargs):
    kwargs['allow_redirects'] = False
    with active_request(username):
        async with request(*args, **kwargs) as response:
            body = None
            if response.status >= 400:
                try:
                    body = json.loads(await response.text())
                except (ValueError, TypeError):
                    pass
            observe(username, response.status, response.headers, body)
            yield response


def _key(account):
    return 'account-budget-v1:' + hashlib.sha256(account.casefold().encode()).hexdigest()


def _load(conn, key):
    row = conn.execute('SELECT value FROM key_value WHERE key=?', (key,)).fetchone()
    return json.loads(row['value']) if row else {}


def _save(conn, key, value):
    conn.execute('INSERT OR REPLACE INTO key_value(key,value) VALUES (?,?)', (key, json.dumps(value)))


def ensure_available(account):
    """Check a persisted restriction without reserving another network request."""
    if not account or account == '_default_':
        return
    with transaction() as conn:
        if _load(conn, _key(account)).get('blocked_until', 0) > time.time():
            raise AccountLimited('Instagram hesap işlemleri beklemeye alındı.')


def reserve(account, *, dm=False):
    if not account or account == '_default_':
        return
    now = time.time()
    with transaction() as conn:
        key = _key(account)
        state = _load(conn, key)
        if state.get('blocked_until', 0) > now:
            raise AccountLimited('Instagram hesap işlemleri beklemeye alındı; daha sonra tekrar deneyin.')
        reads = [t for t in state.get('requests', []) if t > now - 60]
        if len(reads) >= max(1, int(os.getenv('IG_REQUESTS_PER_MINUTE', '120'))):
            raise AccountLimited('Hesabın ortak istek bütçesi doldu; daha sonra tekrar deneyin.')
        if dm:
            sent = [t for t in state.get('dm', []) if t > now - 86400]
            interval = max(1, int(os.getenv('IG_DM_INTERVAL_SECONDS', '10')))
            if (sum(t > now - 3600 for t in sent) >= max(1, int(os.getenv('IG_DM_PER_HOUR', '30')))
                    or len(sent) >= max(1, int(os.getenv('IG_DM_PER_DAY', '100')))):
                raise AccountLimited('Hesabın ortak DM bütçesi doldu; gönderim yapılmadı.')
            if sent and now - sent[-1] < interval:
                raise AccountLimited('Hesabın sonraki DM gönderimi için bekleniyor.', interval - (now - sent[-1]))
            state['dm'] = sent + [now]
        state['requests'] = reads + [now]
        _save(conn, key, state)


def reserve_dm(account):
    # Wait only for the short local spacing window. Never wait/retry a remote
    # rejection, a network write, an hourly quota or an ambiguous delivery.
    waited = 0
    while True:
        try:
            return reserve(account, dm=True)
        except AccountLimited as error:
            delay = error.retry_after
            if delay <= 0 or waited + delay > 60:
                raise
            time.sleep(delay)
            waited += delay


def observe(account, status, headers=None, body=None):
    if not account or account == '_default_':
        return
    body = body if isinstance(body, dict) else {}
    markers = ' '.join(str(body.get(k) or '').casefold() for k in ('message', 'error_type'))
    if status != 429 and not any(s in markers for s in (
            'feedback_required', 'please_wait_a_few_minutes', 'please wait a few minutes',
            'sentry_block', 'rate_limit_error', 'challenge_required')):
        return
    now = time.time()
    delay = max(60, int(os.getenv('IG_RESTRICTION_COOLDOWN_SECONDS', '3600')))
    retry = next((v for k, v in (headers or {}).items() if k.lower() == 'retry-after'), None)
    if retry:
        try:
            delay = max(delay, float(retry))
        except (ValueError, TypeError):
            try:
                delay = max(delay, parsedate_to_datetime(retry).timestamp() - now)
            except (ValueError, TypeError, OverflowError):
                pass
    with transaction() as conn:
        key = _key(account)
        state = _load(conn, key)
        state['blocked_until'] = max(state.get('blocked_until', 0), now + delay)
        _save(conn, key, state)
