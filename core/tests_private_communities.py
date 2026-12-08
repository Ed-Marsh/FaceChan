"""
A private community's threads are for its members only, on every route.
"""
import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token

from core.models import (
    Board, Community, Membership, Post, Report, SiteSettings, Thread, User, WatchedThread,
)
from core.tasks import prune_inactive_communities

IN_MEMORY = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}


@override_settings(CHANNEL_LAYERS=IN_MEMORY)
class PrivateCommunityTestCase(TestCase):
    def setUp(self):
        site = SiteSettings.get()
        site.federation_enabled = False
        site.allow_post_editing = True
        site.save()
        self.board = Board.objects.create(slug='tech', name='Tech')
        self.member = User.objects.create_user(username='member', password='password123')
        self.outsider = User.objects.create_user(username='outsider', password='password123')
        self.community = Community.objects.create(
            slug='priv', name='Priv', created_by=self.member, is_private=True)
        Membership.objects.create(user=self.member, community=self.community, role='admin')
        self.thread = Thread.objects.create(
            board=self.board, community=self.community, author=self.member,
            title='SECRET-TITLE', body='x')
        self.post = Post.objects.create(thread=self.thread, author=self.member, body='SECRET-REPLY')
        self.url = f'/api/threads/{self.thread.pk}/'

    def as_user(self, user):
        self.client.defaults.pop('HTTP_AUTHORIZATION', None)
        if user:
            token, _ = Token.objects.get_or_create(user=user)
            self.client.defaults['HTTP_AUTHORIZATION'] = f'Token {token.key}'

    def send(self, method, path, data=None):
        return getattr(self.client, method)(path, data=json.dumps(data or {}),
                                            content_type='application/json')

    def get_text(self, path):
        return self.client.get(path).content.decode()


class AccessTests(PrivateCommunityTestCase):
    def test_others_cannot_list_or_read(self):
        for user in (None, self.outsider):
            self.as_user(user)
            for path in ('/api/threads/?community=priv', '/api/threads/', '/api/threads/?board=tech',
                         f'{self.url}posts/', f'{self.url}posts/{self.post.pk}/', self.url):
                with self.subTest(user=user, path=path):
                    self.assertNotIn('SECRET', self.get_text(path))

    def test_others_cannot_take_part(self):
        self.as_user(self.outsider)
        post_url = f'{self.url}posts/{self.post.pk}/'
        for path, data in (
            (f'{self.url}posts/', {'body': 'intruder'}),
            (f'{self.url}react/', {'emoji': '👍'}),
            (f'{post_url}react/', {'emoji': '👍'}),
            (f'{self.url}report/', {'reason': 'spam'}),
            (f'{post_url}report/', {'reason': 'spam'}),
            (f'{self.url}watch/', {}),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.send('post', path, data).status_code, 404)
        self.assertEqual(Post.objects.count(), 1)
        self.assertFalse(Report.objects.exists())
        self.assertFalse(WatchedThread.objects.filter(user=self.outsider).exists())

    def test_members_can_read_and_take_part(self):
        self.as_user(self.member)
        self.assertIn('SECRET-TITLE', self.get_text('/api/threads/?community=priv'))
        self.assertIn('SECRET-REPLY', self.get_text(f'{self.url}posts/'))
        for method, path, data, expected in (
            ('post', f'{self.url}posts/', {'body': 'hello'}, 201),
            ('post', f'{self.url}react/', {'emoji': '👍'}, 200),
            ('patch', f'{self.url}edit/', {'body': 'edited'}, 200),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.send(method, path, data).status_code, expected)

    def test_leaving_removes_it_from_watched_profile_and_notifications(self):
        # The outsider was a member once: they wrote a reply and still watch.
        Post.objects.create(thread=self.thread, author=self.outsider, body='old')
        WatchedThread.objects.create(user=self.outsider, thread=self.thread, last_seen_reply_count=0)
        Thread.objects.filter(pk=self.thread.pk).update(reply_count=3)
        self.as_user(self.outsider)
        self.assertNotIn('SECRET', self.get_text('/api/me/watched/'))
        self.assertNotIn('SECRET', self.get_text('/api/me/'))
        self.assertEqual(self.client.get('/api/me/notifications/unread-count/').json(), {'unread': 0})
        self.as_user(self.member)
        with patch('core.views.async_to_sync') as push:
            self.assertEqual(self.send('post', f'{self.url}posts/', {'body': 'new'}).status_code, 201)
        push.assert_not_called()
        self.as_user(self.outsider)
        self.assertEqual(self.send('post', f'{self.url}watch/').status_code, 200)  # can still unwatch
        self.assertFalse(WatchedThread.objects.filter(user=self.outsider).exists())


