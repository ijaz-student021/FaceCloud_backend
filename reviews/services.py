import logging

from django.db import IntegrityError, transaction
from django.db.models import Avg, Count

from .models import ServiceReview

logger = logging.getLogger(__name__)


def is_eligible(user):
    """Only people who use the user portal are asked (organization members included); moderators and administrators never are."""
    from accounts.services import dashboard_for_user

    return bool(user is not None and user.is_authenticated and dashboard_for_user(user) == "user")


def prompt_state(user):
    eligible = is_eligible(user)
    existing = ServiceReview.objects.filter(user=user).values_list("status", flat=True).first()
    return {"should_ask": eligible and existing is None, "eligible": eligible, "status": existing or "not_asked"}


def answer(user, *, status, rating=None, comment="", source=ServiceReview.Source.DOWNLOAD):
    """Record the person's one answer. Returns ``(review, created)``; an existing answer is returned unchanged (``created`` False)."""
    try:
        with transaction.atomic():
            review = ServiceReview.objects.create(user=user, status=status, rating=rating, comment=comment, source=source)
    except IntegrityError:          # already answered, possibly a moment ago in another tab
        return ServiceReview.objects.get(user=user), False
    if status == ServiceReview.Status.SUBMITTED:
        transaction.on_commit(lambda: _tell_admins(review))
    return review, True


def summary():
    submitted = ServiceReview.objects.filter(status=ServiceReview.Status.SUBMITTED)
    totals = submitted.aggregate(count=Count("id"), average=Avg("rating"))
    per_star = dict(submitted.values_list("rating").annotate(n=Count("id")).values_list("rating", "n"))
    return {
        "count": totals["count"],
        "average": round(totals["average"], 2) if totals["average"] is not None else None,
        "distribution": {str(star): per_star.get(star, 0) for star in range(1, 6)},
        "dismissed": ServiceReview.objects.filter(status=ServiceReview.Status.DISMISSED).count(),
    }


def _tell_admins(review):
    """The in-app notification for every administrator; never raises (a notification problem must not lose the review)."""
    from notifications.events import notify_admins_service_review

    try:
        notify_admins_service_review(review)
    except Exception:  # noqa: BLE001
        logger.exception("Could not notify the administrators of review %s.", review.pk)
