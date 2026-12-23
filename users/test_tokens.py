"""Refresh token revocation: logout, rotation and refresh for missing users."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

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

    def test_rotated_refresh_token_still_refreshes(self):
        # Tradeoff: rotated tokens are not blacklisted, so parallel refreshes
        # (several requests or tabs with the same token) all succeed.
        first = self.refresh_with(self.refresh)
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertIn("refresh", first.data)

        again = self.refresh_with(self.refresh)
        self.assertEqual(again.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.refresh_with(first.data["refresh"]).status_code, status.HTTP_200_OK
        )
        self.assertFalse(BlacklistedToken.objects.exists())

    def test_lost_rotation_reply_can_be_retried(self):
        # The server rotates R0 to R1 but the reply never reaches the client,
        # which still only has R0 and retries with it.
        lost = self.refresh_with(self.refresh)
        self.assertEqual(lost.status_code, status.HTTP_200_OK)

        retry = self.refresh_with(self.refresh)
        self.assertEqual(retry.status_code, status.HTTP_200_OK)
        self.assertIn("access", retry.data)
        self.assertNotEqual(retry.data["refresh"], str(self.refresh))

    def test_logout_with_expired_access_token_revokes_refresh_token(self):
        expired = AccessToken.for_user(self.user)
        expired.set_exp(lifetime=timedelta(seconds=-1))
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {expired}")

        response = self.logout(self.refresh)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.refresh_with(self.refresh).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_logout_without_access_token_revokes_refresh_token(self):
        self.client.credentials()

        response = self.logout(self.refresh)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.refresh_with(self.refresh).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_logout_after_interceptor_rotation_revokes_the_new_token(self):
        # The access token expired; the client rotated R0 to R1 and logs out
        # with R1. R1 is revoked; R0 is not (only the presented token is).
        rotated = self.refresh_with(self.refresh).data["refresh"]
        self.client.credentials()

        self.assertEqual(self.logout(rotated).status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.refresh_with(rotated).status_code, status.HTTP_401_UNAUTHORIZED
        )

    def test_unauthenticated_logout_without_refresh_token_is_rejected(self):
        self.client.credentials()
        response = self.client.post(reverse("users:logout"), {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_logout_with_non_object_body_is_a_client_error(self):
        self.client.credentials()
        response = self.client.post(reverse("users:logout"), [1], format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_unauthenticated_logout_with_garbage_token_is_rejected(self):
        self.client.credentials()
        response = self.logout("not-a-token")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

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
