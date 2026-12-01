"""Crop, rotate and straighten in the gallery editor (enhancement/geometry.py)."""
from unittest.mock import patch

import cv2
import numpy as np
from django.test import SimpleTestCase

from . import geometry as edit_geometry
from .serializers import GalleryEditRequestSerializer, PreviewRequestSerializer
from .tasks import process_gallery_edit
from .models import ImageEditVersion
from .test_previews import PreviewFixture


def request(**geometry_and_more):
    serializer = GalleryEditRequestSerializer(data={"mode": "manual", "adjustments": {"contrast": 10}, **geometry_and_more})
    return serializer.is_valid(), serializer


class GeometryValidationTests(SimpleTestCase):
    def test_a_valid_geometry_is_stored_with_the_adjustments(self):
        ok, serializer = request(geometry={"rotate": 90, "straighten": -4.5, "crop": {"x": 0.1, "y": 0.2, "width": 0.5, "height": 0.6}})
        self.assertTrue(ok, serializer.errors)
        self.assertEqual(serializer.validated_data["adjustments"]["geometry"],
                         {"rotate": 90, "straighten": -4.5, "crop": {"x": 0.1, "y": 0.2, "width": 0.5, "height": 0.6}})
        self.assertEqual(serializer.validated_data["adjustments"]["contrast"], 10.0)

    def test_auto_mode_keeps_its_geometry_too(self):
        serializer = PreviewRequestSerializer(data={"mode": "auto", "intent": "auto", "revision": 1, "geometry": {"rotate": 270}})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["adjustments"], {"intent": "auto", "geometry": {"rotate": 270, "straighten": 0.0, "crop": None}})

    def test_old_payloads_and_neutral_geometry_are_unchanged(self):
        for extra in ({}, {"geometry": None}, {"geometry": {}},
                      {"geometry": {"rotate": 0, "straighten": 0, "crop": {"x": 0, "y": 0, "width": 1, "height": 1}}}):
            ok, serializer = request(**extra)
            self.assertTrue(ok, serializer.errors)
            self.assertNotIn("geometry", serializer.validated_data["adjustments"], extra)
            self.assertNotIn("geometry", serializer.validated_data)

    def test_bad_geometry_is_a_field_error(self):
        bad = [
            {"rotate": 45}, {"rotate": True}, {"straighten": 45.5}, {"straighten": -46}, {"straighten": "nan"}, {"straighten": True},
            {"crop": {"x": 0.6, "y": 0, "width": 0.5, "height": 1}}, {"crop": {"x": 0, "y": 0.7, "width": 1, "height": 0.4}},
            {"crop": {"x": 0, "y": 0, "width": 0.01, "height": 1}}, {"crop": {"x": -0.1, "y": 0, "width": 0.5, "height": 0.5}},
            {"crop": {"x": 0, "y": 0, "width": 0.5}}, {"crop": [0, 0, 1, 1]}, {"crop": {"x": 0, "y": 0, "width": 1, "height": 1, "z": 1}},
            {"zoom": 2}, "rotate",
        ]
        for geometry in bad:
            ok, serializer = request(geometry=geometry)
            self.assertFalse(ok, geometry)
            self.assertIn("geometry", serializer.errors, geometry)

    def test_geometry_inside_the_adjustments_is_refused_like_any_unknown_control(self):
        serializer = GalleryEditRequestSerializer(data={"mode": "manual", "adjustments": {"geometry": {"rotate": 90}}})
        self.assertFalse(serializer.is_valid())

    def test_a_crop_that_would_be_a_few_pixels_is_refused(self):
        with self.assertRaises(Exception):
            edit_geometry.check_size(200, 200, {"crop": {"x": 0, "y": 0, "width": 0.03, "height": 0.5}})
        edit_geometry.check_size(2000, 2000, {"crop": {"x": 0, "y": 0, "width": 0.03, "height": 0.5}})


