"""recheck_small_face_photos: a personal photograph held back only for small faces that can be recognised is re-checked; one too small to recognise, or one in an
organization, is not; a dry run changes nothing."""
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings

from validation.models import FaceValidationResult

from .test_effective_decision import EffectiveDecisionBase

RECOGNISABLE = {"x": 400, "y": 300, "width": 124, "height": 166, "area_ratio": 0.013, "confidence": 0.92}
TOO_SMALL = {"x": 400, "y": 300, "width": 30, "height": 36, "area_ratio": 0.001, "confidence": 0.92}


@override_settings(IDENTITY_MIN_FACE_EDGE_PIXELS=48, IDENTITY_SMALL_FACE_MIN_CONFIDENCE=0.80, YUNET_SCORE_THRESHOLD=0.75)
class RecheckSmallFacePhotosTests(EffectiveDecisionBase):
    def held_back(self, batch, faces, reason="face_too_small"):
        image = self.photo(batch, "needs_review", reasons=["face_validation_required"], face="needs_review", face_reason=reason)
        FaceValidationResult.objects.filter(image=image).update(faces=faces, face_count=len(faces))
        return image

    def setUp(self):
        super().setUp()
        self.full_length = self.held_back(self.batch("personal"), [RECOGNISABLE])
        self.group = self.held_back(self.batch("personal"), [RECOGNISABLE, RECOGNISABLE, TOO_SMALL], reason="group_face_too_small")
        self.tiny = self.held_back(self.batch("personal"), [TOO_SMALL])
        self.team_photo = self.held_back(self.batch("team"), [RECOGNISABLE])
        self.accepted = self.photo(self.batch("personal"), "accepted")

    def run_command(self, *args):
        out = StringIO()
        with patch("quality_control.management.commands.recheck_small_face_photos.validate_image_faces_safely") as validate, \
                patch("quality_control.management.commands.recheck_small_face_photos.enqueue_quality_analysis") as enqueue:
            call_command("recheck_small_face_photos", *args, stdout=out)
        return out.getvalue(), validate, enqueue

    def test_a_dry_run_lists_the_right_photographs_and_changes_nothing(self):
        output, validate, enqueue = self.run_command()
        validate.assert_not_called()
        enqueue.assert_not_called()
        self.assertIn("Photographs to re-check: 2", output)
        self.assertIn(f"photo {self.full_length.pk} ", output)
        self.assertIn(f"photo {self.group.pk} ", output)
        self.assertNotIn(f"photo {self.tiny.pk} ", output)
        self.assertNotIn(f"photo {self.accepted.pk} ", output)
        self.assertIn(f"photo {self.team_photo.pk} (owner {self.owner.pk}): in an organization", output)
        self.assertIn("Dry run", output)

    def test_apply_re_runs_both_checks_for_those_photographs_only(self):
        output, validate, enqueue = self.run_command("--apply")
        self.assertEqual([call.args[0].pk for call in validate.call_args_list], [self.full_length.pk, self.group.pk])
        self.assertEqual([call.args[0].pk for call in enqueue.call_args_list], [self.full_length.pk, self.group.pk])
        self.assertIn("Re-checked 2 photograph(s); 0 could not be.", output)

    def test_one_owner_only(self):
        output, _validate, _enqueue = self.run_command("--owner", str(self.owner.pk))
        self.assertIn("Photographs to re-check: 2", output)
