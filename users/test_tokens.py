"""Refresh token revocation: logout, rotation and refresh for missing users."""

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import RefreshToken

from users.tasks import flush_expired_tokens

User = get_user_model()


class TokenRevocationTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="tokenuser", email="token@example.com", password="pw-123456"
        )
        self.refresh = RefreshToken.for_user(self.user)
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {self.refresh.access_token}"
        )

    def logout(self, refresh):
        return self.client.post(
            reverse("users:logout"), {"refresh": str(refresh)}, format="json"
        )

    def refresh_with(self, refresh):
        return self.client.post(
            reverse("users:token_refresh"), {"refresh": str(refresh)}, format="json"
        )

    def test_logout_blacklists_refresh_token(self):
        response = self.logout(self.refresh)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(
            BlacklistedToken.objects.filter(token__jti=self.refresh["jti"]).exists()
        )
        response = self.refresh_with(self.refresh)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_double_logout_succeeds(self):
        self.assertEqual(self.logout(self.refresh).status_code, status.HTTP_200_OK)
        self.assertEqual(self.logout(self.refresh).status_code, status.HTTP_200_OK)

    def test_logout_without_refresh_token_still_succeeds(self):
        response = self.client.post(reverse("users:logout"), {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_logout_with_garbage_token_is_rejected(self):
        response = self.logout("not-a-token")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_logout_with_access_token_is_rejected(self):
        response = self.logout(self.refresh.access_token)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_rotated_refresh_token_is_rejected(self):
        first = self.refresh_with(self.refresh)
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertIn("refresh", first.data)

        reused = self.refresh_with(self.refresh)
        self.assertEqual(reused.status_code, status.HTTP_401_UNAUTHORIZED)

        rotated = self.refresh_with(first.data["refresh"])
        self.assertEqual(rotated.status_code, status.HTTP_200_OK)

    def test_refresh_for_deleted_user_is_unauthorized(self):
        self.user.delete()
        response = self.refresh_with(self.refresh)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_refresh_for_inactive_user_is_unauthorized(self):
        self.user.is_active = False
        self.user.save()
        response = self.refresh_with(self.refresh)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_flush_expired_tokens_task_runs(self):
        self.logout(self.refresh)
        flush_expired_tokens()
        # Not expired yet, so the blacklist entry stays.
        self.assertTrue(BlacklistedToken.objects.exists())
