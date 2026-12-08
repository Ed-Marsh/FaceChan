"""
Who may edit or permanently delete threads, posts and communities.
"""
import json

from django.test import TestCase
from rest_framework.authtoken.models import Token

from core.models import Board, Community, Membership, Post, Role, SiteSettings, Thread, User


class OwnershipTestCase(TestCase):
    def setUp(self):
        self.board = Board.objects.create(slug='tech', name='Tech')
        self.owner = self.user('owner')
        self.stranger = self.user('stranger')

    def user(self, name, **role):
        user = User.objects.create_user(username=name, password='password123')
        if role:
            user.role = Role.objects.create(name=f'{name}-role', **role)
            user.save()
        return user

    def site_admin(self):
        return self.user('siteadmin', is_admin_tier=True, can_purge=True)

    def board_mod(self):
        mod = self.user('boardmod', can_hide=True, can_resolve_reports=True, can_quarantine=True)
        mod.board_assignments.add(self.board)
        return mod

    def as_user(self, user):
        token, _ = Token.objects.get_or_create(user=user)
        self.client.defaults['HTTP_AUTHORIZATION'] = f'Token {token.key}'

    def send(self, method, path, data):
        return getattr(self.client, method)(path, data=json.dumps(data), content_type='application/json')


class ContentTests(OwnershipTestCase):
    def setUp(self):
        super().setUp()
        self.thread = Thread.objects.create(board=self.board, author=self.owner, title='Hello', body='Hi')
        self.post = Post.objects.create(thread=self.thread, author=self.owner, body='mine')
        self.thread_url = f'/api/threads/{self.thread.pk}/'
        self.post_url = f'{self.thread_url}posts/{self.post.pk}/'

    def test_others_cannot_delete(self):
        for user in (self.stranger, self.board_mod()):
            self.as_user(user)
            for url in (self.post_url, self.thread_url):
                with self.subTest(user=user.username, url=url):
                    self.assertEqual(self.client.delete(url).status_code, 403)
        self.assertTrue(Post.objects.filter(pk=self.post.pk).exists())

    def test_authors_can_delete_their_own(self):
        self.as_user(self.owner)
        self.assertEqual(self.client.delete(self.post_url).status_code, 204)
        self.assertEqual(self.client.delete(self.thread_url).status_code, 204)

    def test_admins_who_can_purge_can_delete(self):
        self.as_user(self.site_admin())
        self.assertEqual(self.client.delete(self.post_url).status_code, 204)
        self.assertEqual(self.client.delete(self.thread_url).status_code, 204)

    def test_a_thread_cannot_be_changed_except_through_edit(self):
        for user in (self.stranger, self.owner):
            self.as_user(user)
            for method in ('patch', 'put'):
                with self.subTest(user=user.username, method=method):
                    response = self.send(method, self.thread_url, {'title': 'changed', 'body': 'x'})
                    self.assertEqual(response.status_code, 405)
        self.thread.refresh_from_db()
        self.assertEqual(self.thread.title, 'Hello')

    def test_authors_can_still_edit(self):
        site = SiteSettings.get()
        site.allow_post_editing = True
        site.save()
        self.as_user(self.owner)
        self.assertEqual(self.send('patch', f'{self.thread_url}edit/', {'body': 'new'}).status_code, 200)

    def test_deleting_cannot_take_quarantined_replies_with_it(self):
        reply = Post.objects.create(thread=self.thread, author=self.stranger, body='r', parent=self.post)
        Post.objects.create(thread=self.thread, author=self.stranger, body='evidence',
                            parent=reply, is_quarantined=True)
        self.as_user(self.owner)
        for url in (self.post_url, self.thread_url):
            with self.subTest(url=url):
                self.assertEqual(self.client.delete(url).status_code, 403)
        self.assertEqual(Post.objects.count(), 3)


class CommunityTests(OwnershipTestCase):
    URL = '/api/communities/club/'

    def setUp(self):
        super().setUp()
        self.community = Community.objects.create(slug='club', name='Club', created_by=self.owner)
        self.join(self.owner, 'admin')

    def join(self, user, role):
        Membership.objects.create(user=user, community=self.community, role=role)
        return user

    def outsiders(self):
        return [self.stranger, self.join(self.user('member'), 'member'),
                self.join(self.user('cmod'), 'mod'), self.board_mod()]

    def test_only_admins_can_change_or_delete(self):
        for user in self.outsiders():
            self.as_user(user)
            with self.subTest(user=user.username):
                self.assertEqual(self.send('patch', self.URL, {'name': 'changed'}).status_code, 403)
                self.assertEqual(self.client.delete(self.URL).status_code, 403)
        self.assertEqual(Community.objects.get().name, 'Club')

    def test_community_admin_can_change_and_delete(self):
        self.as_user(self.owner)
        self.assertEqual(self.send('patch', self.URL, {'name': 'Renamed'}).status_code, 200)
        self.assertEqual(self.client.delete(self.URL).status_code, 204)

    def test_one_of_several_admins_cannot_delete(self):
        self.join(self.stranger, 'admin')
        self.as_user(self.owner)
        self.assertEqual(self.client.delete(self.URL).status_code, 403)

    def test_site_admin_can_change_and_delete(self):
        self.join(self.stranger, 'admin')
        self.as_user(self.site_admin())
        self.assertEqual(self.send('patch', self.URL, {'name': 'Renamed'}).status_code, 200)
        self.assertEqual(self.client.delete(self.URL).status_code, 204)
