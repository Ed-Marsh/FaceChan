"""
federation/signals.py

Signals that trigger federation delivery:
  - RemoteInstance approved → fetch remote board list
  - Thread created (local, non-remote) → deliver Create(Note) to followers
  - Post created (local, non-remote) → deliver Create(Note) reply to followers
    and the thread's origin server
"""

from django.db.models.signals import post_save
from django.dispatch import receiver

from federation.models import RemoteInstance


@receiver(post_save, sender=RemoteInstance)
def on_instance_status_change(sender, instance, created, **kwargs):
    """
    When a RemoteInstance is approved, queue a task to fetch their
    board list from /ap/instance so the operator can set up mappings.
    """
    if instance.status == 'approved':
        from federation.tasks import fetch_instance_boards
        fetch_instance_boards.delay(str(instance.pk))


@receiver(post_save, sender='core.Thread')
def on_thread_created(sender, instance, created, **kwargs):
    """
    When a thread is created, either deliver it (if it originated here) or
    relay it onward (if it arrived from another instance and relay
    federation is enabled).

    Guards (origin delivery, is_remote=False):
    - created=True only (no re-delivery on edits)
    - author is not None (anonymous threads don't federate)
    - Board and site federation flags checked inside deliver_create_thread

    Guards (relay, is_remote=True):
    - created=True only
    - SiteSettings.relay_federation_enabled must be on — see
      relay_create_thread for the rest (hop limit, seen-instances, etc.)
    """
    if not created:
        return

    # Private-message threads never federate, full stop — checked before
    # anything else here, not left to the Actor.DoesNotExist fallthrough
    # on the hidden DM board (belt-and-suspenders: that board should never
    # have an Actor, but this guard doesn't depend on that staying true).
    if instance.is_private_message:
        return
    # Nor do private community threads: they are for members only.
    if instance.community and instance.community.is_private:
        return

    from core.models import SiteSettings
    from federation.models import Actor
    from federation.utils import is_federation_configured

    if not is_federation_configured():
        return

    settings = SiteSettings.get()
    if not settings.federation_enabled:
        return

    if instance.is_remote:
        if not settings.relay_federation_enabled:
            return
        try:
            actor = Actor.objects.get(board=instance.board)
        except Actor.DoesNotExist:
            return
        from federation.tasks import relay_create_thread
        relay_create_thread.delay(str(instance.pk), str(actor.pk))
        return

    if instance.author is None:
        return

    try:
        actor = Actor.objects.get(board=instance.board)
    except Actor.DoesNotExist:
        return

    from federation.tasks import deliver_create_thread
    deliver_create_thread.delay(str(instance.pk), str(actor.pk))


@receiver(post_save, sender='core.Post')
def on_post_created(sender, instance, created, **kwargs):
    """
    When a reply is created, either deliver it (if it originated here) or
    relay it onward (if it arrived from another instance and relay
    federation is enabled). Mirrors on_thread_created above — see that
    docstring for the full guard rationale.
    """
    if not created:
        return

    # Private-message threads never federate — see matching guard in
    # on_thread_created above.
    if instance.thread.is_private_message:
        return
    community = instance.thread.community
    if community and community.is_private:
        return

    from core.models import SiteSettings
    from federation.models import Actor
    from federation.utils import is_federation_configured

    if not is_federation_configured():
        return

    settings = SiteSettings.get()
    if not settings.federation_enabled:
        return

    if instance.is_remote:
        if not settings.relay_federation_enabled:
            return
        try:
            actor = Actor.objects.get(board=instance.thread.board)
        except Actor.DoesNotExist:
            return
        from federation.tasks import relay_create_reply
        relay_create_reply.delay(str(instance.pk), str(actor.pk))
        return

    if instance.author is None:
        return

    try:
        actor = Actor.objects.get(board=instance.thread.board)
    except Actor.DoesNotExist:
        return

    from federation.tasks import deliver_create_reply
    deliver_create_reply.delay(str(instance.pk), str(actor.pk))
