"""What people think of FaceCloud: the star rating and comment asked for once, after their first successful download."""
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

COMMENT_MAX_LENGTH = 2000


class ServiceReview(models.Model):
    """One row per person, ever: a submitted review (1-5 stars and an optional comment), or a dismissal ("Not now" closes it for good).

    The row existing is what stops the question from being asked again, so a person is asked at most once.
    """

    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Submitted"
        DISMISSED = "dismissed", "Dismissed"

    class Source(models.TextChoices):
        DOWNLOAD = "download", "After a download"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="service_review")
    status = models.CharField(max_length=12, choices=Status.choices)
    rating = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(5)])
    comment = models.TextField(max_length=COMMENT_MAX_LENGTH, blank=True)
    source = models.CharField(max_length=32, choices=Source.choices, default=Source.DOWNLOAD)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")
        indexes = [models.Index(fields=["status", "-created_at"], name="review_status_created")]
        constraints = [
            models.CheckConstraint(
                condition=(Q(status="submitted", rating__gte=1, rating__lte=5) | Q(status="dismissed", rating__isnull=True)),
                name="review_rating_matches_status",
            ),
        ]

    def __str__(self):
        return f"review:{self.user_id}:{self.status}:{self.rating or '-'}"
