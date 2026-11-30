"""Security switches of the public API host: the public health check, API docs that production can switch off, and a movable admin path."""
import importlib

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import clear_url_caches

import config.urls


def _reload_urls():
    clear_url_caches()
    importlib.reload(config.urls)


class UrlReloadMixin:
    def tearDown(self):
        super().tearDown()
        _reload_urls()            # back to the settings of the test run (docs on, /admin/)


class LiveHealthTests(TestCase):
    def test_answers_ok_without_signing_in_and_says_nothing_else(self):
        response = self.client.get("/api/health/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_a_bad_token_does_not_matter(self):
        response = self.client.get("/api/health/", HTTP_AUTHORIZATION="Bearer not-a-token")
        self.assertEqual(response.status_code, 200)


class ApiDocsSwitchTests(UrlReloadMixin, TestCase):
    def test_docs_are_served_by_default(self):
        for path in ("/api/schema/", "/api/docs/", "/api/redoc/"):
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_production_can_switch_the_docs_off(self):
        with override_settings(API_DOCS_PUBLIC=False):
            _reload_urls()
            for path in ("/api/schema/", "/api/docs/", "/api/redoc/"):
                self.assertEqual(self.client.get(path).status_code, 404, path)
            self.assertEqual(self.client.get("/api/health/").status_code, 200)


class AdminPathTests(UrlReloadMixin, TestCase):
    def test_admin_lives_at_admin_by_default(self):
        self.assertEqual(self.client.get("/admin/login/").status_code, 200)

    def test_production_can_move_the_admin_off_the_guessable_address(self):
        with override_settings(DJANGO_ADMIN_PATH="ops-k3y9/"):
            _reload_urls()
            self.assertEqual(self.client.get("/admin/login/").status_code, 404)
            self.assertEqual(self.client.get("/ops-k3y9/login/").status_code, 200)
            staff = get_user_model().objects.create_superuser("root-test", "root@example.com", "pw-Long-enough-123")
            self.client.force_login(staff)
            self.assertEqual(self.client.get("/ops-k3y9/").status_code, 200)

    def test_the_setting_is_normalised(self):
        from django.conf import settings

        self.assertTrue(settings.DJANGO_ADMIN_PATH.endswith("/"))
        self.assertFalse(settings.DJANGO_ADMIN_PATH.startswith("/"))
