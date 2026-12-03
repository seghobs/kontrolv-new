"""Synthetic fixtures only; all socket connections are forbidden."""
import json
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from unittest.mock import Mock, patch

import requests
import test_jobs
from app_core import account_limits as limits, create_app, instagram_api as api, storage
from app_core import session_state, automation
from app_core import direct_sender as dm


class AccountSafetyTests(unittest.TestCase):
    def setUp(self):
        test_jobs.JobTests.setUp(self)
        guard = patch('socket.socket.connect', side_effect=AssertionError('Real network forbidden'))
        guard.start(); self.addCleanup(guard.stop)

    def test_dm_budget_is_atomic_and_persistent_across_workers(self):
        with patch.object(limits.time, 'time', return_value=1000000):
            def attempt(_):
                try:
                    limits.reserve('alice', dm=True)
                    return True
                except limits.AccountLimited:
                    return False
            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual(sum(pool.map(attempt, range(4))), 1)
            limits.reserve('bob', dm=True)
            with self.assertRaises(limits.AccountLimited): limits.reserve('alice', dm=True)

    def test_remote_restriction_stops_reads_and_dm_and_honors_retry_after(self):
        with patch.object(limits.time, 'time', return_value=1000000):
            limits.observe('alice', 429, {'Retry-After': '7200'})
            for dm in (False, True):
                with self.assertRaises(limits.AccountLimited): limits.reserve('alice', dm=dm)
        with patch.object(limits.time, 'time', return_value=1007201): limits.reserve('alice')

    def test_hourly_and_daily_budgets_are_shared_across_jobs(self):
        with patch.dict('os.environ', {'IG_DM_PER_HOUR': '2', 'IG_DM_PER_DAY': '3'}):
            for now in (1000000, 1000020):
                with patch.object(limits.time, 'time', return_value=now): limits.reserve('alice', dm=True)
            with patch.object(limits.time, 'time', return_value=1000040):
                with self.assertRaises(limits.AccountLimited): limits.reserve('alice', dm=True)
            with patch.object(limits.time, 'time', return_value=1004000): limits.reserve('alice', dm=True)
            with patch.object(limits.time, 'time', return_value=1008000):
                with self.assertRaises(limits.AccountLimited): limits.reserve('alice', dm=True)

    def test_concurrency_leases_release_on_failure(self):
        with ExitStack() as stack:
            for _ in range(4): stack.enter_context(limits.active_request('alice'))
            with self.assertRaises(limits.AccountLimited):
                with limits.active_request('alice'): pass
        with self.assertRaises(ValueError):
            with limits.active_request('alice'): raise ValueError('synthetic')
        with limits.active_request('alice'): pass

    def test_saved_device_cookie_and_locale_replace_queued_identity_together(self):
        storage.upsert_token(dict(username='alice', token='new-token', user_agent='new-agent',
            android_id_yeni='new-android', device_id='new-uuid', is_active=True))
        state = dict(locale='en_US', timezone_offset=-14400, revision=8,
            direct_region_hint='region', http_cookies=[dict(name='sessionid', value='new-cookie',
            domain='i.instagram.com', path='/')])
        with limits.transaction() as conn:
            conn.execute('INSERT INTO key_value(key,value) VALUES (?,?)', ('session_state_alice', json.dumps(state)))
        client = api.PersistedSession(); client.account_username = 'alice'
        prepared = client.prepare_request(requests.Request('POST', 'https://i.instagram.com/api/v1/test/',
            headers={'Authorization':'old-token', 'Cookie':'sessionid=old-cookie',
                     'x-ig-app-locale':'tr_TR', 'x-bloks-version-id':'old-hash'},
            data={'_uuid':'old-uuid','device_id':'android-old'}))
        self.assertEqual(prepared.headers['authorization'], 'new-token')
        self.assertEqual(prepared.headers['x-ig-device-id'], 'new-uuid')
        self.assertEqual(prepared.headers['x-ig-app-locale'], 'en_US')
        self.assertEqual(prepared.headers['cookie'], 'sessionid=new-cookie')
        self.assertIn('_uuid=new-uuid', prepared.body)
        self.assertEqual(prepared.headers['ig-u-ig-direct-region-hint'], 'region')
        self.assertNotIn('ig-set-ig-u-ig-direct-region-hint', prepared.headers)
        self.assertNotIn('x-bloks-version-id', prepared.headers)
        self.assertFalse(any(key.lower().startswith('x-bloks-prism-') for key in prepared.headers))
        self.assertEqual(prepared.session_revision, 8)

    def test_csrf_and_group_access_require_valid_session(self):
        with patch('app_core.init_storage'): app = create_app()
        app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False, WTF_CSRF_ENABLED=True)
        client = app.test_client()
        with patch('app_core.routes.main.fetch_group_threads_with_failover') as fetch:
            self.assertEqual(client.get('/api/get_groups').status_code, 401)
            fetch.assert_not_called()
        with client.session_transaction() as session: session['admin_logged_in'] = True
        self.assertEqual(client.post('/api/save_selected_post', json={}).status_code, 400)
        html = client.get('/').text
        token = re.search(r'name="csrf-token" content="([^"]+)"', html)[1]
        with patch('app_core.routes.main.fetch_group_threads_with_failover', return_value={'ok': True, 'groups': []}):
            self.assertEqual(client.get('/api/get_groups').status_code, 200)
        # With a valid CSRF header, input validation is reached (not a CSRF error).
        response = client.post('/api/save_selected_post', json={}, headers={'X-CSRFToken':token})
        self.assertNotEqual(response.json.get('error'), 'csrf')

    def test_automation_test_mode_never_calls_any_sender(self):
        with ExitStack() as stack:
            stack.enter_context(patch('app_core.token_service.get_working_active_token', return_value={'username':'synthetic'}))
            stack.enter_context(patch.object(api, 'fetch_group_members', return_value={'ok':True,'usernames':['alice','bob']}))
            media = stack.enter_context(patch.object(api, 'fetch_group_media', return_value={'ok':True,'posts':[{'id':'1','code':'ABC','username':'owner'}]}))
            stack.enter_context(patch.object(automation, '_fetch_comment_details', return_value=({'alice'},2,True,[])))
            stack.enter_context(patch.object(automation, 'load_automations', return_value={'123':{'notify_username':'owner'}}))
            stack.enter_context(patch.object(automation.time, 'sleep'))
            sends = [stack.enter_context(patch.object(automation, name, side_effect=AssertionError('Test sent DM')))
                     for name in ('_send_dm_to_user','_send_dm')]
            result = automation.run_automation_for_thread('123', test_mode=True)
            self.assertEqual(result['links'][0]['eksikler'], ['bob'])
            self.assertTrue(media.call_args.kwargs['complete'])
            for send in sends: send.assert_not_called()

    def test_own_items_and_delete_no_longer_use_uninitialized_username(self):
        account = dict(username='alice', token='synthetic', user_agent='test', device_id='uuid', android_id_yeni='android')
        client = Mock()
        client.get.return_value = Mock(status_code=200)
        client.get.return_value.json.return_value = {'thread':{'items':[]}}
        client.post.return_value = Mock(status_code=200)
        client.post.return_value.json.return_value = {'status':'fail'}
        with patch.object(api, '_get_http_session', return_value=client), patch.object(api, 'extract_user_id_from_token', return_value='1'):
            api.fetch_own_thread_items(account, '123')
            self.assertFalse(api.delete_thread_item(account, '123', '456')['ok'])
        client.get.assert_called_once(); client.post.assert_called_once()

    def test_restricted_dm_blocks_a_different_job_without_transport_retry(self):
        account = dict(username='alice', token='synthetic', user_agent='test',
            android_id_yeni='android', device_id='uuid', is_active=True)
        storage.upsert_token(account)
        response = requests.Response(); response.status_code = 429
        response._content = b'{"message":"feedback_required"}'
        with patch.object(dm, '_post_once', return_value=response) as post, patch.object(api, 'build_auth_headers', return_value={}):
            first = dm.send_text('123', 'hello', account, request_id='first-job')
            second = dm.send_text('456', 'hello', account, request_id='second-job')
        self.assertEqual(first.code, 'restricted')
        self.assertEqual(second.code, 'account_limited')
        self.assertEqual(post.call_count, 1)

    def test_everyone_commands_use_utf16_and_never_apply_to_individual_dm(self):
        account = dict(device_id='uuid', android_id_yeni='android')
        _, payload = dm.build_payload('123', '😀 @everyone hello @everyone', account, '1', mention_everyone=True)
        commands = json.loads(payload['commands'])
        self.assertEqual(commands[0], dict(offset=3, length=10, type=3))
        self.assertEqual(commands[1]['offset'], 20)
        self.assertEqual(payload['text'].count('@\u200deveryone'), 2)
        _, individual = dm.build_payload('123', '@everyone hello', account, '1', to_user=True, mention_everyone=True)
        self.assertNotIn('commands', individual)
        self.assertEqual(individual['text'], '@everyone hello')

    def test_unverified_group_mention_never_sends(self):
        account = dict(username='alice', token='synthetic', user_agent='test',
            android_id_yeni='android', device_id='uuid', is_active=True)
        storage.upsert_token(account)
        with patch.object(dm, '_may_mention_everyone', return_value=False), patch.object(dm, '_post_once') as post:
            result = dm.send_text('123', '@everyone hello', account)
        self.assertEqual(result.code, 'mention_not_allowed')
        post.assert_not_called()

    def test_failed_mention_preflight_is_not_an_ambiguous_dm(self):
        account = dict(username='alice', token='synthetic', user_agent='test',
            android_id_yeni='android', device_id='uuid', is_active=True)
        storage.upsert_token(account)
        with patch.object(dm, '_may_mention_everyone', side_effect=requests.Timeout()), patch.object(dm, '_post_once') as post:
            result = dm.send_text('123', '@everyone hello', account)
        self.assertEqual(result.state, 'rejected')
        self.assertEqual(result.code, 'preflight_failed')
        post.assert_not_called()


if __name__ == '__main__': unittest.main()
