from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import permissions, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from accounts.permissions import IsAdminRole

from .models import ServiceReview
from .serializers import AdminReviewListSerializer, AdminReviewSerializer, OwnReviewSerializer, ReviewPromptSerializer, ReviewSubmitSerializer
from .services import answer, is_eligible, prompt_state, summary

NOT_ELIGIBLE = "Reviews are collected from the user portal only."


class _AnswerView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "service_review"

    def _check(self, request):
        if not is_eligible(request.user):
            raise PermissionDenied(NOT_ELIGIBLE)


class ReviewPromptView(APIView):
    """Whether to show the "How was FaceCloud?" card now. The frontend asks after a successful download; ``should_ask`` is true at most once per person."""

    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(responses={200: ReviewPromptSerializer})
    def get(self, request):
        return Response(prompt_state(request.user))


class ReviewSubmitView(_AnswerView):
    """Send the review: ``rating`` 1-5 (required) and an optional ``comment``. 201 the first time; 409 when the person has already reviewed or dismissed."""

    @extend_schema(request=ReviewSubmitSerializer, responses={201: OwnReviewSerializer, 400: OpenApiTypes.OBJECT, 403: OpenApiTypes.OBJECT, 409: OpenApiTypes.OBJECT})
    def post(self, request):
        self._check(request)
        payload = ReviewSubmitSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        review, created = answer(request.user, status=ServiceReview.Status.SUBMITTED, **payload.validated_data)
        if not created:
            return Response({"detail": "You have already answered this question.", "code": "review_already_answered", "status": review.status},
                            status=status.HTTP_409_CONFLICT)
        return Response(OwnReviewSerializer(review).data, status=status.HTTP_201_CREATED)


class ReviewDismissView(_AnswerView):
    """"Not now": the card is closed for good and never shown again. Idempotent: answers with whatever the person's answer already is."""

    @extend_schema(request=None, responses={200: OwnReviewSerializer, 403: OpenApiTypes.OBJECT})
    def post(self, request):
        self._check(request)
        review, _created = answer(request.user, status=ServiceReview.Status.DISMISSED)
        return Response(OwnReviewSerializer(review).data)


def _int_param(request, name, default, low, high):
    raw = request.query_params.get(name, "")
    return min(max(int(raw), low), high) if raw.strip().isdigit() else default


class AdminReviewListView(APIView):
    """Submitted reviews, newest first, with the overall summary (count, average, 1-5 distribution, dismissals). ``rating`` filters one star value; ``limit`` (default 50, at most 200) and ``offset`` page through."""

    permission_classes = [IsAdminRole]

    @extend_schema(
        parameters=[
            OpenApiParameter("rating", int, description="Only reviews with this many stars (1-5)."),
            OpenApiParameter("limit", int, description="Rows per page (default 50, at most 200)."),
            OpenApiParameter("offset", int, description="Rows to skip."),
        ],
        responses={200: AdminReviewListSerializer, 400: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        rows = ServiceReview.objects.filter(status=ServiceReview.Status.SUBMITTED).select_related("user")
        rating = request.query_params.get("rating", "").strip()
        if rating:
            if rating not in {"1", "2", "3", "4", "5"}:
                return Response({"rating": ["Must be a whole number from 1 to 5."]}, status=status.HTTP_400_BAD_REQUEST)
            rows = rows.filter(rating=int(rating))
        limit = _int_param(request, "limit", 50, 1, 200)
        offset = _int_param(request, "offset", 0, 0, 10**9)
        return Response({
            "count": rows.count(),
            "results": AdminReviewSerializer(rows[offset:offset + limit], many=True).data,
            "summary": summary(),
        })
