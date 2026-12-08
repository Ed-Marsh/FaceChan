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

from core import age_verification, didit_client
from core.models import AgeVerification, SiteSettings, User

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
