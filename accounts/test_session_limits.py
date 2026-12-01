"""Session limits: the idle window and the absolute limit (accounts/sessions.py), through the real login and refresh endpoints."""
from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken
from rest_framework_simplejwt.utils import datetime_from_epoch, datetime_to_epoch

from .models import User, UserSession
from .sessions import SESSION_STARTED_CLAIM

PASSWORD = "ForestRiver!4821"


@override_settings(LOGIN_LOCK_THRESHOLD=1000, SESSION_IDLE_MINUTES=30, SESSION_IDLE_MINUTES_ADMIN=15, SESSION_MAX_HOURS=24,
                   SESSION_MAX_HOURS_ADMIN=8, REFRESH_ROTATION_GRACE_SECONDS=20)
class SessionLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user(username="limits", email="limits@example.com", password=PASSWORD, is_email_verified=True)
        self.admin = User.objects.create_user(username="limits-admin", email="limits-admin@example.com", password=PASSWORD,
                                              is_email_verified=True, role="admin")

    def login(self, user):
        response = APIClient().post("/api/auth/login/", {"email": user.email, "password": PASSWORD}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def refresh(self, raw):
        return APIClient().post("/api/auth/refresh/", {"refresh": raw}, format="json")

    def assertAbout(self, moment, expected, tolerance=timedelta(seconds=10)):
        self.assertLessEqual(abs(moment - expected), tolerance, f"{moment} is not about {expected}")

    @staticmethod
    def expiry(raw, token_class=RefreshToken):
        return datetime_from_epoch(token_class(raw)["exp"])

    @staticmethod
    def edited(raw, **claims):
        """The same refresh token with some claims changed, signed again (as if time had passed)."""
        token = RefreshToken(raw)
        for claim, value in claims.items():
            token[claim] = value
        return str(token)

    # ---- what a login hands out --------------------------------------------------------------------------------------
    def test_a_user_session_has_a_30_minute_idle_window_and_a_short_access_token(self):
        tokens = self.login(self.user)
        now = timezone.now()
        self.assertEqual(tokens["session"], {"idle_timeout_seconds": 1800, "max_age_seconds": 86400})
        self.assertAbout(self.expiry(tokens["refresh"]), now + timedelta(minutes=30))
        self.assertAbout(self.expiry(tokens["access"], AccessToken), now + timedelta(minutes=5))
        self.assertAbout(datetime_from_epoch(RefreshToken(tokens["refresh"])[SESSION_STARTED_CLAIM]), now)
        session = UserSession.objects.get(user=self.user)
        self.assertAbout(session.expires_at, now + timedelta(minutes=30))

    def test_an_admin_session_has_the_shorter_15_minute_window_and_8_hour_limit(self):
        tokens = self.login(self.admin)
        self.assertEqual(tokens["session"], {"idle_timeout_seconds": 900, "max_age_seconds": 28800})
        self.assertAbout(self.expiry(tokens["refresh"]), timezone.now() + timedelta(minutes=15))

    def test_a_superuser_counts_as_an_admin(self):
        root = User.objects.create_user(username="limits-root", email="limits-root@example.com", password=PASSWORD,
                                        is_email_verified=True, is_superuser=True, is_staff=True)
        self.assertEqual(self.login(root)["session"]["idle_timeout_seconds"], 900)

    @override_settings(SESSION_IDLE_MINUTES=60, SESSION_MAX_HOURS=12)
    def test_the_limits_are_settings(self):
        tokens = self.login(self.user)
        self.assertEqual(tokens["session"], {"idle_timeout_seconds": 3600, "max_age_seconds": 43200})
        self.assertAbout(self.expiry(tokens["refresh"]), timezone.now() + timedelta(minutes=60))

    # ---- refresh -------------------------------------------------------------------------------------------------------
    def test_refresh_starts_the_idle_window_again_and_keeps_the_sign_in_time(self):
        tokens = self.login(self.user)
        started = RefreshToken(tokens["refresh"])[SESSION_STARTED_CLAIM]
        response = self.refresh(tokens["refresh"])
        self.assertEqual(response.status_code, 200, response.content)
        rotated = response.json()
        self.assertNotEqual(rotated["refresh"], tokens["refresh"])
        self.assertEqual(RefreshToken(rotated["refresh"])[SESSION_STARTED_CLAIM], started)
        self.assertAbout(self.expiry(rotated["refresh"]), timezone.now() + timedelta(minutes=30))
        self.assertAbout(UserSession.objects.get(user=self.user).expires_at, self.expiry(rotated["refresh"]), timedelta(seconds=1))
        # The presented token is spent (rotation and the blacklist are unchanged).
        with self.settings(REFRESH_ROTATION_GRACE_SECONDS=0):
            self.assertEqual(self.refresh(tokens["refresh"]).status_code, 401)

    def test_a_session_not_used_within_its_idle_window_ends_with_code_session_idle(self):
        tokens = self.login(self.user)
        stale = self.edited(tokens["refresh"], exp=datetime_to_epoch(timezone.now() - timedelta(minutes=1)))
        response = self.refresh(stale)
        self.assertEqual(response.status_code, 401, response.content)
        self.assertEqual(response.json()["code"], "session_idle")
        self.assertIn("sign in again", response.json()["detail"])

    def test_after_the_absolute_limit_even_an_active_session_ends_with_code_session_expired(self):
        tokens = self.login(self.user)
        old = self.edited(tokens["refresh"], **{SESSION_STARTED_CLAIM: datetime_to_epoch(timezone.now() - timedelta(hours=24, minutes=1))})
        response = self.refresh(old)
        self.assertEqual(response.status_code, 401, response.content)
        self.assertEqual(response.json()["code"], "session_expired")
        session = UserSession.objects.get(user=self.user)
        self.assertEqual(session.revoked_reason, "session_expired")

    def test_nine_hours_ends_an_admin_session_but_not_a_user_session(self):
        nine_hours_ago = datetime_to_epoch(timezone.now() - timedelta(hours=9))
        admin_tokens, user_tokens = self.login(self.admin), self.login(self.user)
        admin = self.refresh(self.edited(admin_tokens["refresh"], **{SESSION_STARTED_CLAIM: nine_hours_ago}))
        self.assertEqual((admin.status_code, admin.json().get("code")), (401, "session_expired"))
        self.assertEqual(self.refresh(self.edited(user_tokens["refresh"], **{SESSION_STARTED_CLAIM: nine_hours_ago})).status_code, 200)

    def test_an_expired_token_past_the_absolute_limit_is_reported_as_session_expired(self):
        tokens = self.login(self.user)
        old = self.edited(tokens["refresh"], exp=datetime_to_epoch(timezone.now() - timedelta(minutes=1)),
                          **{SESSION_STARTED_CLAIM: datetime_to_epoch(timezone.now() - timedelta(hours=30))})
        self.assertEqual(self.refresh(old).json()["code"], "session_expired")

    def test_no_token_outlives_the_absolute_limit(self):
        tokens = self.login(self.user)
        deadline = timezone.now() + timedelta(minutes=2)
        near_end = self.edited(tokens["refresh"], **{SESSION_STARTED_CLAIM: datetime_to_epoch(deadline - timedelta(hours=24))})
        rotated = self.refresh(near_end).json()
        self.assertLessEqual(self.expiry(rotated["refresh"]), deadline + timedelta(seconds=1))
        self.assertLessEqual(self.expiry(rotated["access"], AccessToken), deadline + timedelta(seconds=1))

    def test_a_token_from_before_the_claim_is_limited_by_its_session_start(self):
        tokens = self.login(self.user)
        token = RefreshToken(tokens["refresh"])
        del token.payload[SESSION_STARTED_CLAIM]
        UserSession.objects.filter(user=self.user).update(created_at=timezone.now() - timedelta(hours=25))
        response = self.refresh(str(token))
        self.assertEqual((response.status_code, response.json().get("code")), (401, "session_expired"))

    def test_a_token_that_was_not_signed_here_gets_the_ordinary_refusal(self):
        forged = RefreshToken(self.login(self.user)["refresh"])
        forged.set_exp(from_time=timezone.now() - timedelta(minutes=1), lifetime=timedelta(0))
        raw = str(forged)
        header, payload, signature = raw.split(".")
        response = self.refresh(f"{header}.{payload}.{signature[::-1]}")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "token_not_valid")

    def test_the_reload_grace_keeps_the_sign_in_time_and_the_limits(self):
        tokens = self.login(self.user)
        started = RefreshToken(tokens["refresh"])[SESSION_STARTED_CLAIM]
        self.assertEqual(self.refresh(tokens["refresh"]).status_code, 200)
        again = self.refresh(tokens["refresh"])  # the replaced token, within the grace
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(RefreshToken(again.json()["refresh"])[SESSION_STARTED_CLAIM], started)
        self.assertAbout(self.expiry(again.json()["refresh"]), timezone.now() + timedelta(minutes=30))

    # ---- signing out always ends the session -------------------------------------------------------------------------
    def logout(self, access, refresh):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        return client.post("/api/user/logout/", {"refresh": refresh}, format="json")

    def test_sign_out_with_an_already_rotated_refresh_token_still_ends_the_session(self):
        tokens = self.login(self.user)
        rotated = self.refresh(tokens["refresh"]).json()
        response = self.logout(rotated["access"], tokens["refresh"])  # the client sent the token from before the rotation
        self.assertEqual(response.status_code, 204, response.content)
        self.assertIsNotNone(UserSession.objects.get(user=self.user).revoked_at)
        self.assertEqual(self.refresh(rotated["refresh"]).status_code, 401)  # the newer token died with the session

    def test_sign_out_with_a_refresh_token_past_its_idle_window_still_ends_the_session(self):
        tokens = self.login(self.user)
        stale = self.edited(tokens["refresh"], exp=datetime_to_epoch(timezone.now() - timedelta(minutes=1)))
        response = self.logout(tokens["access"], stale)
        self.assertEqual(response.status_code, 204, response.content)
        self.assertIsNotNone(UserSession.objects.get(user=self.user).revoked_at)

    def test_sign_out_refuses_a_forged_token_or_another_persons_token(self):
        mine, theirs = self.login(self.user), self.login(self.admin)
        header, payload, signature = mine["refresh"].split(".")
        self.assertEqual(self.logout(mine["access"], f"{header}.{payload}.{signature[::-1]}").status_code, 400)
        theirs_rotated = self.refresh(theirs["refresh"])
        self.assertEqual(theirs_rotated.status_code, 200)
        self.assertEqual(self.logout(mine["access"], theirs["refresh"]).status_code, 400)
        self.assertIsNone(UserSession.objects.get(user=self.admin).revoked_at)
        self.assertIsNone(UserSession.objects.get(user=self.user).revoked_at)
