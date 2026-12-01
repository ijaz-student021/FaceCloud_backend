from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from rest_framework.throttling import ScopedRateThrottle, SimpleRateThrottle
from rest_framework.test import APIClient

from notifications.models import UserNotification
from organizations.models import Organization, OrganizationMembership

from .models import ServiceReview

User = get_user_model()


class ServiceReviewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = self.person("rv-user")
        self.admin = self.person("rv-admin", role="admin")
        self.moderator = self.person("rv-mod")
        organization = Organization.objects.create(name="Acme", slug="acme")
        OrganizationMembership.objects.create(user=self.moderator, organization=organization, role="moderator", status="active")
        self.member = self.person("rv-member")
        OrganizationMembership.objects.create(user=self.member, organization=organization, role="member", status="active")

    def person(self, username, **fields):
        return User.objects.create_user(username=username, email=f"{username}@example.com", password="StrongPass!4729", is_email_verified=True, **fields)

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def prompt(self, user):
        return self.client_for(user).get(reverse("reviews:prompt")).json()

    def submit(self, user, body):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client_for(user).post(reverse("reviews:submit"), body, format="json")

    # ---- who is asked ------------------------------------------------------------------------------------------------
    def test_a_user_and_an_organization_member_are_asked(self):
        for person in (self.user, self.member):
            self.assertEqual(self.prompt(person), {"should_ask": True, "eligible": True, "status": "not_asked"})

    def test_moderators_and_administrators_are_never_asked_and_cannot_answer(self):
        root = self.person("rv-root", is_superuser=True, is_staff=True)
        for person in (self.moderator, self.admin, root):
            self.assertEqual(self.prompt(person), {"should_ask": False, "eligible": False, "status": "not_asked"})
            self.assertEqual(self.submit(person, {"rating": 5}).status_code, 403)
            self.assertEqual(self.client_for(person).post(reverse("reviews:dismiss")).status_code, 403)
        self.assertFalse(ServiceReview.objects.exists())

    def test_signed_out_callers_are_refused(self):
        self.assertEqual(APIClient().get(reverse("reviews:prompt")).status_code, 401)
        self.assertEqual(APIClient().post(reverse("reviews:submit"), {"rating": 5}, format="json").status_code, 401)

    # ---- once ever -----------------------------------------------------------------------------------------------------
    def test_a_review_is_stored_and_the_card_is_never_shown_again(self):
        response = self.submit(self.user, {"rating": 4, "comment": "  Great results on my old photos.  "})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["rating"], 4)
        self.assertEqual(response.json()["comment"], "Great results on my old photos.")
        self.assertEqual(response.json()["source"], "download")
        self.assertEqual(self.prompt(self.user), {"should_ask": False, "eligible": True, "status": "submitted"})
        again = self.submit(self.user, {"rating": 1})
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["code"], "review_already_answered")
        self.assertEqual(ServiceReview.objects.get(user=self.user).rating, 4)

    def test_not_now_closes_the_card_for_good_and_is_idempotent(self):
        first = self.client_for(self.user).post(reverse("reviews:dismiss"))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["status"], "dismissed")
        self.assertIsNone(first.json()["rating"])
        self.assertEqual(self.client_for(self.user).post(reverse("reviews:dismiss")).json()["id"], first.json()["id"])
        self.assertEqual(self.prompt(self.user)["should_ask"], False)
        self.assertEqual(self.submit(self.user, {"rating": 5}).status_code, 409)
        self.assertEqual(ServiceReview.objects.count(), 1)

    def test_dismissing_after_reviewing_keeps_the_review(self):
        self.submit(self.user, {"rating": 5})
        response = self.client_for(self.user).post(reverse("reviews:dismiss"))
        self.assertEqual(response.json()["status"], "submitted")
        self.assertEqual(ServiceReview.objects.get(user=self.user).rating, 5)

    # ---- validation ----------------------------------------------------------------------------------------------------
    def test_the_rating_must_be_a_whole_number_from_one_to_five(self):
        for bad in ({}, {"rating": 0}, {"rating": 6}, {"rating": 4.5}, {"rating": "4.5"}, {"rating": True}, {"rating": "five"}, {"rating": None}):
            response = self.submit(self.user, bad)
            self.assertEqual(response.status_code, 400, (bad, response.content))
            self.assertIn("rating", response.json())
        self.assertFalse(ServiceReview.objects.exists())
        self.assertEqual(self.submit(self.user, {"rating": "3"}).status_code, 201)

    def test_the_comment_is_optional_and_limited_to_2000_characters(self):
        self.assertEqual(self.submit(self.user, {"rating": 5, "comment": "x" * 2001}).status_code, 400)
        self.assertEqual(self.submit(self.user, {"rating": 5}).status_code, 201)
        self.assertEqual(ServiceReview.objects.get(user=self.user).comment, "")

    # ---- administrators ------------------------------------------------------------------------------------------------
    def test_every_administrator_gets_an_in_app_notification_and_no_email(self):
        response = self.submit(self.user, {"rating": 2, "comment": "The upload was slow."})
        notification = UserNotification.objects.get(recipient=self.admin, event_type="service_review_submitted")
        self.assertEqual(notification.title, "New review: 2/5 stars")
        self.assertIn('rv-user rated FaceCloud 2/5: "The upload was slow."', notification.message)
        self.assertEqual(notification.action_path, f"/admin/reviews?id={response.json()['id']}")
        self.assertEqual(notification.metadata, {"review_id": response.json()["id"], "rating": 2})
        self.assertFalse(UserNotification.objects.filter(recipient=self.user).exists())
        self.assertEqual(mail.outbox, [])

    def test_a_dismissal_notifies_nobody(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.client_for(self.user).post(reverse("reviews:dismiss"))
        self.assertFalse(UserNotification.objects.filter(event_type="service_review_submitted").exists())

    def test_a_notification_problem_never_loses_the_review(self):
        with mock.patch("notifications.events.notify_admins_service_review", side_effect=RuntimeError("boom")), self.assertLogs("reviews.services", "ERROR"):
            self.assertEqual(self.submit(self.user, {"rating": 5}).status_code, 201)
        self.assertTrue(ServiceReview.objects.filter(user=self.user, rating=5).exists())

    def test_only_administrators_can_list_the_reviews(self):
        url = reverse("reviews:admin-list")
        for person in (self.user, self.member, self.moderator):
            self.assertEqual(self.client_for(person).get(url).status_code, 403)
        self.assertEqual(APIClient().get(url).status_code, 401)
        self.assertEqual(self.client_for(self.admin).get(url).status_code, 200)

    def test_the_admin_list_summary_filter_and_paging(self):
        ratings = [5, 5, 4, 2, 5, 1]
        for index, rating in enumerate(ratings):
            self.submit(self.person(f"rv-{index}"), {"rating": rating, "comment": f"comment {index}"})
        self.client_for(self.member).post(reverse("reviews:dismiss"))
        client = self.client_for(self.admin)
        body = client.get(reverse("reviews:admin-list")).json()
        self.assertEqual(body["count"], 6)
        self.assertEqual(body["summary"], {"count": 6, "average": round(22 / 6, 2), "distribution": {"1": 1, "2": 1, "3": 0, "4": 1, "5": 3}, "dismissed": 1})
        newest = body["results"][0]
        self.assertEqual((newest["rating"], newest["comment"], newest["username"], newest["email"]), (1, "comment 5", "rv-5", "rv-5@example.com"))
        self.assertEqual(newest["full_name"], "rv-5")
        five = client.get(reverse("reviews:admin-list"), {"rating": 5}).json()
        self.assertEqual((five["count"], {row["rating"] for row in five["results"]}), (3, {5}))
        self.assertEqual(five["summary"]["count"], 6)          # the summary is always the whole picture
        page = client.get(reverse("reviews:admin-list"), {"limit": 2, "offset": 2}).json()
        self.assertEqual([row["comment"] for row in page["results"]], ["comment 3", "comment 2"])
        self.assertEqual(client.get(reverse("reviews:admin-list"), {"rating": 9}).status_code, 400)

    def test_an_empty_list_has_no_average(self):
        body = self.client_for(self.admin).get(reverse("reviews:admin-list")).json()
        self.assertEqual(body["summary"], {"count": 0, "average": None, "distribution": {str(n): 0 for n in range(1, 6)}, "dismissed": 0})

    def test_answers_are_throttled(self):
        with mock.patch.object(SimpleRateThrottle, "THROTTLE_RATES", {**SimpleRateThrottle.THROTTLE_RATES, "service_review": "2/hour"}):
            client = self.client_for(self.user)
            codes = [client.post(reverse("reviews:dismiss")).status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])
        self.assertNotIn("THROTTLE_RATES", vars(ScopedRateThrottle))          # the patch left no rate table behind on the subclass