class GeometryRenderTests(SimpleTestCase):
    def setUp(self):
        self.image = np.zeros((300, 400, 3), np.uint8)     # 400 wide, 300 high
        self.image[:10, :10] = (0, 0, 255)                  # a red mark in the top-left corner

    def test_neutral_geometry_returns_the_same_image(self):
        self.assertIs(edit_geometry.apply(self.image, None), self.image)
        self.assertIs(edit_geometry.apply(self.image, {"rotate": 0, "straighten": 0, "crop": None}), self.image)

    def test_quarter_turns_are_exact_and_clockwise(self):
        right = edit_geometry.apply(self.image, {"rotate": 90})
        self.assertEqual(right.shape[:2], (400, 300))
        self.assertEqual(tuple(right[0, -1]), (0, 0, 255))      # top-left went to top-right
        left = edit_geometry.apply(self.image, {"rotate": 270})
        self.assertEqual(tuple(left[-1, 0]), (0, 0, 255))       # top-left went to bottom-left
        np.testing.assert_array_equal(edit_geometry.apply(self.image, {"rotate": 180}), self.image[::-1, ::-1])

    def test_a_crop_cuts_the_frame_after_the_turn(self):
        crop = {"x": 0.0, "y": 0.0, "width": 0.5, "height": 0.25}
        out = edit_geometry.apply(self.image, {"rotate": 90, "crop": crop})
        self.assertEqual(out.shape[:2], (100, 150))
        self.assertEqual(edit_geometry.output_size(400, 300, {"rotate": 90, "crop": crop}), (150, 100))
        plain = edit_geometry.apply(self.image, {"crop": {"x": 0.5, "y": 0.5, "width": 0.5, "height": 0.5}})
        np.testing.assert_array_equal(plain, self.image[150:, 200:])

    def test_straighten_keeps_the_shape_and_never_shows_an_empty_corner(self):
        for width, height in ((400, 300), (300, 400), (1400, 900)):
            white = np.full((height, width, 3), 255, np.uint8)
            for degrees in (0.5, 7, -13, 30, 45, -45):
                # Nearest sampling with a black border: any pixel outside the turned photo would show as black.
                with patch.object(edit_geometry.cv2, "BORDER_REPLICATE", cv2.BORDER_CONSTANT):
                    out = edit_geometry.apply(white, {"straighten": degrees}, interpolation=cv2.INTER_NEAREST)
                self.assertEqual(int(out.min()), 255, (width, height, degrees))
                self.assertAlmostEqual(out.shape[1] / out.shape[0], width / height, delta=0.01)
                self.assertEqual((out.shape[1], out.shape[0]), edit_geometry.output_size(width, height, {"straighten": degrees}))

    def test_straighten_turns_clockwise_for_a_positive_angle(self):
        image = np.zeros((400, 400), np.uint8)
        image[195:205, :] = 255                               # a horizontal bar through the centre
        out = edit_geometry.apply(image, {"straighten": 20})
        rows_left = np.where(out[:, 30] > 128)[0]             # turned clockwise, the bar rises on the left and falls on the right
        rows_right = np.where(out[:, -30] > 128)[0]
        self.assertLess(rows_left.mean(), rows_right.mean())

    def test_alpha_and_baseline_are_cut_the_same_way(self):
        geometry = {"rotate": 90, "straighten": 3, "crop": {"x": 0.1, "y": 0.1, "width": 0.6, "height": 0.5}}
        alpha = np.full((300, 400), 255, np.uint8)
        self.assertEqual(edit_geometry.apply_alpha(alpha, geometry).shape, edit_geometry.apply(self.image, geometry).shape[:2])


GEOMETRY = {"rotate": 90, "straighten": 6.0, "crop": {"x": 0.1, "y": 0.15, "width": 0.7, "height": 0.6}}


class EditorGeometryApiTests(PreviewFixture):
    def test_the_configuration_describes_the_geometry(self):
        body = self.client.get("/api/enhancements/editor/configuration/").json()
        self.assertEqual(body["geometry"]["rotate"]["choices"], [0, 90, 180, 270])
        self.assertEqual(set(body["geometry"]["aspect_presets"]), {"free", "original", "1:1", "4:5", "16:9", "3:2"})

    def test_a_preview_without_geometry_is_as_before(self):
        body = self.preview(1).json()
        self.assertNotIn("geometry", body["requested_adjustments"])
        self.assertNotIn("geometry", body["render"])
        self.assertEqual(body["source"]["full_width"], 1400)

    def test_a_turned_cropped_preview_has_the_cut_shape_and_reports_the_full_size(self):
        response = self.preview(1, {"mode": "manual", "adjustments": {"contrast": 10}, "geometry": GEOMETRY})
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        full_width, full_height = edit_geometry.output_size(1400, 900, GEOMETRY)
        self.assertEqual(body["render"]["full_resolution"], [full_width, full_height])
        self.assertAlmostEqual(body["width"] / body["height"], full_width / full_height, delta=0.02)
        self.assertEqual(body["render"]["geometry"]["rotate"], 90)
        self.assertEqual(body["requested_adjustments"]["geometry"]["crop"]["width"], 0.7)

    def test_a_crop_only_edit_is_saved_cropped_and_downloads_cropped(self):
        url = f"/api/enhancements/results/{self.result.pk}/edits/"
        geometry = {"crop": {"x": 0.25, "y": 0.0, "width": 0.5, "height": 1.0}}
        response = self.client.post(url, {"mode": "manual", "adjustments": {}, "geometry": geometry}, format="json")
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(process_gallery_edit.run(response.json()["id"])["status"], "completed")
        edit = ImageEditVersion.objects.get(pk=response.json()["id"])
        self.assertEqual((edit.output_width, edit.output_height), (700, 900))
        self.assertEqual(edit.quality_metadata["outcome"], "rendered")
        download = self.client.get(f"/api/enhancements/edits/{edit.pk}/download/")
        self.assertEqual(download.status_code, 200)
        data = b"".join(download.streaming_content) if download.streaming else download.content
        self.assertEqual(cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR).shape[:2], (900, 700))

    def test_a_saved_geometry_edit_looks_like_its_preview_including_the_intensity_blend(self):
        made = self.preview(1, {"mode": "manual", "adjustments": {"contrast": 15, "intensity": 60}, "geometry": GEOMETRY}).json()
        saved = self.client.post(f"/api/enhancements/previews/{made['id']}/save/")
        self.assertEqual(saved.status_code, 202, saved.content)
        self.assertEqual(process_gallery_edit.run(saved.json()["id"])["status"], "completed")
        edit = ImageEditVersion.objects.get(pk=saved.json()["id"])
        self.assertEqual((edit.output_width, edit.output_height), edit_geometry.output_size(1400, 900, GEOMETRY))
        with edit.edited_file.open("rb") as handle:
            full = cv2.imdecode(np.frombuffer(handle.read(), np.uint8), cv2.IMREAD_COLOR)
        data, _ = self.image_of(made["id"])
        shown = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        shrunk = cv2.resize(full, (shown.shape[1], shown.shape[0]), interpolation=cv2.INTER_AREA)
        difference = float(np.abs(shrunk.astype(int) - shown.astype(int)).mean())
        self.assertLess(difference, 3.0, f"preview and full-resolution save differ by {difference:.2f} levels")
