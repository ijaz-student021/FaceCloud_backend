from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from organizations.models import Organization, OrganizationMembership
from organizations.services import create_organization, create_personal_organization

from . import admin_alerts

User = get_user_model()
PASSWORD = "StrongPass!4729"
OWNER = "owner-alerts@example.org"


def run_task_inline(to, subject, text, body):
    admin_alerts.deliver(to, subject, text, body)


@override_settings(ADMIN_ALERT_EMAILS=[OWNER], FRONTEND_URL="https://app.example.org", ADMIN_ALERT_TIME_ZONE="Asia/Karachi")
@mock.patch("accounts.tasks.send_admin_alert.delay", side_effect=run_task_inline)
class AdminAlertTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.admin = self.person("al-admin", role="admin")
        self.user = self.person("al-user")
        create_personal_organization(self.user)

    def person(self, username, **fields):
        return User.objects.create_user(username=username, email=f"{username}@example.com", password=PASSWORD, is_email_verified=True, **fields)

    def login(self, user):
        with self.captureOnCommitCallbacks(execute=True):
            return APIClient(HTTP_USER_AGENT="TestBrowser/1.0").post(reverse("login"), {"email": user.email, "password": PASSWORD}, format="json")

    def as_admin(self):
        client = APIClient(HTTP_USER_AGENT="TestBrowser/1.0")
        client.force_authenticate(self.admin)
        return client

    def only_mail(self):
        self.assertEqual(len(mail.outbox), 1, [m.subject for m in mail.outbox])
        message = mail.outbox[0]
        self.assertEqual(message.to, [OWNER])
        return message, message.alternatives[0][0]

    # ---- sign-in -----------------------------------------------------------------------------------------------------
    def test_an_admin_sign_in_emails_the_owner_with_who_when_where_and_the_two_buttons(self, _delay):
        self.assertEqual(self.login(self.admin).status_code, 200)
        message, html = self.only_mail()
        self.assertIn("admin sign-in (al-admin)", message.subject)
        for expected in ("Someone signed in to your FaceCloud AI admin portal", "al-admin (al-admin@example.com)", "Asia/Karachi", "UTC",
                         "IP address: 127.0.0.1", "TestBrowser/1.0", "If this was not you, change the password",
                         "Change password: https://app.example.org/admin/settings", "Check activity: https://app.example.org/admin/audit-logs"):
            self.assertIn(expected, message.body)
        self.assertIn(">Change password</a>", html)
        self.assertIn(">Check activity</a>", html)
        self.assertNotIn(PASSWORD, message.body + html)

    def test_a_superuser_counts_as_an_admin(self, _delay):
        root = self.person("al-root", is_superuser=True, is_staff=True)
        self.login(root)
        self.assertIn("admin sign-in (al-root)", self.only_mail()[0].subject)

    def test_user_and_moderator_sign_ins_send_nothing(self, _delay):
        moderator = self.person("al-mod")
        organization = Organization.objects.create(name="Acme", slug="acme")
        OrganizationMembership.objects.create(user=moderator, organization=organization, role="moderator", status="active")
        self.login(self.user)
        self.login(moderator)
        self.assertEqual(mail.outbox, [])

    def test_a_failed_admin_sign_in_sends_nothing(self, _delay):
        with self.captureOnCommitCallbacks(execute=True):
            APIClient().post(reverse("login"), {"email": self.admin.email, "password": "wrong-password"}, format="json")
        self.assertEqual(mail.outbox, [])

    @override_settings(ADMIN_ALERT_EMAILS=[])
    def test_without_an_owner_address_nothing_is_sent(self, _delay):
        self.login(self.admin)
        self.assertEqual(mail.outbox, [])

    def test_a_mail_server_failure_never_breaks_the_sign_in(self, _delay):
        with mock.patch("django.core.mail.EmailMultiAlternatives.send", side_effect=OSError("smtp down")), self.assertLogs("accounts.admin_alerts", "ERROR"):
            self.assertEqual(self.login(self.admin).status_code, 200)

    def test_with_no_queue_the_alert_is_sent_directly(self, delay):
        delay.side_effect = ConnectionError("broker down")
        self.login(self.admin)
        self.assertIn("admin sign-in", self.only_mail()[0].subject)

    # ---- important changes ---------------------------------------------------------------------------------------------
    def test_suspending_and_reactivating_a_user_emails_the_owner(self, _delay):
        url = reverse("admin-user-update", args=[self.user.pk])
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.as_admin().patch(url, {"is_suspended": True}, format="json").status_code, 200)
        message, _html = self.only_mail()
        self.assertIn("Suspended the account al-user (al-user@example.com)", message.subject)
        self.assertIn("Done by: al-admin (al-admin@example.com)", message.body)
        self.assertIn("If you do not recognise this change", message.body)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.as_admin().patch(url, {"is_suspended": False}, format="json")
        self.assertIn("Reactivated the account al-user", self.only_mail()[0].subject)

    def test_making_someone_an_admin_emails_the_owner(self, _delay):
        root = self.person("al-root2", is_superuser=True, is_staff=True)
        client = APIClient()
        client.force_authenticate(root)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(client.patch(reverse("admin-user-update", args=[self.user.pk]), {"role": "admin"}, format="json").status_code, 200)
        self.assertTrue(any("Changed the role of al-user (al-user@example.com) to admin" in m.subject for m in mail.outbox))

    def test_a_moderator_invitation_alerts_but_a_user_invitation_does_not(self, _delay):
        organization = create_organization(name="Beta", owner=self.user, actor=self.admin)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.as_admin().post(reverse("admin-invitations"), {"email": "plain@example.org", "role": "user"}, format="json")
        self.assertFalse(any(OWNER in m.to for m in mail.outbox))
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.as_admin().post(reverse("admin-invitations"), {"email": "mod@example.org", "role": "moderator", "organization_id": organization.pk,
                                                                          "reason": "The owner is travelling this week."}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        alerts = [m for m in mail.outbox if OWNER in m.to]
        self.assertEqual(len(alerts), 1)
        self.assertIn("Invited mod@example.org to create an account with the moderator role", alerts[0].subject)
        self.assertIn("Reason given: The owner is travelling this week.", alerts[0].body)

    def test_an_admin_password_change_emails_the_owner_and_never_contains_the_password(self, _delay):
        client = APIClient()
        client.force_authenticate(self.admin)
        new = "An0ther-Strong-Pass!93"
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(client.post(reverse("change-password"), {"current_password": PASSWORD, "new_password": new}, format="json").status_code, 200)
        message, html = self.only_mail()
        self.assertIn("admin password changed (al-admin)", message.subject)
        self.assertNotIn(new, message.body + html)

    def test_a_user_changing_their_own_password_sends_nothing(self, _delay):
        client = APIClient()
        client.force_authenticate(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            client.post(reverse("change-password"), {"current_password": PASSWORD, "new_password": "An0ther-Strong-Pass!93"}, format="json")
        self.assertEqual(mail.outbox, [])

    def test_suspending_an_organization_emails_the_owner(self, _delay):
        organization = create_organization(name="Gamma", owner=self.user, actor=self.admin)
        mail.outbox.clear()
        url = reverse("organizations:organization-admin-detail", args=[organization.pk])
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.as_admin().patch(url, {"status": "suspended"}, format="json").status_code, 200)
        self.assertTrue(any("Suspended the organization Gamma" in m.subject for m in mail.outbox if OWNER in m.to), [m.subject for m in mail.outbox])

    def test_a_broken_alert_never_breaks_the_admin_action(self, _delay):
        with mock.patch("accounts.admin_alerts._compose", side_effect=RuntimeError("boom")), self.assertLogs("accounts.admin_alerts", "ERROR"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.as_admin().patch(reverse("admin-user-update", args=[self.user.pk]), {"is_suspended": True}, format="json")
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_suspended)
