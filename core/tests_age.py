"""
Tests for the optional Didit age restriction. Didit is never called for real:
the two functions that go over the network are patched where used.
"""
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token

from core import age_verification, didit_client
from core.models import AgeVerification, Board, Community, Membership, Post, SiteSettings, Thread, User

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

    @override_settings(SITE_URL='')
    def test_cannot_be_switched_on_without_an_address_to_return_to(self):
        site = SiteSettings.get()
        site.require_age_verification = True
        with self.assertRaises(ValidationError) as caught:
            site.full_clean()
        self.assertIn('SITE_URL', str(caught.exception))

    def test_the_localhost_default_is_not_a_return_address(self):
        # settings.py is evaluated at import, so it needs a fresh interpreter.
        env = {key: value for key, value in os.environ.items()
               if key not in ('SITE_URL', 'FEDERATION_BASE_URL')}
        result = subprocess.run(
            [sys.executable, '-c', 'from facechan import settings; print(repr(settings.SITE_URL))'],
            cwd=settings.BASE_DIR, env=env, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "''")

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

    def test_rejects_text_that_cannot_be_encoded(self):
        with self.assertRaises(didit_client.DiditSignatureError):
            didit_client.verify_webhook({'a': '\ud800'}, self.headers('0' * 64))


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

    def test_unverified_participants_can_report_a_private_message(self):
        turn_restriction_on()
        message = self.dm.posts.get()
        response = self.call('post', f'/api/threads/{self.dm.pk}/posts/{message.pk}/report/', {'reason': 'spam'})
        self.assertEqual(response.status_code, 201)
        self.assertNotIn('meet-me-at-noon', response.content.decode())

    def test_unverified_participants_can_delete_only_their_own_private_message(self):
        turn_restriction_on()
        theirs = self.dm.posts.get()
        mine = Post.objects.create(thread=self.dm, author=self.user, body='mine')
        base = f'/api/threads/{self.dm.pk}/posts'
        self.assertEqual(self.client.delete(f'{base}/{theirs.pk}/').status_code, 404)
        self.assertEqual(self.client.delete(f'{base}/{mine.pk}/').status_code, 204)
        self.assertEqual(list(self.dm.posts.all()), [theirs])

    def test_unverified_outsiders_cannot_report_a_private_message(self):
        turn_restriction_on()
        message = self.dm.posts.get()
        self.sign_in(User.objects.create_user(username='eve', password='password123'))
        response = self.call('post', f'/api/threads/{self.dm.pk}/posts/{message.pk}/report/', {'reason': 'spam'})
        self.assertEqual(response.status_code, 404)

    def test_unverified_accounts_can_leave_a_conversation(self):
        turn_restriction_on()
        response = self.call('post', f'/api/conversations/{self.dm.pk}/leave/')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.dm.participants.filter(pk=self.user.pk).exists())

    def test_unverified_accounts_can_leave_a_community(self):
        turn_restriction_on()
        community = Community.objects.create(slug='club', name='Club', created_by=self.other)
        Membership.objects.create(user=self.user, community=community, role='member')
        self.assertEqual(self.call('post', '/api/communities/club/leave/').status_code, 200)
        self.assertFalse(Membership.objects.filter(user=self.user).exists())

    def test_an_unverified_last_admin_can_leave_by_deleting_the_community(self):
        turn_restriction_on()
        community = Community.objects.create(slug='club', name='Club', created_by=self.user)
        Membership.objects.create(user=self.user, community=community, role='admin')
        self.assertFalse(self.blocked(self.call('post', '/api/communities/club/leave-and-delete/')))

    def test_a_reaction_body_that_is_not_an_object_is_refused(self):
        response = self.client.post(f'/api/threads/{self.thread.pk}/react/', data='["x"]',
                                    content_type='application/json')
        self.assertEqual(response.status_code, 400)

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