class FederationTests(PrivateCommunityTestCase):
    def test_nothing_is_sent_to_other_servers(self):
        from federation.models import Actor
        Actor.objects.get_or_create(board=self.board, defaults={'actor_type': 'Group'})
        site = SiteSettings.get()
        site.federation_enabled = True
        site.save()
        with patch('federation.utils.is_federation_configured', return_value=True), \
                patch('federation.tasks.deliver_create_thread.delay') as send_thread, \
                patch('federation.tasks.deliver_create_reply.delay') as send_reply:
            thread = Thread.objects.create(board=self.board, community=self.community,
                                           author=self.member, title='t', body='b')
            Post.objects.create(thread=thread, author=self.member, body='r')
        send_thread.assert_not_called()
        send_reply.assert_not_called()

    def test_outbox_leaves_them_out(self):
        Thread.objects.create(board=self.board, author=self.member, title='OPEN-TITLE', body='b')
        outbox = self.get_text('/ap/boards/tech/outbox?page=1')
        self.assertIn('OPEN-TITLE', outbox)
        self.assertNotIn('SECRET', outbox)

    def test_remote_replies_cannot_reach_them(self):
        from federation.inbound import _resolve_parent_thread
        url = f'https://remote.example/ap/objects/threads/{self.thread.pk}'
        self.assertIsNone(_resolve_parent_thread(url))


class DeletionTests(PrivateCommunityTestCase):
    def assert_gone(self):
        self.assertFalse(Community.objects.exists())
        self.assertFalse(Thread.objects.exists())

    def test_leave_and_delete_removes_the_threads(self):
        self.as_user(self.member)
        self.assertEqual(self.send('post', '/api/communities/priv/leave-and-delete/').status_code, 200)
        self.assert_gone()

    def test_pruning_removes_the_threads(self):
        site = SiteSettings.get()
        site.community_prune_days = 30
        site.save()
        Post.objects.update(created_at=timezone.now() - timedelta(days=60))
        prune_inactive_communities.apply()
        self.assert_gone()

    def test_public_community_threads_are_kept(self):
        Community.objects.update(is_private=False)
        Community.objects.get().delete()
        self.assertTrue(Thread.objects.filter(community=None).exists())

    def test_quarantined_content_is_kept_and_stays_hidden(self):
        Post.objects.create(thread=self.thread, author=self.member, body='EVIDENCE', is_quarantined=True)
        self.community.delete()
        self.thread.refresh_from_db()
        self.assertTrue(self.thread.is_quarantined)
        self.assertTrue(self.thread.is_hidden)
        self.assertEqual(Post.objects.count(), 2)
        for user in (None, self.outsider, self.member):
            self.as_user(user)
            for path in (self.url, f'{self.url}posts/', '/api/threads/?board=tech', '/api/feed/'):
                with self.subTest(user=user, path=path):
                    text = self.get_text(path)
                    self.assertNotIn('SECRET', text)
                    self.assertNotIn('EVIDENCE', text)
        self.as_user(self.member)
        self.assertNotIn('SECRET', self.get_text('/api/me/'))

    def test_restoring_from_quarantine_does_not_publish_it(self):
        from core.permissions import restore_from_quarantine
        Post.objects.create(thread=self.thread, author=self.member, body='EVIDENCE', is_quarantined=True)
        self.community.delete()
        self.thread.refresh_from_db()
        restore_from_quarantine(self.thread)
        self.as_user(self.outsider)
        self.assertNotIn('SECRET', self.get_text(f'{self.url}posts/'))
        self.assertNotIn('SECRET', self.get_text('/api/threads/?board=tech'))
