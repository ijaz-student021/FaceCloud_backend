import re
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts import invitations
from accounts.models import AccountInvitation
from notifications.models import UserNotification

from .models import EarlyAccessSignup

User = get_user_model()
URL = "/api/contact/early-access/"


def token_from(message):
    return re.search(r"accept-invitation\?token=([\w-]+)", message.body).group(1)


@override_settings(EARLY_ACCESS_AUTO_INVITE=True, FRONTEND_URL="https://app.example.org")
class EarlyAccessAutoInviteTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.anonymous = APIClient()
        self.admin = User.objects.create_user(username="ea-admin", email="ea-admin@example.com", password="x", role="admin")
        self.client_admin = APIClient()
        self.client_admin.force_authenticate(self.admin)

    def submit(self, email):
        with self.captureOnCommitCallbacks(execute=True):
            return self.anonymous.post(URL, {"email": email}, format="json")

    def listed(self):
        return self.client_admin.get("/api/contact/admin/early-access/").json()["results"][0]

    def test_a_new_address_is_sent_a_user_invitation_at_once(self):
        response = self.submit("Visitor@Example.org")
        self.assertEqual((response.status_code, response.json()["status"]), (201, "registered"))

        invitation = AccountInvitation.objects.get()
        self.assertEqual((invitation.email, invitation.role, invitation.status), ("visitor@example.org", "user", "pending"))
        self.assertIsNone(invitation.organization_id)
        self.assertIsNone(invitation.invited_by_id)                       # no administrator acted
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["visitor@example.org"])
        self.assertIn("https://app.example.org/accept-invitation?token=", mail.outbox[0].body)
        self.assertIn("user role", mail.outbox[0].body)

        signup = EarlyAccessSignup.objects.get()
        self.assertEqual((signup.auto_invite, signup.invitation_id), ("sent", invitation.pk))
        note = UserNotification.objects.get(recipient=self.admin, event_type="early_access_signup")
        self.assertIn("sent automatically", note.message)
        row = self.listed()
        self.assertEqual((row["auto_invite"], row["invitation_status"]), ("sent", "pending"))

    def test_the_link_in_the_email_creates_a_verified_user_account(self):
        self.submit("newcomer@example.org")
        user, _invitation = invitations.accept(token=token_from(mail.outbox[0]), username="newcomer", password="A-long-Pass-4829!")
        self.assertEqual((user.role, user.is_email_verified, user.is_superuser), ("user", True, False))
        self.assertEqual(self.listed()["invitation_status"], "accepted")

    def test_an_address_with_an_account_gets_no_email_and_the_answer_does_not_tell(self):
        User.objects.create_user(username="existing", email="existing@example.org", password="x")
        fresh = self.submit("someone-new@example.org").json()
        mail.outbox.clear()
        known = self.submit("Existing@example.org").json()
        self.assertEqual(known, fresh)                                     # same answer: the form does not reveal who has an account
        self.assertEqual(mail.outbox, [])
        self.assertFalse(AccountInvitation.objects.filter(email="existing@example.org").exists())
        self.assertEqual(EarlyAccessSignup.objects.get(email__iexact="existing@example.org").auto_invite, "account_exists")

    def test_an_address_an_administrator_already_invited_gets_no_second_email(self):
        invitations.invite(actor=self.admin, email="invited@example.org", role="user")
        mail.outbox.clear()
        self.submit("invited@example.org")
        self.assertEqual(mail.outbox, [])
        self.assertEqual(AccountInvitation.objects.filter(email="invited@example.org").count(), 1)
        self.assertEqual(EarlyAccessSignup.objects.get().auto_invite, "already_invited")

    def test_sending_the_same_address_again_does_not_send_again_while_the_link_is_valid(self):
        self.submit("twice@example.org")
        again = self.submit("twice@example.org")
        self.assertEqual(again.json()["status"], "already_registered")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(AccountInvitation.objects.count(), 1)

    def test_sending_it_again_after_the_link_expired_sends_a_new_one(self):
        self.submit("late@example.org")
        AccountInvitation.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self.submit("late@example.org")
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(AccountInvitation.objects.filter(status="pending").count(), 1)
        self.assertEqual(self.listed()["invitation_status"], "pending")

    def test_an_address_left_before_this_feature_is_invited_when_the_person_sends_it_again(self):
        EarlyAccessSignup.objects.create(email="old@example.org")          # auto_invite empty: stored when invitations were manual
        self.assertEqual(mail.outbox, [])
        self.submit("old@example.org")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(EarlyAccessSignup.objects.get().auto_invite, "sent")

    def test_a_mail_failure_still_answers_the_visitor_and_leaves_the_address_free_for_a_manual_invitation(self):
        with mock.patch("accounts.invitations.send_mail", side_effect=OSError("smtp down")), self.assertLogs("contact.services", "ERROR"):
            response = self.submit("unlucky@example.org")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(AccountInvitation.objects.get().status, "cancelled")
        self.assertEqual(EarlyAccessSignup.objects.get().auto_invite, "failed")
        self.assertIn("failed", UserNotification.objects.get(recipient=self.admin).message)
        with self.captureOnCommitCallbacks(execute=True):
            invitations.invite(actor=self.admin, email="unlucky@example.org", role="user")      # no "already pending" conflict
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(EARLY_ACCESS_AUTO_INVITE=False)
    def test_with_the_switch_off_nothing_is_sent_and_the_admin_invites_by_hand(self):
        response = self.submit("manual@example.org")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(AccountInvitation.objects.exists())
        self.assertEqual(EarlyAccessSignup.objects.get().auto_invite, "")
        self.assertEqual(UserNotification.objects.get(recipient=self.admin).message, "manual@example.org asked for early access.")
        self.assertEqual((self.listed()["auto_invite"], self.listed()["invitation_status"]), ("", None))

    def test_the_spam_trap_sends_nothing(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.anonymous.post(URL, {"email": "bot@example.org", "website": "http://spam"}, format="json")
        self.assertEqual(mail.outbox, [])
        self.assertFalse(AccountInvitation.objects.exists())