@override_settings(**DIDIT)
class EndpointTests(TestCase):
    START = '/api/age-verification/start/'
    STATUS = '/api/age-verification/status/'
    WEBHOOK = '/api/age-verification/webhook/'

    def setUp(self):
        cache.clear()  # the start throttle counts in the cache
        turn_restriction_on()
        self.user = User.objects.create_user(username='sam', password='password123')
        self.client.defaults['HTTP_AUTHORIZATION'] = f'Token {Token.objects.create(user=self.user).key}'

    def record(self, **fields):
        return AgeVerification.objects.create(user=self.user, **fields)

    def age(self, record, minutes):
        AgeVerification.objects.filter(pk=record.pk).update(
            updated_at=timezone.now() - timedelta(minutes=minutes))

    def webhook(self, payload, signature=None):
        body = json.dumps(payload)
        canonical = json.dumps(payload, sort_keys=True, separators=(',', ':'))
        return self.client.post(self.WEBHOOK, data=body, content_type='application/json',
                                HTTP_X_SIGNATURE_V2=signature or sign(canonical),
                                HTTP_X_TIMESTAMP=str(int(time.time())))

    def test_status_for_a_new_account(self):
        self.assertEqual(self.client.get(self.STATUS).json(), {'required': True, 'status': 'not_started'})

    def test_status_and_start_need_a_signed_in_user(self):
        del self.client.defaults['HTTP_AUTHORIZATION']
        self.assertEqual(self.client.get(self.STATUS).status_code, 401)
        self.assertEqual(self.client.post(self.START).status_code, 401)

    @patch('core.didit_client.create_session', return_value=('s1', 'https://verify.didit.me/s1'))
    def test_start_creates_a_session(self, create_session):
        response = self.client.post(self.START)
        self.assertEqual(response.json(), {'verification_url': 'https://verify.didit.me/s1'})
        create_session.assert_called_once_with(self.user.pk, 'https://chan.example/verify-age')
        record = AgeVerification.objects.get(user=self.user)
        self.assertEqual((record.status, record.session_id), ('pending', 's1'))

    @patch('core.didit_client.create_session')
    def test_start_does_nothing_once_decided(self, create_session):
        record = self.record()
        for state in ('approved', 'declined'):
            record.status = state
            record.save()
            self.assertEqual(self.client.post(self.START).json(), {'status': state})
        create_session.assert_not_called()

    @patch('core.didit_client.create_session')
    def test_start_is_not_offered_while_switched_off(self, create_session):
        site = SiteSettings.get()
        site.require_age_verification = False
        site.save()
        self.assertEqual(self.client.post(self.START).status_code, 404)
        create_session.assert_not_called()

    @patch('core.didit_client.create_session', side_effect=didit_client.DiditError('down'))
    def test_start_reports_when_didit_is_unreachable(self, create_session):
        response = self.client.post(self.START)
        self.assertEqual(response.status_code, 503)
        self.assertIn('error', response.json())
        self.assertFalse(AgeVerification.objects.filter(status='pending').exists())

    @override_settings(DIDIT_API_KEY='')
    def test_start_reports_when_didit_is_not_configured(self):
        self.assertEqual(self.client.post(self.START).status_code, 503)

    @patch('core.didit_client.create_session')
    def test_a_check_in_review_is_not_replaced(self, create_session):
        self.record(status='pending', session_id='s1')
        with patch('core.didit_client.get_decision', return_value={'status': 'In Review'}):
            response = self.client.post(self.START)
        self.assertEqual(response.json(), {'status': 'pending', 'in_review': True})
        create_session.assert_not_called()
        self.assertEqual(AgeVerification.objects.get(user=self.user).session_id, 's1')

    @patch('core.didit_client.create_session')
    def test_a_result_that_never_arrived_is_applied_instead_of_starting_again(self, create_session):
        record = self.record()
        for didit_status, state in (('Approved', 'approved'), ('Declined', 'declined')):
            record.status, record.session_id = 'pending', 's1'
            record.save()
            with patch('core.didit_client.get_decision', return_value={'status': didit_status}):
                self.assertEqual(self.client.post(self.START).json(), {'status': state})
        create_session.assert_not_called()

    @patch('core.didit_client.create_session', return_value=('s2', 'https://verify.didit.me/s2'))
    def test_unfinished_and_given_up_checks_can_be_continued(self, create_session):
        record = self.record()
        for didit_status in ('Not Started', 'In Progress', 'Awaiting User', 'Resubmitted',
                             'Abandoned', 'Expired'):
            record.status, record.session_id = 'pending', 's1'
            record.save()
            with self.subTest(didit_status), \
                    patch('core.didit_client.get_decision', return_value={'status': didit_status}):
                self.assertIn('verification_url', self.client.post(self.START).json())

    @patch('core.didit_client.create_session')
    def test_a_check_that_cannot_be_looked_up_is_not_replaced(self, create_session):
        self.record(status='pending', session_id='s1')
        with patch('core.didit_client.get_decision', side_effect=didit_client.DiditError('down')):
            self.assertEqual(self.client.post(self.START).status_code, 503)
        create_session.assert_not_called()

    @patch('core.didit_client.create_session', side_effect=didit_client.DiditError('down'))
    def test_starting_is_limited_per_user(self, create_session):
        codes = [self.client.post(self.START).status_code for _ in range(11)]
        self.assertEqual(codes, [503] * 10 + [429])

    @patch('core.didit_client.get_decision', return_value={'status': 'Approved'})
    def test_a_stale_pending_record_is_rechecked(self, get_decision):
        record = self.record(status='pending', session_id='s1')
        self.assertEqual(self.client.get(self.STATUS).json()['status'], 'pending')
        get_decision.assert_not_called()
        self.age(record, 3)
        self.assertEqual(self.client.get(self.STATUS).json(), {'required': False, 'status': 'approved'})
        get_decision.assert_called_once_with('s1')

    @patch('core.didit_client.get_decision', return_value={'status': 'In Progress'})
    def test_rechecks_are_at_most_once_every_two_minutes(self, get_decision):
        self.age(self.record(status='pending', session_id='s1'), 3)
        self.client.get(self.STATUS)
        self.client.get(self.STATUS)
        get_decision.assert_called_once()

    @patch('core.didit_client.get_decision', side_effect=didit_client.DiditError('down'))
    def test_a_failed_recheck_leaves_the_record_pending(self, get_decision):
        self.age(self.record(status='pending', session_id='s1'), 3)
        response = self.client.get(self.STATUS)
        self.assertEqual((response.status_code, response.json()['status']), (200, 'pending'))

    def test_signed_webhook_updates_the_record_without_a_login(self):
        self.record(status='pending', session_id='s1')
        del self.client.defaults['HTTP_AUTHORIZATION']
        response = self.webhook({'session_id': 's1', 'status': 'Approved'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AgeVerification.objects.get(user=self.user).status, 'approved')

    def test_badly_signed_webhook_changes_nothing(self):
        self.record(status='pending', session_id='s1')
        response = self.webhook({'session_id': 's1', 'status': 'Approved'}, signature='0' * 64)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(AgeVerification.objects.get(user=self.user).status, 'pending')

    def test_webhook_for_no_known_session_changes_nothing(self):
        self.record()  # blank session_id must never be matched
        for payload in ({'status': 'Approved'}, {'session_id': '', 'status': 'Approved'},
                        {'session_id': 'nope', 'status': 'Approved'}, {'session_id': ['x'], 'status': 'Approved'}):
            with self.subTest(payload=payload):
                self.assertEqual(self.webhook(payload).status_code, 200)
        self.assertEqual(AgeVerification.objects.get(user=self.user).status, 'not_started')

    def test_unreadable_webhook_is_rejected(self):
        for body in ('not json', '[1, 2]', ''):
            with self.subTest(body=body):
                response = self.client.post(self.WEBHOOK, data=body, content_type='application/json')
                self.assertEqual(response.status_code, 400)


@override_settings(**DIDIT)
class AdminTests(TestCase):
    CHANGELIST = '/admin/core/ageverification/'

    def setUp(self):
        self.client.force_login(User.objects.create_superuser(username='boss', password='password123'))
        user = User.objects.create_user(username='sam', password='password123')
        self.record = AgeVerification.objects.create(user=user, status='declined', session_id='s1')

    def run_action(self, action):
        # The manifest static storage needs collectstatic to render admin pages.
        return self.client.post(self.CHANGELIST, {'action': action, '_selected_action': [self.record.pk]})

    def test_approve_action(self):
        self.run_action('approve')
        self.record.refresh_from_db()
        self.assertEqual(self.record.status, 'approved')
        self.assertIsNotNone(self.record.verified_at)

    def test_a_manual_approval_is_not_undone_by_the_old_session(self):
        self.run_action('approve')
        payload = {'session_id': 's1', 'status': 'Declined'}
        response = self.client.post(
            '/api/age-verification/webhook/', data=json.dumps(payload), content_type='application/json',
            HTTP_X_SIGNATURE_V2=sign(json.dumps(payload, sort_keys=True, separators=(',', ':'))),
            HTTP_X_TIMESTAMP=str(int(time.time())))
        self.assertEqual(response.status_code, 200)
        self.record.refresh_from_db()
        self.assertEqual(self.record.status, 'approved')

    def test_reset_action_allows_another_try(self):
        self.run_action('reset')
        self.record.refresh_from_db()
        self.assertEqual((self.record.status, self.record.session_id), ('not_started', ''))

    def test_switch_is_on_the_site_settings_page(self):
        from django.contrib import admin
        fields = [field for _, options in admin.site._registry[SiteSettings].fieldsets
                  for field in options['fields']]
        self.assertIn('require_age_verification', fields)
