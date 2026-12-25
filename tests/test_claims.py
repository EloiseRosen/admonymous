"""Only run integration cases with a loopback Datastore emulator."""
from concurrent.futures import ThreadPoolExecutor
import os
import re
import threading
import unittest
from unittest.mock import patch
import uuid

from django.test import Client
from google.auth.credentials import AnonymousCredentials
from google.cloud import ndb

with patch('google.cloud.secretmanager.SecretManagerServiceClient') as secrets, \
        patch('google.cloud.ndb.Client'), patch.dict(os.environ):
    secrets.return_value.access_secret_version.return_value.payload.data = b'local-test-secret'
    import main


class ClaimTests(unittest.TestCase):
    def test_reserved_names_do_not_touch_storage(self):
        for name in ('Login', 'logout', 'STATIC', 'Post_home', 'admonymous',
                     'contact', 'suggestions', 'delete_username', 'oauth-callback'):
            self.assertIsNone(main.save_profile(main.User(), main.normalize_username(name),
                                                'test', '', ''))

    def test_form_suggests_but_does_not_publish_a_username(self):
        user = main.User(name='This Person')
        self.assertEqual(main.get_profile_form_values(user)['username_form_value'], 'this-person')
        self.assertIsNone(user.username)
        page = main.render(None, 'home.html', {'user': user}).content
        self.assertNotIn(b'My public page', page)
        self.assertIn(b'Log out', page)
        self.assertIn(b'Delete user account', page)


@unittest.skipUnless(re.fullmatch(r'127\.0\.0\.1:\d+', os.environ.get('DATASTORE_EMULATOR_HOST', '')),
                     'Set DATASTORE_EMULATOR_HOST to a loopback emulator')
