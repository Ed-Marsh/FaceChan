from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from core.models import User


class SeedPasswordTests(TestCase):
    """Sample accounts must not come with a password anyone can read in the code."""

    def seed(self, **options):
        call_command('seed', threads=1, max_replies=1, stdout=StringIO(), **options)

    def test_sample_accounts_have_no_usable_password_by_default(self):
        self.seed()
        self.assertEqual(User.objects.count(), 8)
        for user in User.objects.all():
            self.assertFalse(user.has_usable_password(), user.username)

    def test_sample_password_is_used_only_when_asked_for(self):
        self.seed(sample_password='chosen-for-this-test')
        for user in User.objects.all():
            self.assertTrue(user.check_password('chosen-for-this-test'), user.username)
