from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from identities.models import IdentityGroup
from uploads.models import ImagePreprocessingResult, ImageUpload, UploadBatch
from validation.models import FaceValidationResult

User = get_user_model()

FIELDS = {"images_processed", "faces_detected", "face_detection_rate", "avg_processing_seconds", "average_window_days", "person_folders", "generated_at"}


class PublicStatsTests(TestCase):
    url = reverse("public-stats")

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.owner = User.objects.create_user(username="stats-owner", email="stats-owner@example.com", password="x")
        self.other = User.objects.create_user(username="stats-other", email="stats-other@example.com", password="x")

    def tearDown(self):
        cache.clear()

    def _image(self, owner, status="completed", faces=None, duration_ms=1500, trashed=False, days_ago=0):
        batch = UploadBatch.objects.create(owner=owner, upload_type="single", total_files=1)
        image = ImageUpload.objects.create(owner=owner, batch=batch, original_name="a.jpg", status="uploaded", trashed_at=timezone.now() if trashed else None)
        pre = ImagePreprocessingResult.objects.create(owner=owner, image=image, status=status, processing_duration_ms=duration_ms)
        if days_ago:
            ImagePreprocessingResult.objects.filter(pk=pre.pk).update(updated_at=timezone.now() - timedelta(days=days_ago))
        if faces is not None:
            FaceValidationResult.objects.create(
                owner=owner, image=image, preprocessing_result=pre, decision="accepted" if faces else "rejected", face_count=faces,
            )
        return image

    def _group(self, owner, name, state=IdentityGroup.State.ACTIVE):
        return IdentityGroup.objects.create(owner=owner, display_name=name, state=state, embedding_dimension=128, provider="test", policy_version="t")

    def test_anonymous_visitor_gets_200_with_only_aggregate_fields(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.json()), FIELDS)
        self.assertIn("public", response["Cache-Control"])
        self.assertIn("max-age=600", response["Cache-Control"])

    def test_an_empty_database_gives_zero_counts_and_null_rates(self):
        body = self.client.get(self.url).json()
        self.assertEqual(body["images_processed"], 0)
        self.assertEqual(body["faces_detected"], 0)
        self.assertEqual(body["person_folders"], 0)
        self.assertIsNone(body["face_detection_rate"])
        self.assertIsNone(body["avg_processing_seconds"])
        self.assertEqual(body["average_window_days"], 30)

    def test_figures_cover_every_account_and_leave_out_trash_unfinished_and_old_timings(self):
        self._image(self.owner, faces=1, duration_ms=1000)
        self._image(self.owner, faces=3, duration_ms=3000)
        self._image(self.other, faces=0, duration_ms=2000)
        self._image(self.other, faces=2, duration_ms=9000, days_ago=45)       # counted, but its timing is outside the 30-day window
        self._image(self.owner, faces=5, duration_ms=8000, trashed=True)      # in the trash: left out everywhere
        self._image(self.owner, status="failed", faces=None, duration_ms=500)  # never finished preprocessing
        self._group(self.owner, "Person 001")
        self._group(self.other, "Person 001")
        self._group(self.other, "Person 002", state=IdentityGroup.State.MERGED)

        body = self.client.get(self.url).json()
        self.assertEqual(body["images_processed"], 4)
        self.assertEqual(body["faces_detected"], 6)
        self.assertEqual(body["face_detection_rate"], 0.75)
        self.assertEqual(body["avg_processing_seconds"], 2.0)
        self.assertEqual(body["person_folders"], 2)

    def test_a_stale_or_bad_token_is_ignored_not_a_401(self):
        self.client.credentials(HTTP_AUTHORIZATION="Bearer not-a-real-token")
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_the_figures_are_cached_between_requests(self):
        first = self.client.get(self.url).json()
        self._image(self.owner, faces=1)
        self.assertEqual(self.client.get(self.url).json(), first)
        cache.clear()
        self.assertEqual(self.client.get(self.url).json()["images_processed"], 1)

    def test_only_get_is_allowed(self):
        self.assertEqual(self.client.post(self.url, {}).status_code, 405)

    def test_it_is_throttled_per_client_address(self):
        from unittest import mock

        from rest_framework.throttling import SimpleRateThrottle

        # DRF reads the rates once at import. Patch them where they live (the base class), never assign on a subclass: that would
        # leave a shadowing attribute behind and silently break every later test that patches SimpleRateThrottle.
        rates = {**SimpleRateThrottle.THROTTLE_RATES, "public_stats": "2/hour"}
        with mock.patch.object(SimpleRateThrottle, "THROTTLE_RATES", rates):
            codes = [self.client.get(self.url).status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])

    def test_the_throttle_test_leaves_no_rate_table_on_the_subclass(self):
        from rest_framework.throttling import ScopedRateThrottle

        self.assertNotIn("THROTTLE_RATES", vars(ScopedRateThrottle))