class DatastoreTests(unittest.TestCase):
    def setUp(self):
        self.client = ndb.Client(project='offline-tests', namespace=uuid.uuid4().hex,
                                 credentials=AnonymousCredentials())
        self.enterContext(self.client.context(cache_policy=False))

    def user(self, username=None):
        user = main.User(username=username, google_account_str='synthetic@example.org')
        user.put()
        return user

    def save(self, user, username):
        return main.save_profile(user, main.normalize_username(username), 'Test', '', '')

    def race(self, function, inputs):
        start = threading.Barrier(len(inputs))

        def run(item):
            with self.client.context(cache_policy=False):
                start.wait(timeout=5)
                return function(item)

        with ThreadPoolExecutor(max_workers=len(inputs)) as pool:
            return list(pool.map(run, inputs))

    def test_public_link_is_visible_only_after_an_exclusive_claim(self):
        import ndb_middleware
        user = self.user()
        browser = Client(HTTP_HOST='www.admonymous.co')
        session = browser.session
        session['user_key'] = user.key.urlsafe().decode()
        session['auth_session_version'] = main.AUTH_SESSION_VERSION
        session.save()
        browser.cookies[main.settings.SESSION_COOKIE_NAME] = session.session_key
        # Middleware opens a fresh NDB context on the request thread.
        def exercise_browser():
            self.assertNotIn(b'My public page', browser.get('/', secure=True).content)
            form = {'name': 'Reader', 'username': 'Test Reader'}
            saved = browser.post('/post_home', form, secure=True)
            self.assertIn(b'https://www.admonymous.co/test_reader', saved.content)
            self.assertIn(b'My public page', browser.get('/', secure=True).content)
            with patch.object(main.email.EmailMessage, 'send', return_value=True) as mail:
                result = browser.post('/test_reader/post', {'body': 'Feedback'}, secure=True)
                self.assertEqual(result.status_code, 200)
                mail.assert_called_once()
            self.assertIn(b'Feedback', browser.get('/', secure=True).content)
            with self.client.context():
                self.user('test_reader')
            private = browser.get('/', secure=True)
            self.assertIn(b'Your public link is unavailable', private.content)
            self.assertNotIn(b'My public page', private.content)
            self.assertIn(b'Feedback', private.content)
            self.assertEqual(browser.get('/test_reader', secure=True).status_code, 404)
            self.assertEqual(browser.post('/test_reader/post', {'body': 'Test'}, secure=True).status_code, 404)

        with patch.object(ndb_middleware, 'client', self.client), ThreadPoolExecutor(1) as worker:
            worker.submit(exercise_browser).result()
        self.assertEqual(main.Response.query().count(), 1)

    def test_racing_claims_allow_one_owner(self):
        users = [self.user() for _ in range(4)]
        results = self.race(lambda user: self.save(user, 'Test Person'), users)
        winners = [user for user in results if user]
        self.assertEqual(len(winners), 1)
        self.assertEqual(main.get_user_by_username('test_person').key, winners[0].key)

    def test_legacy_duplicate_does_not_silently_transfer(self):
        one, two = self.user('legacy'), self.user('legacy')
        self.assertIsNone(main.get_user_by_username('legacy'))
        self.assertIsNone(self.save(one, 'legacy'))
        self.assertIsNotNone(self.save(one, 'fresh'))
        self.assertIsNone(main.get_user_by_username('legacy'))
        self.assertIsNone(self.save(two, 'legacy'))
        self.assertIsNotNone(self.save(two, 'other'))

    def test_rename_and_delete_invalidate_old_forms_and_links(self):
        user = self.user('legacy')
        self.assertEqual(main.get_user_by_username('legacy').key, user.key)
        self.assertIsNone(self.save(self.user(), 'legacy'))
        updated = self.save(user, 'modern')
        self.assertIsNone(self.save(user, 'stale'))
        self.assertIsNone(self.save(self.user(), 'legacy'))
        self.assertEqual(main.store_feedback(user, 'test', 'test').outcome, 'unavailable')
        self.assertEqual(main.store_feedback(updated, 'test', 'test').outcome, 'saved')
        main.delete_account(user.key)
        self.assertIsNone(self.save(self.user(), 'modern'))
        self.assertEqual(main.store_feedback(updated, 'test', 'test').outcome, 'unavailable')
        self.assertIsNone(main.recipient_budget_key(user.key).get())
        self.assertEqual(main.Response.query().count(), 0)

    def test_contact_is_reserved_and_no_write_on_get(self):
        contact = main.get_user_by_username('admonymous')
        self.assertIsNone(contact.key.get())
        self.assertTrue(main.store_feedback(contact, 'test', 'test').recipient)
        self.assertEqual(main.get_user_by_username('admonymous').key, contact.key)
        self.assertEqual(main.User.query().count(), 1)

    def test_interrupted_deletion_closes_inbox_and_can_resume(self):
        user = self.user('legacy')
        main.store_feedback(user, 'test', 'test')
        with patch('main.ndb.delete_multi', side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                main.delete_account(user.key)
        self.assertIsNone(main.get_user_by_username('legacy'))
        self.assertIsNone(self.save(user, 'fresh'))
        self.assertEqual(main.store_feedback(user, 'test', 'test').outcome, 'unavailable')
        main.delete_account(user.key)
        self.assertIsNone(user.key.get())
        self.assertEqual(main.Response.query().count(), 0)

    def test_mail_limit_preserves_feedback_and_resets(self):
        user = self.user('legacy')
        with patch.object(main, 'RECIPIENT_NOTICES', 1), patch.object(main, 'RECIPIENT_MESSAGES', 2):
            first, second, third = [main.store_feedback(user, 'test', 'test') for _ in range(3)]
            self.assertTrue(first.recipient)
            self.assertTrue(first.last_notice)
            self.assertIsNone(second.recipient)
            self.assertEqual(second.outcome, 'mail_limited')
            self.assertEqual(third.outcome, 'suppressed')
            self.assertEqual(main.Response.query().count(), 2)
            with patch('main.time.time', return_value=main.time.time() + 3600):
                self.assertTrue(main.store_feedback(user, 'test', 'test').recipient)

    def test_site_limits_across_recipients_and_workers(self):
        with patch.object(main, 'SITE_NOTICES', 1), patch.object(main, 'SITE_MESSAGES', 2):
            results = self.race(lambda user: main.store_feedback(user, 'test', 'test'),
                                [self.user(f'user{i}') for i in range(4)])
        self.assertEqual(sum(bool(result.recipient) for result in results), 1)
        self.assertEqual(sum(result.outcome == 'suppressed' for result in results), 2)
        self.assertEqual(main.Response.query().count(), 2)
