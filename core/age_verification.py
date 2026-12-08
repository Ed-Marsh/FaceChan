"""
The rules of the optional age restriction: who is restricted, and how a Didit
status changes a user's record. Off unless the operator switches it on.
"""
from django.utils import timezone

from .models import AgeVerification, SiteSettings

Status = AgeVerification.Status


def is_restricted(user):
    """
    True if this signed-in user must pass the age check before taking part.
    Superusers are exempt so an operator cannot lock themselves out.
    """
    if not user or not user.is_authenticated or user.is_superuser:
        return False
    if not SiteSettings.get().require_age_verification:
        return False
    return not AgeVerification.objects.filter(user=user, status=Status.APPROVED).exists()


def apply_status(record, didit_status):
    """
    Move `record` according to a Didit session status. A decision is never
    undone by a late or out-of-order progress event.
    """
    decided = record.status in (Status.APPROVED, Status.DECLINED)
    if didit_status == 'Approved':
        new_status = Status.APPROVED
    elif didit_status == 'Declined':
        new_status = Status.DECLINED
    elif didit_status == 'Kyc Expired':
        new_status = Status.NOT_STARTED
    elif didit_status in ('Abandoned', 'Expired') and not decided:
        new_status = Status.NOT_STARTED
    else:
        return
    if new_status == record.status:
        return
    record.status = new_status
    record.verified_at = timezone.now() if new_status == Status.APPROVED else None
    record.save(update_fields=['status', 'verified_at', 'updated_at'])
