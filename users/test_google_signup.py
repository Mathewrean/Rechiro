from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import FishermanProfile, User

try:
    from allauth.socialaccount.models import SocialAccount
    from allauth.socialaccount.providers.google.views import GoogleOAuth2Adapter
except ImportError:
    SocialAccount = GoogleOAuth2Adapter = None


@override_settings(SOCIALACCOUNT_PROVIDERS={
    "google": {"APPS": [{
        "client_id": "fixture-only-client-id",
        "secret": "fixture-only-client-secret",
    }]},
})
class GoogleSignupTests(TestCase):
    profile_id = 'google-fixture-123'
    email = 'google-fisher@example.test'

    def setUp(self):
        if not getattr(settings, 'ALLAUTH_INSTALLED', False) or GoogleOAuth2Adapter is None:
            self.skipTest('allauth not installed in this environment')

    def google_callback(self):
        initiate = self.client.get(reverse('google_login'))
        self.assertEqual(initiate.status_code, 302)
        # Extract the real state without following the redirect off-site.
        state = parse_qs(urlparse(initiate.url).query)['state'][0]
        with (
            patch.object(GoogleOAuth2Adapter, 'get_access_token_data',
                         return_value={'access_token': 'fixture-only-token'}),
            patch.object(GoogleOAuth2Adapter, '_fetch_user_info',
                         return_value={
                             'sub': self.profile_id,
                             'email': self.email,
                             'email_verified': True,
                             'given_name': 'Fixture',
                             'family_name': 'Fisher',
                         }),
        ):
            return self.client.get(reverse('google_callback'), {
                'code': 'fixture-only-code',
                'state': state,
            })

    def test_new_account_requires_role_and_phone_before_creation(self):
        callback = self.google_callback()
        target = reverse('socialaccount_signup')
        self.assertRedirects(callback, target, fetch_redirect_response=False)
        self.assertFalse(User.objects.filter(email=self.email).exists())

        page = self.client.get(target)
        self.assertContains(page, 'Complete Your Account')
        self.assertIn('role', page.context['form'].fields)
        self.assertIn('phone', page.context['form'].fields)
        self.assertTrue(page.context['form'].fields['role'].required)
        self.assertTrue(page.context['form'].fields['phone'].required)

        invalid = self.client.post(target, {'email': self.email, 'username': 'fixturefisher'})
        self.assertEqual(invalid.status_code, 200)
        self.assertIn('role', invalid.context['form'].errors)
        self.assertIn('phone', invalid.context['form'].errors)
        self.assertFalse(User.objects.filter(email=self.email).exists())

        signup = self.client.post(target, {
            'email': self.email,
            'username': 'fixturefisher',
            'role': 'fisherman',
            'phone': '0712345678',
            'location': 'Lake Victoria',
        })
        self.assertRedirects(signup, reverse('users:dashboard'), fetch_redirect_response=False)
        user = User.objects.get(email=self.email)
        self.assertEqual(user.role, 'fisherman')
        self.assertEqual(user.phone, '0712345678')
        self.assertEqual(user.location, 'Lake Victoria')
        self.assertFalse(user.is_staff)
        profile = FishermanProfile.objects.get(user=user)
        self.assertFalse(profile.is_verified)
        self.assertFalse(profile.chairman_approved)
        self.assertEqual(SocialAccount.objects.get(uid=self.profile_id).user, user)

    def test_linked_account_logs_in_without_reselecting_role(self):
        user = User.objects.create_user(
            username='linkedbuyer', email=self.email, role='customer', phone='0701111222'
        )
        SocialAccount.objects.create(user=user, provider='google', uid=self.profile_id)
        result = self.google_callback()
        self.assertRedirects(result, reverse('users:dashboard'), fetch_redirect_response=False)
        user.refresh_from_db()
        self.assertEqual(self.client.session['_auth_user_id'], str(user.pk))
        self.assertEqual(user.role, 'customer')
        self.assertEqual(user.phone, '0701111222')
        self.assertEqual(User.objects.filter(email=self.email).count(), 1)
