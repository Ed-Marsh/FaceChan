"""
Thin wrapper around Didit's REST API (https://docs.didit.me), used only when
the operator switches on SiteSettings.require_age_verification.

The age rule itself lives in the operator's Didit workflow. This module never
asks for, receives into the database, or interprets an age: it starts a session,
reads the pass/fail status, and checks that webhooks really came from Didit.
"""
import hashlib
import hmac
import json
import time

import httpx
from django.conf import settings

BASE_URL = 'https://verification.didit.me'
TIMEOUT_SECONDS = 10
MAX_TIMESTAMP_SKEW_SECONDS = 300


class DiditError(Exception):
    """Didit could not be reached, or answered with something unusable."""


class DiditNotConfigured(DiditError):
    """DIDIT_API_KEY, DIDIT_WORKFLOW_ID or DIDIT_WEBHOOK_SECRET is not set."""


class DiditSignatureError(DiditError):
    """A webhook failed signature or timestamp checks."""


def is_configured():
    return bool(settings.DIDIT_API_KEY and settings.DIDIT_WORKFLOW_ID and settings.DIDIT_WEBHOOK_SECRET)


def _request(method, path, **kwargs):
    if not is_configured():
        raise DiditNotConfigured('Didit is not configured on this instance.')
    try:
        response = httpx.request(
            method, f'{BASE_URL}{path}',
            headers={'x-api-key': settings.DIDIT_API_KEY},
            timeout=TIMEOUT_SECONDS, **kwargs,
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as error:
        raise DiditError(str(error)) from error
    if not isinstance(data, dict):
        raise DiditError('Unexpected response from Didit.')
    return data


def create_session(user_id, callback):
    """Returns (session_id, url) where url is Didit's hosted verification page."""
    data = _request('POST', '/v3/session/', json={
        'workflow_id': settings.DIDIT_WORKFLOW_ID,
        'vendor_data': str(user_id),
        'callback': callback,
    })
    try:
        return data['session_id'], data['url']
    except KeyError as error:
        raise DiditError(f'Didit response is missing {error}') from error


def get_decision(session_id):
    """The session's current decision, used when a webhook is late or lost."""
    return _request('GET', f'/v3/session/{session_id}/decision/')


def _shorten_floats(value):
    """Didit signs whole-valued floats as integers (80.0 as 80)."""
    if isinstance(value, dict):
        return {key: _shorten_floats(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_shorten_floats(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def verify_webhook(payload, headers):
    """
    Check X-Signature-V2: HMAC-SHA256 over the canonical JSON form of the body
    (sorted keys, compact, Unicode kept), not over the raw bytes.
    """
    if not settings.DIDIT_WEBHOOK_SECRET:
        raise DiditNotConfigured('DIDIT_WEBHOOK_SECRET is not set.')
    try:
        sent_at = int(headers.get('X-Timestamp', ''))
    except ValueError:
        raise DiditSignatureError('Missing or invalid timestamp.')
    if abs(time.time() - sent_at) > MAX_TIMESTAMP_SKEW_SECONDS:
        raise DiditSignatureError('Timestamp outside the allowed window.')
    canonical = json.dumps(_shorten_floats(payload), sort_keys=True,
                           separators=(',', ':'), ensure_ascii=False)
    try:
        signed = canonical.encode()
    except UnicodeEncodeError:  # a lone surrogate parses as JSON but is not text
        raise DiditSignatureError('Payload is not valid text.')
    expected = hmac.new(settings.DIDIT_WEBHOOK_SECRET.encode(), signed,
                        hashlib.sha256).hexdigest()
    # Compare as bytes: compare_digest raises on non-ASCII str.
    if not hmac.compare_digest(headers.get('X-Signature-V2', '').encode(), expected.encode()):
        raise DiditSignatureError('Signature does not match.')
