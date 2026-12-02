"""Put into person folders the faces that were skipped as too small before ``IDENTITY_MIN_FACE_EDGE_PIXELS`` existed.

    python manage.py group_small_faces                      # a dry run for every owner: lists the photographs, changes nothing
    python manage.py group_small_faces --owner 15           # a dry run for one owner
    python manage.py group_small_faces --owner 15 --apply   # queues the analysis again for those photographs

A photograph is analysed again only when the current rule (``identities.services.face_grouping_check``) would group more of its faces than it did and
none of its faces is in a folder or waiting for review yet: the analysis starts from scratch, so a photograph that already has a face in a folder is left
alone and listed. The usual rules still apply: a rejected photograph, one waiting for a moderator or an owner without face consent is not grouped.
Photographs are queued in upload order, so the new folders are numbered in that order.
"""
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from rest_framework.exceptions import ValidationError

from identities.models import IdentityAnalysis
from identities.services import enqueue_identity_analysis, face_grouping_check, photo_is_rejected
from identities.verdict import verdict_allows_grouping
from privacy.errors import ConsentRequired


def groupable_faces(faces):
    return sum(1 for face in faces if face_grouping_check(face, len(faces))[0])


def plan(owner=None):
    """``(to_analyse, left_alone)``: ``[(analysis, faces now groupable)]`` and ``[(analysis, why)]``."""
    analyses = (
        IdentityAnalysis.objects.filter(status__in=[IdentityAnalysis.Status.COMPLETED, IdentityAnalysis.Status.NEEDS_REVIEW])
        .select_related("image__batch__organization", "face_validation", "owner").order_by("image_id")
    )
    if owner is not None:
        analyses = analyses.filter(owner=owner)
    to_analyse, left_alone = [], []
    for analysis in analyses:
        faces = list(analysis.face_validation.faces or [])
        now = groupable_faces(faces)
        if now <= (analysis.face_count or 0):
            continue
        if analysis.faces.exists():
            left_alone.append((analysis, f"{analysis.face_count} of its faces are already in folders; the rest stay out"))
        elif photo_is_rejected(analysis.image):
            left_alone.append((analysis, "the photograph was rejected"))
        elif not verdict_allows_grouping(analysis.image)[0]:
            left_alone.append((analysis, "waiting for its quality verdict or a moderator"))
        else:
            to_analyse.append((analysis, now))
    return to_analyse, left_alone


class Command(BaseCommand):
    help = "Group the faces skipped as too small before the small-face rule (a dry run unless --apply is given)."

    def add_arguments(self, parser):
        parser.add_argument("--owner", type=int, help="Only this owner's photographs (user id).")
        parser.add_argument("--apply", action="store_true", help="Queue the analyses (without it nothing changes).")

    def handle(self, *args, **options):
        owner = None
        if options["owner"] is not None:
            owner = get_user_model().objects.filter(pk=options["owner"]).first()
            if owner is None:
                raise CommandError(f"There is no user with id {options['owner']}.")
        to_analyse, left_alone = plan(owner)
        out = self.stdout.write
        out(f"Photographs to group again: {len(to_analyse)}")
        for analysis, now in to_analyse:
            out(f"  photo {analysis.image_id} (owner {analysis.owner_id} {analysis.owner.get_username()}): {now} face(s) can now be grouped, {analysis.face_count or 0} before")
        if left_alone:
            out(f"Left alone: {len(left_alone)}")
            for analysis, why in left_alone:
                out(f"  photo {analysis.image_id} (owner {analysis.owner_id}): {why}")
        if not options["apply"]:
            out("\nDry run: nothing was changed. Run again with --apply to queue these photographs.")
            return
        queued = 0
        for analysis, _now in to_analyse:
            try:
                enqueue_identity_analysis(analysis.image, force=True)
                queued += 1
            except (ConsentRequired, ValidationError) as error:
                out(f"  photo {analysis.image_id}: not queued ({getattr(error, 'detail', error)})")
        out(f"\nQueued {queued} photograph(s). The worker groups them in a few seconds each; the folders appear on the Person Folders page.")
