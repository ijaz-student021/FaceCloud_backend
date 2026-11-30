"""Public, read-only platform figures for the landing page (``GET /api/public/stats/``).

Aggregates only: counts, a rate and a mean. No name, address, id or anything about one person ever leaves here. The figures are computed over
every account (Django's base managers, so the current visitor's organization lock never changes them) and kept in the cache for
PUBLIC_STATS_CACHE_SECONDS, so a busy landing page costs a handful of queries every ten minutes.
"""

from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db.models import Avg, Count, Q, Sum
from django.utils import timezone
from django.utils.cache import patch_cache_control
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import permissions, serializers
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

CACHE_KEY = "public_stats:v1"
AVERAGE_WINDOW_DAYS = 30


def compute_public_stats():
    from identities.models import IdentityGroup
    from uploads.models import ImagePreprocessingResult, ImageUpload
    from validation.models import FaceValidationResult

    processed = ImageUpload._base_manager.filter(trashed_at__isnull=True, preprocessing_result__status="completed")
    images_processed = processed.count()

    # Face validation runs on every processed photograph (no consent needed, unlike person folders), so it is the honest source for faces.
    faces = FaceValidationResult._base_manager.filter(image__in=processed).aggregate(
        total=Sum("face_count"), with_faces=Count("pk", filter=Q(face_count__gte=1)),
    )
    since = timezone.now() - timedelta(days=AVERAGE_WINDOW_DAYS)
    average_ms = ImagePreprocessingResult._base_manager.filter(
        status="completed", processing_duration_ms__gt=0, updated_at__gte=since, image__trashed_at__isnull=True,
    ).aggregate(value=Avg("processing_duration_ms"))["value"]

    return {
        "images_processed": images_processed,
        "faces_detected": faces["total"] or 0,
        "face_detection_rate": round(faces["with_faces"] / images_processed, 4) if images_processed else None,
        "avg_processing_seconds": round(average_ms / 1000, 2) if average_ms is not None else None,
        "average_window_days": AVERAGE_WINDOW_DAYS,
        "person_folders": IdentityGroup._base_manager.filter(state=IdentityGroup.State.ACTIVE).count(),
        "generated_at": timezone.now().isoformat(),
    }


PublicStatsSerializer = inline_serializer(
    name="PublicStats",
    fields={
        "images_processed": serializers.IntegerField(),
        "faces_detected": serializers.IntegerField(),
        "face_detection_rate": serializers.FloatField(allow_null=True),
        "avg_processing_seconds": serializers.FloatField(allow_null=True),
        "average_window_days": serializers.IntegerField(),
        "person_folders": serializers.IntegerField(),
        "generated_at": serializers.DateTimeField(),
    },
)


class PublicStatsView(APIView):
    """Landing-page figures. Public, no token (a stale token in the browser is ignored, never a 401), throttled per client address (scope "public_stats")."""

    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "public_stats"

    @extend_schema(responses={200: PublicStatsSerializer, 429: OpenApiTypes.OBJECT}, auth=[], tags=["contact"])
    def get(self, request):
        seconds = settings.PUBLIC_STATS_CACHE_SECONDS
        payload = cache.get(CACHE_KEY)
        if payload is None:
            payload = compute_public_stats()
            cache.set(CACHE_KEY, payload, seconds)
        response = Response(payload)
        patch_cache_control(response, public=True, max_age=seconds)
        return response
