"""
Custom DRF authentication wrapping TokenAuthentication.

DRF's TokenAuthentication has no concept of token expiry or revocation
beyond deleting the row — a token issued before a ban/suspension stays
valid afterwards unless something checks. This makes a ban/suspension
take effect immediately on the next authenticated request, not just at
the next login.

The optional age restriction is enforced here too, so that every token-
authenticated endpoint is covered, including ones added later: a new write
endpoint is blocked for unverified accounts unless it is listed below.
"""
import re

from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import APIException, AuthenticationFailed
from rest_framework.permissions import SAFE_METHODS

from .age_verification import is_restricted

# Private messages are closed to unverified accounts, reading included.
_CLOSED_PREFIX = '/api/conversations/'

# Walking away is always allowed, including from private conversations.
_LEAVING = re.compile(
    r'^/api/(conversations/[^/]+/leave|communities/[^/]+/(leave|leave-and-delete))/$'
)

# Writes that stay open: signing in, verifying, safety and account upkeep.
# DELETE is also always allowed.
_OPEN_WRITES = re.compile(
    r'^/api/(auth/(register|login)/'
    r'|age-verification/.*'
    r'|threads/[^/]+/(report|mark-seen)/'
    r'|threads/[^/]+/posts/[^/]+/report/'
    r'|me/(password|age-confirm)/)$'
)


class AgeVerificationRequired(APIException):
    status_code = 403

    def __init__(self):
        # Set directly: DRF would otherwise turn the boolean into a string.
        self.detail = {
            'detail': 'This site requires an age check before you can do that.',
            'age_verification_required': True,
        }


def _needs_verification(request):
    path = request.path_info
    if _LEAVING.match(path):
        return False
    if path.startswith(_CLOSED_PREFIX):
        return True
    if request.method in SAFE_METHODS or request.method == 'DELETE':
        return False
    return not _OPEN_WRITES.match(path)


class SanctionAwareTokenAuthentication(TokenAuthentication):
    def authenticate(self, request):
        result = super().authenticate(request)
        if result and _needs_verification(request) and is_restricted(result[0]):
            raise AgeVerificationRequired()
        return result

    def authenticate_credentials(self, key):
        user, token = super().authenticate_credentials(key)
        if user.is_banned:
            raise AuthenticationFailed('This account has been permanently banned.')
        if user.is_suspended:
            raise AuthenticationFailed(
                f'This account is suspended until {user.suspended_until.isoformat()}.'
            )
        return user, token
