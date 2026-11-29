"""Product rule of 2026-11-29: the owner has every moderator power (download and leave decisions included, never on their own request), an organization has ONE
moderator on every plan, and a plan sets only the total number of users (no separate member cap). Nobody is removed automatically."""
from django.conf import settings
from django.test import TestCase
from django.urls import reverse

from downloads.models import DownloadRequest
from downloads.test_download_approval import ApprovalFixture
from notifications.models import UserNotification
from organizations.models import Organization, OrganizationLeaveRequest, OrganizationMembership
from organizations.services import create_organization, update_organization

Role, State = OrganizationMembership.Role, OrganizationMembership.Status


class PlanShapeTests(TestCase):
    def test_every_plan_has_one_moderator_no_member_cap_and_its_total(self):
        self.assertEqual(
            {plan: (limits["users"], limits["moderators"], limits["members"]) for plan, limits in settings.ORGANIZATION_PLAN_LIMITS.items()},
            {"free": (5, 1, None), "team": (25, 1, None), "enterprise": (100, 1, None)},
        )


class OneModeratorTests(ApprovalFixture, TestCase):
    """The fixture organization already has its moderator (``ap-moderator``)."""

    sent = 0

    def invite(self, role, client=None):
        self.sent += 1
        return (client or self.owner_client).post(
            reverse("organizations:organization-invitation-list-create", args=[self.organization.pk]),
            {"email": f"new-{role}-{self.sent}@example.com", "role": role}, format="json")

    def test_the_owner_cannot_invite_a_second_moderator(self):
        response = self.invite(Role.MODERATOR)
        self.assertEqual((response.status_code, response.data["code"], response.data["kind"], response.data["limit"]), (403, "plan_limit_reached", "moderators", 1))
        self.assertEqual(response.data["detail"], "Your plan allows 1 moderator.")

    def test_a_waiting_moderator_invitation_holds_the_one_seat(self):
        OrganizationMembership.objects.filter(user=self.moderator).update(role=Role.MEMBER)            # no moderator any more
        self.assertEqual(self.invite(Role.MODERATOR).status_code, 201)
        self.assertEqual(self.invite(Role.MODERATOR).status_code, 403)                                   # the invitation holds the seat

    def test_a_member_cannot_be_promoted_while_the_moderator_exists_and_demoting_stays_allowed(self):
        membership = OrganizationMembership.objects.get(organization=self.organization, user=self.member)
        url = reverse("organizations:organization-member-detail", args=[self.organization.pk, membership.pk])
        self.assertEqual(self.owner_client.patch(url, {"role": Role.MODERATOR}, format="json").status_code, 403)
        moderator = OrganizationMembership.objects.get(organization=self.organization, user=self.moderator)
        demote = self.owner_client.patch(reverse("organizations:organization-member-detail", args=[self.organization.pk, moderator.pk]), {"role": Role.MEMBER}, format="json")
        self.assertEqual(demote.status_code, 200, demote.content)
        self.assertEqual(self.owner_client.patch(url, {"role": Role.MODERATOR}, format="json").status_code, 200)   # the seat is free again

    def test_an_older_team_with_two_moderators_keeps_both_and_can_still_change_plan(self):
        self.add_member("ap-second-moderator", Role.MODERATOR)                                        # created before the rule
        admin = self.make_user("ap-admin")
        admin.role = "admin"
        admin.save(update_fields=["role"])
        update_organization(organization=self.organization, actor=admin, plan=Organization.Plan.TEAM, reason="QA plan change")
        self.organization.refresh_from_db()
        self.assertEqual(self.organization.plan, Organization.Plan.TEAM)
        self.assertEqual(OrganizationMembership.objects.filter(organization=self.organization, role=Role.MODERATOR, status=State.ACTIVE).count(), 2)


class OwnerDecidesDownloadsTests(ApprovalFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.require_approval()

    def test_the_owner_decides_a_members_download_request(self):
        download_request, _ = self.make_request()
        response = self.decide(download_request, "approve_all", client=self.owner_client)
        self.assertEqual(response.status_code, 200, response.content)
        download_request.refresh_from_db()
        self.assertEqual((download_request.status, download_request.decided_by_id), ("approved", self.owner.pk))

    def test_the_owner_is_notified_of_a_new_request(self):
        self.make_request()
        recipients = set(UserNotification.objects.filter(event_type="download_request_received").values_list("recipient_id", flat=True))
        self.assertEqual(recipients, {self.owner.pk, self.moderator.pk})

    def test_nobody_decides_their_own_request_the_owner_included(self):
        images = self.photos(1, owner=self.owner)
        with self.captureOnCommitCallbacks(execute=True):
            submitted = self.submit(images, client=self.owner_client)
        self.assertEqual(submitted.status_code, 201, submitted.content)
        own = DownloadRequest.objects.get(pk=submitted.data["request"]["id"])
        refused = self.decide(own, "approve_all", client=self.owner_client)
        self.assertEqual((refused.status_code, refused.data["code"]), (403, "cannot_decide_own_request"))
        self.assertEqual(self.decide(own, "approve_all").status_code, 200)                            # the moderator may

    def test_a_member_still_cannot_decide(self):
        download_request, _ = self.make_request()
        self.assertIn(self.decide(download_request, "approve_all", client=self.authenticated_client(self.other_member)).status_code, (403, 404))
        download_request.refresh_from_db()
        self.assertEqual(download_request.status, DownloadRequest.Status.PENDING)

    def test_approval_can_be_turned_on_with_only_an_owner(self):
        owner = self.make_user("solo-owner")
        solo = create_organization(name="Solo Studio", owner=owner)
        update_organization(organization=solo, actor=owner, download_approval_required=True)
        solo.refresh_from_db()
        self.assertTrue(solo.download_approval_required)


class OwnerDecidesLeaveTests(ApprovalFixture, TestCase):
    def ask(self):
        url = reverse("organizations:organization-leave-request", kwargs={"organization_id": self.organization.pk})
        with self.captureOnCommitCallbacks(execute=True):
            response = self.member_client.post(url, {"reason": "Moving on"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return OrganizationLeaveRequest.objects.get(pk=response.data["id"])

    def test_the_owner_is_notified_and_approves_a_leave_request(self):
        leave_request = self.ask()
        recipients = set(UserNotification.objects.filter(event_type="leave_request_submitted").values_list("recipient_id", flat=True))
        self.assertEqual(recipients, {self.owner.pk, self.moderator.pk})
        url = reverse("organizations:organization-leave-request-decision", kwargs={"organization_id": self.organization.pk, "leave_id": leave_request.pk})
        with self.captureOnCommitCallbacks(execute=True):
            response = self.owner_client.post(url, {"action": "approve"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(OrganizationMembership.objects.get(organization=self.organization, user=self.member).status, State.SUSPENDED)

    def test_the_owner_sees_the_leave_requests(self):
        self.ask()
        response = self.owner_client.get(reverse("organizations:organization-leave-requests", kwargs={"organization_id": self.organization.pk}))
        self.assertEqual(response.status_code, 200)
