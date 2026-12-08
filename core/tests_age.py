"""
Tests for the optional Didit age restriction. Didit is never called for real:
the two functions that go over the network are patched where used.
"""
import hashlib
import hmac
import json
import time

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from rest_framework.authtoken.models import Token

from core import age_verification, didit_client
from core.models import AgeVerification, Board, Post, SiteSettings, Thread, User

DIDIT = dict(
    DIDIT_API_KEY='test-key',
    DIDIT_WORKFLOW_ID='test-workflow',
    DIDIT_WEBHOOK_SECRET='test-secret',
    SITE_URL='https://chan.example',
)


def sign(canonical, secret='test-secret'):
    return hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()


def turn_restriction_on():
    site = SiteSettings.get()
    site.require_age_verification = True
    site.save()


@override_settings(**DIDIT)
class SettingsTests(TestCase):
    def test_restriction_is_off_by_default(self):
        self.assertFalse(SiteSettings.get().require_age_verification)

    def test_can_be_switched_on_when_didit_is_configured(self):
        site = SiteSettings.get()
        site.require_age_verification = True
        site.full_clean()

    def test_cannot_be_switched_on_without_every_didit_value(self):
        for name in ('DIDIT_API_KEY', 'DIDIT_WORKFLOW_ID', 'DIDIT_WEBHOOK_SECRET'):
            with self.subTest(name), override_settings(**{name: ''}):
                site = SiteSettings.get()
                site.require_age_verification = True
                with self.assertRaises(ValidationError) as caught:
                    site.full_clean()
                self.assertIn('require_age_verification', caught.exception.message_dict)

    def test_public_site_settings_include_the_switch(self):
        response = self.client.get('/api/site-settings/')
        self.assertIs(response.json()['require_age_verification'], False)


@override_settings(**DIDIT)
class SignatureTests(TestCase):
    def headers(self, signature, timestamp=None):
        return {'X-Signature-V2': signature, 'X-Timestamp': str(timestamp or int(time.time()))}

    def test_accepts_the_canonical_form(self):
        # Sent unsorted, with a whole float and non-ASCII text.
        payload = {'status': 'Approved', 'score': 80.0, 'name': 'Zoë', 'a': [{'z': 1.5, 'b': 2.0}]}
        canonical = '{"a":[{"b":2,"z":1.5}],"name":"Zoë","score":80,"status":"Approved"}'
        didit_client.verify_webhook(payload, self.headers(sign(canonical)))

    def test_rejects_a_tampered_payload(self):
        signature = sign('{"status":"Declined"}')
        with self.assertRaises(didit_client.DiditSignatureError):
            didit_client.verify_webhook({'status': 'Approved'}, self.headers(signature))

    def test_rejects_an_old_timestamp(self):
        headers = self.headers(sign('{"status":"Approved"}'), int(time.time()) - 301)
        with self.assertRaises(didit_client.DiditSignatureError):
            didit_client.verify_webhook({'status': 'Approved'}, headers)

    def test_rejects_missing_or_malformed_headers(self):
        good = sign('{}')
        for headers in ({}, self.headers(''), self.headers('é'),
                        {'X-Signature-V2': good, 'X-Timestamp': 'soon'}):
            with self.subTest(headers=headers), self.assertRaises(didit_client.DiditSignatureError):
                didit_client.verify_webhook({}, headers)


class StatusMappingTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username='sam', password='password123')
        self.record = AgeVerification.objects.create(user=user, status='pending', session_id='s1')

    def apply(self, didit_status, starting='pending'):
        self.record.status = starting
        self.record.save()
        age_verification.apply_status(self.record, didit_status)
        self.record.refresh_from_db()
        return self.record.status

    def test_decisions(self):
        self.assertEqual(self.apply('Approved'), 'approved')
        self.assertIsNotNone(self.record.verified_at)
        self.assertEqual(self.apply('Declined'), 'declined')

    def test_given_up_sessions_can_be_retried(self):
        for didit_status in ('Abandoned', 'Expired'):
            self.assertEqual(self.apply(didit_status), 'not_started')

    def test_unfinished_statuses_stay_pending(self):
        for didit_status in ('Not Started', 'In Progress', 'In Review', 'Awaiting User', 'something new', ''):
            self.assertEqual(self.apply(didit_status), 'pending')

    def test_a_late_event_never_undoes_a_decision(self):
        for final in ('approved', 'declined'):
            for didit_status in ('In Progress', 'Abandoned', 'Expired'):
                self.assertEqual(self.apply(didit_status, starting=final), final)

    def test_expired_kyc_must_verify_again(self):
        self.assertEqual(self.apply('Kyc Expired', starting='approved'), 'not_started')
        self.assertIsNone(self.record.verified_at)


