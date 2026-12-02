"""The group_small_faces command: photographs whose faces were all skipped as too small get their folders, a dry run changes nothing, and a
photograph that already has a face in a folder is left alone."""
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings

from .models import IdentityAnalysis, IdentityGroup, IdentityMembership
from .services import create_or_reset_identity_analysis
from .test_regrouping import Base, Provider, a_face, vec


def small(x):
    """A face as a phone photo of a person standing a few metres away records it: 1.3 % of the frame, 124 px wide, the detector sure."""
    return a_face(x, width=124, height=166, area_ratio=0.0131, confidence=0.92)


@override_settings(IDENTITY_MIN_FACE_EDGE_PIXELS=48, IDENTITY_SMALL_FACE_MIN_CONFIDENCE=0.80)
class GroupSmallFacesCommandTests(Base):
    def setUp(self):
        super().setUp()
        Provider.vectors = {1: vec(1, 0, 0), 2: vec(0, 1, 0), 3: vec(0, 0, 1), 4: vec(1, 1, 0)}
        with override_settings(IDENTITY_MIN_FACE_EDGE_PIXELS=1000):          # the rule before this change: small faces were skipped
            self.skipped = self.photo([small(1)], decision="needs_review", quality="needs_review")
            self.analyse(self.skipped)
            self.partly = self.photo([a_face(2), a_face(3, width=80, height=100, area_ratio=0.005, confidence=0.92)], quality="accepted")   # under the 1.2 % group bar
            self.analyse(self.partly)
        self.tiny = self.photo([a_face(4, width=30, height=34, area_ratio=0.001)], quality="accepted")
        self.analyse(self.tiny)

    def run_command(self, *args):
        out = StringIO()

        def requeue(image, force=False):
            create_or_reset_identity_analysis(image, force=force)
            return self.analyse(image)

        with patch("identities.management.commands.group_small_faces.enqueue_identity_analysis", side_effect=requeue) as enqueue:
            call_command("group_small_faces", *args, stdout=out)
        return out.getvalue(), enqueue

    def test_before_the_command_the_small_face_had_no_folder(self):
        self.assertEqual(IdentityAnalysis.objects.get(image=self.skipped).face_count, 0)
        self.assertEqual(IdentityGroup.objects.count(), 1)                            # only the big face of the partly grouped photograph

    def test_a_dry_run_lists_the_photograph_and_changes_nothing(self):
        output, enqueue = self.run_command("--owner", str(self.owner.pk))
        enqueue.assert_not_called()
        self.assertIn(f"photo {self.skipped.pk} ", output)
        self.assertIn("1 face(s) can now be grouped, 0 before", output)
        self.assertIn(f"photo {self.partly.pk} (owner {self.owner.pk}): 1 of its faces are already in folders", output)
        self.assertNotIn(f"photo {self.tiny.pk} ", output)
        self.assertIn("Dry run", output)
        self.assertEqual(IdentityGroup.objects.count(), 1)

    def test_apply_gives_the_small_face_its_folder_and_leaves_the_rest_alone(self):
        partly_faces = list(IdentityMembership.objects.filter(identity_face__image=self.partly).values_list("pk", flat=True))
        output, enqueue = self.run_command("--owner", str(self.owner.pk), "--apply")
        self.assertEqual([call.args[0].pk for call in enqueue.call_args_list], [self.skipped.pk])
        self.assertTrue(all(call.kwargs["force"] for call in enqueue.call_args_list))
        analysis = IdentityAnalysis.objects.get(image=self.skipped)
        self.assertEqual((analysis.status, analysis.face_count), ("completed", 1))
        self.assertEqual(IdentityMembership.objects.get(identity_face__image=self.skipped).state, IdentityMembership.State.NEW_GROUP)
        self.assertEqual(IdentityGroup.objects.count(), 2)
        self.assertEqual(list(IdentityMembership.objects.filter(identity_face__image=self.partly).values_list("pk", flat=True)), partly_faces)
        self.assertIn("Queued 1 photograph(s)", output)
        # Running it again finds nothing more to do.
        output, enqueue = self.run_command("--owner", str(self.owner.pk), "--apply")
        enqueue.assert_not_called()
        self.assertIn("Photographs to group again: 0", output)

    def test_an_unknown_owner_is_an_error(self):
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command("group_small_faces", "--owner", "999999", stdout=StringIO())
