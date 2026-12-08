import json

from django.test import TestCase, override_settings
from rest_framework.authtoken.models import Token

from core.models import Board, Community, Post, Reaction, SiteSettings, Thread, User


@override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}})
class ApiTestCase(TestCase):
    def setUp(self):
        site = SiteSettings.get()
        site.federation_enabled = False
        site.enable_private_messages = True
        site.save()
        self.user = User.objects.create_user(username='sam', password='password123')
        self.client.defaults['HTTP_AUTHORIZATION'] = f'Token {Token.objects.create(user=self.user).key}'
        board = Board.objects.create(slug='tech', name='Tech')
        self.thread = Thread.objects.create(board=board, author=self.user, title='Hello', body='Hi')
        self.post = Post.objects.create(thread=self.thread, author=self.user, body='reply')

    def send(self, path, data):
        return self.client.post(path, data=json.dumps(data), content_type='application/json')


class ReactionTests(ApiTestCase):
    def targets(self):
        return [
            (f'/api/threads/{self.thread.pk}/react/', {'thread': self.thread}),
            (f'/api/threads/{self.thread.pk}/posts/{self.post.pk}/react/', {'post': self.post}),
        ]

    def test_every_offered_emoji_can_be_added_and_removed(self):
        for path, target in self.targets():
            for emoji, _ in Reaction.EMOJI_CHOICES:
                with self.subTest(path=path, emoji=emoji):
                    self.assertEqual(self.send(path, {'emoji': emoji}).json(), {'action': 'added'})
                    self.assertEqual(self.send(path, {'emoji': emoji}).json(), {'action': 'removed'})

    def test_a_missing_or_unknown_emoji_is_refused_and_keeps_the_existing_reaction(self):
        for path, target in self.targets():
            Reaction.objects.create(user=self.user, emoji='🔥', **target)
            for data in ({}, {'emoji': ''}, {'emoji': None}, {'emoji': 'lol'},
                         {'emoji': 'far too long to store'}, {'emoji': ['👍']}):
                with self.subTest(path=path, data=data):
                    self.assertEqual(self.send(path, data).status_code, 400)
                    self.assertEqual(Reaction.objects.get(user=self.user, **target).emoji, '🔥')


class FormatSuffixTests(ApiTestCase):
    """The API is JSON only; suffixed URLs are not routes, rather than server errors."""

    def test_suffixed_urls_are_not_found(self):
        community = Community.objects.create(slug='club', name='Club', created_by=self.user)
        for method, path in [
            ('get', '/api/conversations.json'),
            ('post', '/api/conversations.json'),
            ('post', f'/api/communities/{community.slug}/join.json'),
            ('post', f'/api/threads/{self.thread.pk}/react.json'),
        ]:
            with self.subTest(path=path, method=method):
                self.assertEqual(getattr(self.client, method)(path).status_code, 404)