@override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}, **DIDIT)
class EnforcementTests(TestCase):
    def setUp(self):
        site = SiteSettings.get()
        site.federation_enabled = False
        site.enable_private_messages = True
        site.save()
        self.user = User.objects.create_user(username='sam', password='password123')
        self.other = User.objects.create_user(username='alex', password='password123')
        self.board = Board.objects.create(slug='tech', name='Tech')
        self.thread = Thread.objects.create(board=self.board, author=self.other, title='Hello', body='Hi')
        dm_board = Board.objects.create(slug='dm-test', name='DM', is_system=True)
        self.dm = Thread.objects.create(board=dm_board, author=self.other, title='Secret',
                                        body='psst', is_private_message=True)
        self.dm.participants.add(self.user, self.other)
        Post.objects.create(thread=self.dm, author=self.other, body='meet-me-at-noon')
        self.sign_in(self.user)

    def sign_in(self, user):
        token, _ = Token.objects.get_or_create(user=user)
        self.client.defaults['HTTP_AUTHORIZATION'] = f'Token {token.key}'

    def call(self, method, path, data=None):
        if method == 'get':
            return self.client.get(path)
        return getattr(self.client, method)(path, data=json.dumps(data or {'emoji': '👍'}),
                                            content_type='application/json')

    def blocked(self, response):
        return response.status_code == 403 and response.json().get('age_verification_required') is True

    def writes(self):
        thread = f'/api/threads/{self.thread.pk}'
        return [
            ('post', '/api/threads/'),
            ('post', f'{thread}/posts/'),
            ('post', f'{thread}/watch/'),
            ('post', f'{thread}/react/'),
            ('post', '/api/communities/'),
            ('patch', '/api/me/'),
            ('post', '/api/me/avatar/'),
        ]

    def conversation_requests(self):
        return [
            ('get', '/api/conversations/'),
            ('get', f'/api/conversations/{self.dm.pk}/'),
            ('post', '/api/conversations/'),
            ('delete', f'/api/conversations/{self.dm.pk}/'),
        ]

    def test_nothing_is_blocked_while_switched_off(self):
        for method, path in self.writes() + self.conversation_requests():
            with self.subTest(path=path, method=method):
                self.assertFalse(self.blocked(self.call(method, path)))
        self.assertContains(self.call('get', f'/api/threads/{self.dm.pk}/posts/'), 'meet-me-at-noon')

    def test_unverified_accounts_cannot_take_part_or_use_messages(self):
        turn_restriction_on()
        for method, path in self.writes() + self.conversation_requests():
            if method == 'delete':
                continue  # deleting stays available
            with self.subTest(path=path, method=method):
                self.assertTrue(self.blocked(self.call(method, path)))

    def test_format_suffix_urls_are_closed_too(self):
        turn_restriction_on()
        self.assertTrue(self.blocked(self.call('get', '/api/conversations.json')))

    def test_private_messages_cannot_be_read_through_the_thread_endpoint(self):
        turn_restriction_on()
        response = self.call('get', f'/api/threads/{self.dm.pk}/posts/')
        self.assertNotIn('meet-me-at-noon', response.content.decode())

    def test_reading_public_content_still_works(self):
        turn_restriction_on()
        for path in ('/api/boards/', '/api/threads/', f'/api/threads/{self.thread.pk}/',
                     f'/api/threads/{self.thread.pk}/posts/', '/api/me/', '/api/site-settings/'):
            with self.subTest(path=path):
                self.assertEqual(self.call('get', path).status_code, 200)

    def test_safety_and_account_actions_still_work(self):
        turn_restriction_on()
        post = Post.objects.create(thread=self.thread, author=self.user, body='mine')
        thread = f'/api/threads/{self.thread.pk}'
        for method, path, data in [
            ('post', '/api/auth/login/', {'username': 'sam', 'password': 'password123'}),
            ('post', '/api/auth/register/', {'username': 'newbie', 'password': 'password123'}),
            ('post', f'{thread}/report/', {'reason': 'spam'}),
            ('post', f'{thread}/posts/{post.pk}/report/', {'reason': 'spam'}),
            ('delete', f'{thread}/posts/{post.pk}/', None),
            ('post', '/api/me/password/', {}),
            ('post', '/api/me/age-confirm/', {}),
            ('post', f'{thread}/mark-seen/', {}),
        ]:
            with self.subTest(path=path):
                self.assertFalse(self.blocked(self.call(method, path, data)))

    def test_approved_users_and_superusers_are_not_restricted(self):
        turn_restriction_on()
        AgeVerification.objects.create(user=self.user, status='approved')
        self.assertFalse(self.blocked(self.call('post', f'/api/threads/{self.thread.pk}/posts/', {'body': 'ok'})))
        self.assertContains(self.call('get', f'/api/threads/{self.dm.pk}/posts/'), 'meet-me-at-noon')
        self.sign_in(User.objects.create_superuser(username='boss', password='password123'))
        self.assertFalse(self.blocked(self.call('post', f'/api/threads/{self.thread.pk}/posts/', {'body': 'ok'})))

    def test_pending_and_declined_users_stay_restricted(self):
        turn_restriction_on()
        record = AgeVerification.objects.create(user=self.user)
        for state in ('not_started', 'pending', 'declined'):
            record.status = state
            record.save()
            with self.subTest(state):
                self.assertTrue(self.blocked(self.call('post', '/api/threads/')))
