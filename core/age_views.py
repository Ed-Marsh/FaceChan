"""
API for the optional age restriction: check status, start a Didit session, and
receive Didit's signed webhook. See COMPLIANCE.md.
"""
import json
import logging
from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from . import didit_client
from .age_verification import apply_status, is_restricted
from .models import AgeVerification, SiteSettings

logger = logging.getLogger(__name__)

RECHECK_AFTER = timedelta(minutes=2)
UNAVAILABLE = 'Age verification is not available right now. Please try again later.'


def _recheck_if_stale(record):
    """Ask Didit directly when a webhook is late, at most once per RECHECK_AFTER."""
    if record.status != AgeVerification.Status.PENDING or not record.session_id:
        return
    if timezone.now() - record.updated_at < RECHECK_AFTER:
        return
    record.save(update_fields=['updated_at'])  # throttles the next call
    try:
        decision = didit_client.get_decision(record.session_id)
    except didit_client.DiditError as error:
        logger.warning('Could not re-check Didit session %s: %s', record.session_id, error)
        return
    apply_status(record, decision.get('status', ''))


class AgeVerificationStatusView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        record = AgeVerification.objects.filter(user=request.user).first()
        if record:
            _recheck_if_stale(record)
        return Response({
            'required': is_restricted(request.user),
            'status': record.status if record else AgeVerification.Status.NOT_STARTED,
        })


class StartThrottle(UserRateThrottle):
    # Each start makes calls to Didit that hold a web worker.
    scope = 'age-verification-start'
    rate = '10/hour'


class AgeVerificationStartView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [StartThrottle]

    def post(self, request):
        if not SiteSettings.get().require_age_verification:
            return Response({'error': 'This site does not use age verification.'}, status=404)
        record, _ = AgeVerification.objects.get_or_create(user=request.user)
        try:
            # Didit reuses an unfinished session but replaces one it is reviewing,
            # and a replaced session's result is ignored. So look first.
            if record.status == AgeVerification.Status.PENDING and record.session_id:
                didit_status = didit_client.get_decision(record.session_id).get('status', '')
                if didit_status == 'In Review':
                    return Response({'status': record.status, 'in_review': True})
                apply_status(record, didit_status)
            # A declined user cannot retry (each completed check costs the
            # operator money); staff can reset the record in admin.
            if record.status in (AgeVerification.Status.APPROVED, AgeVerification.Status.DECLINED):
                return Response({'status': record.status})
            session_id, url = didit_client.create_session(
                request.user.pk, f'{settings.SITE_URL}/verify-age')
        except didit_client.DiditError as error:
            logger.warning('Could not start a Didit session for user %s: %s', request.user.pk, error)
            return Response({'error': UNAVAILABLE}, status=503)
        record.status = AgeVerification.Status.PENDING
        record.session_id = session_id
        record.save(update_fields=['status', 'session_id', 'updated_at'])
        return Response({'verification_url': url})


class AgeVerificationWebhookView(APIView):
    """Public: Didit has no account here. The signature is the authentication."""
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []

    def post(self, request):
        try:
            payload = json.loads(request.body)
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            return Response({'error': 'Invalid payload.'}, status=400)
        try:
            didit_client.verify_webhook(payload, request.headers)
        except didit_client.DiditNotConfigured:
            return Response({'error': UNAVAILABLE}, status=503)
        except didit_client.DiditSignatureError as error:
            logger.warning('Rejected a Didit webhook: %s', error)
            return Response({'error': 'Invalid signature.'}, status=400)

        session_id = payload.get('session_id')
        didit_status = payload.get('status')
        # An empty id must not match records that never started a session.
        if isinstance(session_id, str) and session_id and isinstance(didit_status, str):
            record = AgeVerification.objects.filter(session_id=session_id).first()
            if record:
                apply_status(record, didit_status)
        return Response({'received': True})
