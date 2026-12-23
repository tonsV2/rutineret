import importlib
from datetime import UTC, datetime
from unittest import mock

from django.apps import apps
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from users.models import Role, UserProfile

User = get_user_model()


class AuthenticationTestCase(APITestCase):
    def setUp(self):
        self.user_data = {
            "username": "testuser",
            "email": "test@example.com",
            "first_name": "Test",
            "last_name": "User",
            "password": "testpass123",
            "password_confirm": "testpass123",
        }

    def test_user_registration(self):
        """Test user registration endpoint"""
        url = reverse("users:register")
        response = self.client.post(url, self.user_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("access", response.data)
        self.assertIn("refresh", response.data)
        self.assertEqual(User.objects.count(), 1)

    def test_user_login(self):
        """Test user login endpoint"""
        # Create user first
        User.objects.create_user(
            username="testuser", email="test@example.com", password="testpass123"
        )

        url = reverse("users:login")
        response = self.client.post(
            url, {"email": "test@example.com", "password": "testpass123"}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("access", response.data)
        self.assertIn("refresh", response.data)

    def test_current_user_endpoint(self):
        """Test getting current user info"""
        user = User.objects.create_user(
            username="testuser", email="test@example.com", password="testpass123"
        )

        self.client.force_authenticate(user=user)
        url = reverse("users:current_user")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["email"], "test@example.com")


class UserProfileTestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="testuser", email="test@example.com", password="testpass123"
        )
        # Profile is created automatically via signals
        self.profile = self.user.profile

    def test_get_profile(self):
        """Test getting user profile"""
        self.client.force_authenticate(user=self.user)
        url = reverse("users:profile")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], self.profile.id)

    def test_update_profile(self):
        """Test updating user profile"""
        self.client.force_authenticate(user=self.user)
        url = reverse("users:profile")
        data = {
            "bio": "This is my bio",
            "location": "New York",
            "website": "https://example.com",
        }
        response = self.client.put(url, data)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.bio, "This is my bio")
        self.assertEqual(self.profile.location, "New York")


class TimezoneTestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="testuser", email="test@example.com", password="testpass123"
        )
        self.profile = self.user.profile
        self.client.force_authenticate(user=self.user)

    def register_device(self, **extra):
        url = reverse("users:register_device")
        return self.client.post(
            url, {"token": "fcm-token", "platform": "android", **extra}
        )

    def test_device_registration_sets_timezone_automatically(self):
        response = self.register_device(timezone="Europe/Copenhagen")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, "Europe/Copenhagen")
        self.assertFalse(self.profile.timezone_override)

    def test_device_registration_respects_manual_override(self):
        self.profile.timezone = "America/New_York"
        self.profile.timezone_override = True
        self.profile.save()

        response = self.register_device(timezone="Europe/Copenhagen")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, "America/New_York")

    def test_device_registration_without_timezone_leaves_profile_untouched(self):
        response = self.register_device()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, "UTC")

    def test_device_registration_rejects_invalid_timezone(self):
        response = self.register_device(timezone="Not/AZone")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_profile_timezone_update_pins_override(self):
        url = reverse("users:profile")
        response = self.client.patch(url, {"timezone": "Europe/Copenhagen"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, "Europe/Copenhagen")
        self.assertTrue(self.profile.timezone_override)

    def test_profile_can_return_to_automatic_timezone(self):
        self.profile.timezone_override = True
        self.profile.save()

        url = reverse("users:profile")
        response = self.client.patch(url, {"timezone_override": False})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.timezone_override)

        self.register_device(timezone="Europe/Copenhagen")
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, "Europe/Copenhagen")

    def test_profile_rejects_invalid_timezone(self):
        url = reverse("users:profile")
        response = self.client.patch(url, {"timezone": "Not/AZone"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_profile_timezone_is_stored_canonically(self):
        url = reverse("users:profile")
        response = self.client.patch(url, {"timezone": "europe/copenhagen"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, "Europe/Copenhagen")

        # 2026-06-15 22:30 UTC is 2026-06-16 00:30 in Copenhagen (CEST).
        now = datetime(2026, 6, 15, 22, 30, tzinfo=UTC)
        with mock.patch("django.utils.timezone.now", return_value=now):
            today = self.client.get("/api/routines/today/")
        self.assertEqual(today.data["date"], "2026-06-16")

    def test_device_timezone_is_stored_canonically(self):
        response = self.register_device(timezone="EUROPE/COPENHAGEN")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.timezone, "Europe/Copenhagen")

    def test_migration_canonicalizes_case_only_differences(self):
        migration = importlib.import_module(
            "users.migrations.0005_canonicalize_profile_timezones"
        )
        values = {
            "lower": ("europe/copenhagen", "Europe/Copenhagen"),
            "upper": ("AMERICA/NEW_YORK", "America/New_York"),
            "valid": ("Asia/Tokyo", "Asia/Tokyo"),
            "unknown": ("Not/AZone", "Not/AZone"),
            "empty": ("", ""),
        }
        users = {}
        for key, (stored, _) in values.items():
            user = User.objects.create_user(
                username=f"tz-{key}", email=f"tz-{key}@example.com", password="pw"
            )
            UserProfile.objects.filter(user=user).update(timezone=stored)
            users[key] = user

        migration.canonicalize(apps, None)

        for key, (_, expected) in values.items():
            profile = UserProfile.objects.get(user=users[key])
            self.assertEqual(profile.timezone, expected, key)


class RoleTestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="testuser", email="test@example.com", password="testpass123"
        )
        self.role = Role.objects.create(
            name="TestRole_" + str(User.objects.count()),
            description="Test role description",
            permissions={"can_test": True},
        )
        self.profile = self.user.profile

    def test_list_roles(self):
        """Test listing roles"""
        self.client.force_authenticate(user=self.user)
        url = reverse("users:role_list")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["results"]), 1)
        self.assertEqual(response.data["results"][0]["name"], self.role.name)

    def test_assign_roles_to_profile(self):
        """Test assigning roles to user profile"""
        self.client.force_authenticate(user=self.user)
        url = reverse("users:profile")
        data = {"bio": "Updated bio", "role_ids": [self.role.id]}
        response = self.client.put(url, data)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.profile.refresh_from_db()
        self.assertIn(self.role, self.profile.roles.all())
