"""Check submitted feedback and profile text without sending mail or writing data."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from django.test import Client

with patch('google.cloud.secretmanager.SecretManagerServiceClient') as secrets, \
        patch('google.cloud.ndb.Client'), patch.dict(os.environ):
    secrets.return_value.access_secret_version.return_value.payload.data = b'local-test-secret'
    import main


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.client = Client(HTTP_HOST='www.admonymous.co')
        self.target = main.User(username='reader', name='Reader',
                                google_account_str='reader@example.org')
        for target, value in [('main.get_user_by_username', self.target),
                              ('main.reserve_feedback', main.Delivery('saved', self.target.google_account_str)),
                              ('main.filt.decide', True)]:
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

        txn = patch('main.ndb.transaction', side_effect=lambda callback: callback())
        txn.start()
        self.addCleanup(txn.stop)

    def test_feedback_page_policy_and_post_only_forms(self):
        response = self.client.get('/reader', secure=True)
        self.assertIn("script-src 'self';", response['Content-Security-Policy'])
        self.assertIn('no-store', response['Cache-Control'])
        self.assertIn(b'src="/static/pages.js"', response.content)
        self.assertNotIn(b'jquery', response.content)
        for path in ('/reader/post', '/post_home'):
            self.assertEqual(self.client.get(path, secure=True).status_code, 405)

    def test_suggestions_use_local_script_and_fragment_links(self):
        response = self.client.get('/suggestions', secure=True)
        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        self.assertEqual(page.lower().count('<script'), 1)
        self.assertIn('src="/static/pages.js"', page)
        for topic in ('giving', 'receiving', 'anonymity', 'faq'):
            self.assertIn(f'<a href="#{topic}">', page)
            self.assertIn(f'<a name="{topic}">', page)

    def test_existing_feedback_rendered_with_current_formatting_policy(self):
        stored = SimpleNamespace(key=SimpleNamespace(id=lambda: 42), create_date=None,
                                 author='Alex &amp; <b>Sam</b>',
                                 body='<strong>Good</strong> &amp; <a href="/">thanks</a>')
        main.prepare_responses_for_display([stored])
        page = main.render(self.client.get('/', secure=True).wsgi_request, 'home.html',
                           {'user': self.target, 'responses': [stored]}).content.decode()
        self.assertIn('Alex &amp; &lt;b&gt;Sam&lt;/b&gt;', page)
        self.assertIn('<strong>Good</strong> &amp; thanks', page)
        self.assertIn('data-delete-response="42"', page)

    def test_textile_formatting_in_storage_and_email(self):
        with patch.object(main, 'Response') as entity, \
                patch.object(main.email.EmailMessage, 'send', autospec=True) as send:
            response = self.client.post('/reader/post', {
                'author': '<b>Pat</b>&#10;Smith',
                'body': '*Nice* _work_ & thanks!\n\n"Read more":https://example.org/page',
            }, secure=True)
        self.assertEqual(response.status_code, 200)
        entity.return_value.put.assert_called_once_with()
        stored = entity.call_args.kwargs
        self.assertEqual(stored['author'], 'Pat Smith')
        body = stored['body']
        self.assertIn('<strong>Nice</strong> <em>work</em> &amp; thanks!', body)
        self.assertIn('Read more', body)
        self.assertNotIn('<a ', body)
        self.assertNotIn('https://example.org', body)
        send.assert_called_once()
        self.assertIn(body, send.call_args.args[0].html)

    def test_plain_comparisons_and_block_breaks(self):
        self.assertEqual(main.sanitize_user_input('x<y'), 'x&lt;y')
        self.assertEqual(main.sanitize_user_input('<b>Compare</b> A<B here'),
                         'Compare A&lt;B here')
        self.assertEqual(main.sanitize_user_input('<p>One</p><p>Two</p>'), 'One\nTwo')
        self.assertEqual(main.sanitize_user_input('<ul><li>One</li><li>Two</li></ul>'),
                         'One\nTwo')

    def test_comparison_and_line_break_reach_storage_and_email(self):
        with patch.object(main, 'Response') as entity, \
                patch.object(main.email.EmailMessage, 'send', autospec=True) as send:
            response = self.client.post('/reader/post', {
                'body': ' How does A<B compare?\nPlease explain.',
            }, secure=True)
        self.assertEqual(response.status_code, 200)
        body = entity.call_args.kwargs['body']
        self.assertIn('How does A&lt;B compare?<br>\nPlease explain.', body)
        self.assertIn(body, send.call_args.args[0].html)

    def test_html_policy(self):
        formatted = main.sanitize_feedback_html(
            '<p class="note" lang="en"><strong title="extra">hello</strong>'
            '<!--hidden--><img src="picture.png"><a href="/other">there</a></p>'
            '<script>hidden</script><style>hidden</style>'
        )
        self.assertEqual(formatted, '<p><strong>hello</strong>there</p>')
        self.assertEqual(main.sanitize_feedback_html(formatted), formatted)

    def test_accepted_and_suppressed_activity_despite_same_http_response(self):
        with patch.object(main, 'Response') as entity, \
                patch.object(main.email.EmailMessage, 'send', return_value=True) as send, \
                patch.object(main.activity, 'count') as count:
            accepted = self.client.post('/reader/post', {'body': 'hello'}, secure=True)
            hidden = self.client.post('/reader/post', {'email': 'hidden'}, secure=True)
            with patch('main.reserve_feedback', return_value=main.Delivery('suppressed')):
                limited = self.client.post('/reader/post', {'body': 'again'}, secure=True)
            with patch('main.reserve_feedback', return_value=main.Delivery('mail_limited')):
                saved = self.client.post('/reader/post', {'body': 'hello'}, secure=True)
        for response in (accepted, hidden, limited, saved):
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'Feedback successfully submitted', response.content)
        self.assertEqual(entity.return_value.put.call_count, 2)
        send.assert_called_once()
        self.assertEqual([call.args[0] for call in count.call_args_list],
                         ['feedback_accepted', 'mail_reserved', 'mail_accepted',
                          'feedback_suppressed', 'feedback_suppressed', 'feedback_accepted',
                          'mail_limited'])

    def test_no_visible_content_is_rejected(self):
        with patch.object(main, 'Response') as entity, \
                patch.object(main.email.EmailMessage, 'send') as send:
            for body in ['<b></b>', '<!--comment-->', '&nbsp;', '!https://example.org/photo.png!']:
                with self.subTest(body=body):
                    response = self.client.post('/reader/post', {'body': body}, secure=True)
                    self.assertEqual(response.status_code, 400)
        entity.assert_not_called()
        send.assert_not_called()

    def test_plain_text_profile_and_topics_round_trip(self):
        self.target.name = main.sanitize_single_line_user_input('<b>A & B</b>')
        self.target.message = main.sanitize_user_input('2 < 3\n<b>Thanks</b>')
        long_topic = 'a' + '\u00a0' * 198 + 'b'
        self.target.feedback_topics = main.canonicalize_feedback_topics(
            'Cats & dogs\n<i>Writing</i>\n' + long_topic, main.sanitize_user_input)
        page = self.client.get('/reader', secure=True).content.decode()
        self.assertIn('A &amp; B', page)
        self.assertIn('2 &lt; 3<br/>\nThanks', page)
        self.assertIn('<li>Cats &amp; dogs</li>', page)
        self.assertIn('<li>Writing</li>', page)
        form = main.get_profile_form_values(self.target)
        self.assertEqual(form['name_form_value'], 'A & B')
        self.assertEqual(form['message_form_value'], '2 < 3\nThanks')
        self.assertEqual(form['feedback_topics_form_value'], 'Cats & dogs\nWriting\n' + long_topic)
