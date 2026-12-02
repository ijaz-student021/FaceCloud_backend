"""Re-run the face check and the quality check for photographs held back only because their faces were small (before small faces that can be recognised were accepted).

    python manage.py recheck_small_face_photos                 # list them (dry run: changes nothing)
    python manage.py recheck_small_face_photos --owner 15      # only one person's photographs
    python manage.py recheck_small_face_photos --apply         # re-run them

A photograph whose face check said ``face_too_small`` or ``group_face_too_small`` used to need "a manual look" although its faces are big enough to recognise (the
person-folder rule, ``identities.services.face_grouping_check``). The face check now accepts such a photograph; this re-runs the two checks for the ones already
uploaded, so their "why" disappears. Only photographs in a personal workspace (no moderator decides there); a photograph in an organization is listed and left to its
moderator. An enhancement or a person folder the photograph already has stays as it is (both are idempotent).
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from identities.services import face_grouping_check
from identities.verdict import no_moderator_can_decide
from quality_control.models import ImageQualityDecision
from quality_control.services import enqueue_quality_analysis
from uploads.models import ImageUpload
from validation.models import FaceValidationResult
from validation.services import validate_image_faces_safely

SMALL_FACE_REASONS = ("face_too_small", "group_face_too_small")


def recognisable(faces):
    return any(face_grouping_check(face, len(faces))[0] for face in faces)


def plan(owner_id=None):
    """``(to_recheck, left_alone)``: photographs to re-run, and ``[(image, why)]`` that are not."""
    queryset = ImageUpload.objects.filter(
        status="uploaded", face_validation__decision=FaceValidationResult.Decision.NEEDS_REVIEW, face_validation__rejection_reason__in=SMALL_FACE_REASONS,
        quality_decision__status=ImageQualityDecision.Status.COMPLETED,
    ).select_related("face_validation", "batch__organization").order_by("pk")
    if owner_id is not None:
        queryset = queryset.filter(owner_id=owner_id)
    to_recheck, left_alone = [], []
    for image in queryset:
        if not recognisable(list(image.face_validation.faces or [])):
            continue                                      # still too small to recognise: the review is right
        if no_moderator_can_decide(image):
            to_recheck.append(image)
        else:
            left_alone.append((image, "in an organization: its moderator decides"))
    return to_recheck, left_alone


class Command(BaseCommand):
    help = "Re-run the face and quality checks for photographs held back only for small faces that can be recognised (a dry run unless --apply is given)."

    def add_arguments(self, parser):
        parser.add_argument("--owner", type=int, help="Only this person's photographs (user id).")
        parser.add_argument("--apply", action="store_true", help="Re-run them. Without it nothing is changed.")

    def handle(self, *args, **options):
        from django.contrib.auth import get_user_model

        if options["owner"] is not None and not get_user_model().objects.filter(pk=options["owner"]).exists():
            raise CommandError(f"There is no user with id {options['owner']}.")
        to_recheck, left_alone = plan(options["owner"])
        out = self.stdout.write
        out(f"Photographs to re-check: {len(to_recheck)}")
        for image in to_recheck:
            out(f"  photo {image.pk} (owner {image.owner_id}): {image.face_validation.rejection_reason}, {image.face_validation.face_count} face(s)")
        if left_alone:
            out(f"Left alone: {len(left_alone)}")
            for image, why in left_alone:
                out(f"  photo {image.pk} (owner {image.owner_id}): {why}")
        if not options["apply"]:
            out("\nDry run: nothing was changed. Run again with --apply to re-check these photographs.")
            return
        done = failed = 0
        for image in to_recheck:
            try:
                with transaction.atomic():
                    validate_image_faces_safely(image)
                    enqueue_quality_analysis(image)
                done += 1
            except Exception as error:      # one photograph must not stop the others
                failed += 1
                self.stderr.write(f"  photo {image.pk}: could not be re-checked ({type(error).__name__})")
        out(f"\nRe-checked {done} photograph(s); {failed} could not be. The new verdicts appear in a few seconds.")
