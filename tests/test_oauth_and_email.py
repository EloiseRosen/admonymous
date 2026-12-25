"""Offline regression tests. Run with python -m unittest discover -s tests."""
import base64
import hashlib
import io
import json
import os
import unittest
from unittest.mock import Mock, patch, call
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import requests
from django.test import Client
from oauthlib.oauth2 import InvalidGrantError, MismatchingStateError

# The app reads keys and constructs an NDB client at import time.
with patch('google.cloud.secretmanager.SecretManagerServiceClient') as secrets, \
        patch('google.cloud.ndb.Client'), patch.dict(os.environ):
    secrets.return_value.access_secret_version.return_value.payload.data = b'local-test-secret'
    import main
from helpers import email


def google_response(body, status=200):
    response = requests.Response()
    response.request = requests.Request('POST', 'https://example.org/').prepare()
    response.status_code = status
    response._content = json.dumps(body).encode()
    return response


class SignInTests(unittest.TestCase):
    def setUp(self):
        self.client = Client(HTTP_HOST='www.admonymous.co')
        self.start_patch = patch('main.get_secret_value', return_value='test-only')
        self.start_patch.start()
        self.addCleanup(self.start_patch.stop)
        transport = patch('requests.adapters.HTTPAdapter.send')
        self.send = transport.start()
        self.addCleanup(transport.stop)
        self.state = self.login()

    def login(self):
        response = self.client.get('/login', secure=True)
        self.assertEqual(response.status_code, 302)
        self.login_params = parse_qs(urlsplit(response.url).query)
        return self.login_params['state'][0]

    def callback(self, **params):
        return self.client.get('/oauth-callback', params, secure=True)

    def assert_retry(self, response, status=400):
        self.assertEqual(response.status_code, status)
        self.assertIn(b'href="/login"', response.content)
        self.assertNotIn(b'private-code', response.content)
        self.assertNotIn(b'google-analytics', response.content)
        self.assertEqual(response['Referrer-Policy'], 'no-referrer')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertNotIn('user_key', self.client.session)

    def test_two_tabs_and_cancellation(self):
        first_verifier = self.client.session['oauth_code_verifier']
        second = self.login()
        second_verifier = self.client.session['oauth_code_verifier']
        self.assertNotEqual(first_verifier, second_verifier)
        self.assert_retry(self.callback(state=self.state, code='private-code'))
        self.assertEqual(self.client.session['oauth_state'], second)
        self.assertEqual(self.client.session['oauth_code_verifier'], second_verifier)
        canceled = self.callback(state=second, error='access_denied')
        self.assert_retry(canceled)
        self.assertIn(b'Sign-in canceled', canceled.content)
        self.assertNotIn('oauth_state', self.client.session)
        self.assertNotIn('oauth_code_verifier', self.client.session)
        self.assert_retry(self.callback(state=second, code='private-code'))
        self.send.assert_not_called()

    def test_login_started_before_pkce_requires_retry(self):
        session = self.client.session
        del session['oauth_code_verifier']
        session.save()
        self.client.cookies[main.settings.SESSION_COOKIE_NAME] = session.session_key
        self.assert_retry(self.callback(state=self.state, code='private-code'))
        self.assertNotIn('oauth_state', self.client.session)
        self.send.assert_not_called()

    def test_invalid_or_missing_parameters(self):
        for state in ['', 'mismatch', '☺', [self.state, 'other']]:
            with self.subTest(state=state):
                self.assert_retry(self.callback(state=state, code='private-code'))
        self.assert_retry(self.callback(state=self.state, code=['one', 'two']))
        self.assert_retry(self.callback(state=self.login()))
        self.client.cookies.clear()
        self.assert_retry(self.callback(state=self.state, code='private-code'))
        self.send.assert_not_called()

    def test_expired_sign_in(self):
        now = main.time.time()
        with patch('main.time.time', return_value=now + main.OAUTH_STATE_LIFETIME + 1):
            self.assert_retry(self.callback(state=self.state, code='private-code'))
        self.assertNotIn('oauth_code_verifier', self.client.session)
        self.send.assert_not_called()

    def test_library_rejection(self):
        for error in (MismatchingStateError(), InvalidGrantError()):
            with patch.object(main.google_auth_oauthlib.flow.Flow, 'fetch_token', side_effect=error):
                self.assert_retry(self.callback(state=self.login(), code='private-code'))
        self.send.assert_not_called()

    def token(self):
        return google_response({'access_token': 'test-token', 'token_type': 'Bearer',
                                'expires_in': 3600, 'scope': ' '.join(main.SCOPES)})

    def test_timeouts_and_bad_userinfo(self):
        for responses in ([requests.Timeout('private-code')], [self.token(), requests.Timeout()],
                          [self.token(), google_response({'email': 'wrong@example.org'}, 503)]):
            self.send.side_effect = responses
            with self.assertLogs(level='WARNING') as logs:
                self.assert_retry(self.callback(state=self.login(), code='private-code'), 503)
            self.assertNotIn('private-code', str(logs.output))
        self.assertTrue(all(c.kwargs['timeout'] == main.OAUTH_TIMEOUT for c in self.send.call_args_list))

    def test_login_uses_allowed_host_and_online_access(self):
        self.assertEqual(self.login_params['access_type'], ['online'])
        response = self.client.get('/login', secure=True, HTTP_X_FORWARDED_HOST='other.example')
        params = parse_qs(urlsplit(response.url).query)
        self.assertEqual(params['redirect_uri'], ['https://www.admonymous.co/oauth-callback'])
        self.assertEqual(self.client.get('/login', secure=True, HTTP_HOST='other.example').status_code, 400)

    def test_requires_verified_email_before_account_lookup(self):
        with patch.object(main, 'User') as user:
            for info in ({'email': 'user@example.org'},
                         {'email': 'user@example.org', 'email_verified': False},
                         {'email': 'user@example.org', 'email_verified': 'false'}):
                self.send.side_effect = [self.token(), google_response(info)]
                self.assert_retry(self.callback(state=self.login(), code='private-code'))
            user.query.assert_not_called()

    def test_signup_needs_explicit_username_claim(self):
        self.send.side_effect = [self.token(), google_response({
            'email': 'user@example.org', 'email_verified': True, 'name': 'New Person',
        })]
        with patch.object(main, 'User') as user:
            user.query.return_value.get.return_value = None
            user.return_value.key.urlsafe.return_value = b'user-id'
            response = self.callback(state=self.state, code='private-code')
        self.assertEqual(response.url, '/')
        user.assert_called_once_with(google_account_str='user@example.org', name='New Person')
        user.return_value.put.assert_called_once()

    def test_success_and_replay(self):
        self.send.side_effect = [self.token(), google_response({'email': 'user@example.org', 'email_verified': True})]
        with patch.object(main, 'User') as user:
            user.query.return_value.get.return_value.key.urlsafe.return_value = b'user-id'
            response = self.callback(state=self.state, code='private-code')
        self.assertEqual(response.url, '/')
        self.assertEqual(self.client.session['user_key'], 'user-id')
        self.assertNotIn('oauth_state', self.client.session)
        self.assertNotIn('oauth_code_verifier', self.client.session)
        # Check the actual token request, since a mocked Google response would
        # succeed even if the callback lost the verifier.
        request = self.send.call_args_list[0].args[0]
        self.assertEqual(request.url, 'https://oauth2.googleapis.com/token')
        fields = parse_qs(request.body)
        self.assertEqual(fields['redirect_uri'], self.login_params['redirect_uri'])
        verifier, = fields['code_verifier']
        digest = hashlib.sha256(verifier.encode('ascii')).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')
        self.assertEqual(self.login_params['code_challenge_method'], ['S256'])
        self.assertEqual(self.login_params['code_challenge'], [challenge])
        self.assertNotIn('code_verifier', self.login_params)
        self.assertEqual(self.callback(state=self.state, code='private-code').status_code, 400)
        self.assertEqual(self.send.call_count, 2)


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.mail = email.EmailMessage('sender@example.org', 'private@example.org', 'private subject')
        self.mail.body = 'private feedback'
        self.mail.html = '<p>private feedback</p>'
        for target, name in [('urllib.request.OpenerDirector.open', 'send'), ('helpers.email.time.sleep', 'sleep')]:
            p = patch(target)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)
        env = patch.dict(os.environ, SENDGRID_API_KEY='local-test-key')
        env.start()
        self.addCleanup(env.stop)

    def failure(self, status, headers=None):
        return HTTPError('https://example.org', status, 'private error', headers or {},
                         io.BytesIO(b'private feedback'))

    def test_recovers_after_temporary_failures_with_timeout(self):
        accepted = Mock()
        accepted.getcode.return_value = 202
        self.send.side_effect = [self.failure(503), URLError(ConnectionRefusedError()), accepted]
        with self.assertNoLogs(level='ERROR'):
            self.mail.send()
        self.assertEqual(self.sleep.call_args_list, [call(0.5), call(1.0)])
        self.assertEqual(self.send.call_count, 3)
        for sent in self.send.call_args_list:
            self.assertEqual(sent.kwargs['timeout'], email.SEND_TIMEOUT)
            payload = json.loads(sent.args[0].data)
            self.assertFalse(payload['tracking_settings']['click_tracking']['enable'])

    def test_exhaustion_alerts_once_without_private_fields(self):
        self.send.side_effect = [self.failure(503) for _ in range(3)]
        with self.assertLogs(level='ERROR') as logs:
            self.mail.send()
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('admonymous_notification_failed status=503 attempts=3', logs.output[0])
        self.assertNotIn('private', logs.output[0])

    def test_permanent_rejection_long_cooldown_and_unknown_delivery(self):
        for error in (self.failure(400), self.failure(429, {'Retry-After': '60'}),
                      TimeoutError('private error')):
            self.send.reset_mock()
            self.send.side_effect = error
            with self.assertLogs(level='ERROR') as logs:
                self.mail.send()
            self.assertEqual(self.send.call_count, 1)
            self.sleep.assert_not_called()
            self.assertNotIn('private', str(logs.output))
