"""Crop, rotate and straighten for the gallery editor.

A request may carry an optional ``geometry`` object next to its adjustments::

    {"rotate": 0 | 90 | 180 | 270,          # clockwise quarter turns
     "straighten": -45.0 .. 45.0,            # degrees, positive turns the photo clockwise
     "crop": {"x": 0-1, "y": 0-1, "width": 0-1, "height": 0-1}}

It is applied in this order, before any tone control, to the enhanced image, its transparency and the unenhanced
baseline alike, so a preview and the full-resolution save are cut the same way:

1. ``rotate``: an exact quarter turn (no resampling).
2. ``straighten``: the photo is turned by the angle and then zoomed to the largest centred rectangle of the same
   shape that lies wholly inside it, as Google Photos does, so no empty corner can ever show.
3. ``crop``: a rectangle in fractions of the frame that steps 1 and 2 produced.

Every field is optional; an absent or neutral geometry (no turn, no tilt, the whole frame) changes nothing, so a
client that never sends it gets exactly the earlier result.
"""
import math

import cv2
from rest_framework import serializers

from .controls import StrictFloatField

ROTATIONS = (0, 90, 180, 270)
STRAIGHTEN_LIMIT = 45.0
MIN_CROP_FRACTION = 0.02     # a crop side may not be smaller than 2 % of the frame
MIN_CROP_PIXELS = 8          # nor, once applied, smaller than 8 pixels
EDGE_TOLERANCE = 1e-6        # rounding a client may make at the far edge
ASPECT_PRESETS = {"free": None, "original": "original", "1:1": 1.0, "4:5": 0.8, "16:9": 16 / 9, "3:2": 1.5}
FULL_FRAME = {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}


class CropSerializer(serializers.Serializer):
    x = StrictFloatField(min_value=0.0, max_value=1.0, help_text="Left edge, as a fraction of the frame's width.")
    y = StrictFloatField(min_value=0.0, max_value=1.0, help_text="Top edge, as a fraction of the frame's height.")
    width = StrictFloatField(min_value=MIN_CROP_FRACTION, max_value=1.0, help_text="Width, as a fraction of the frame's width.")
    height = StrictFloatField(min_value=MIN_CROP_FRACTION, max_value=1.0, help_text="Height, as a fraction of the frame's height.")

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError({"non_field_errors": ["Send the crop as an object with x, y, width and height."]})
        unknown = sorted(set(data) - set(self.fields))
        if unknown:
            raise serializers.ValidationError({name: ["Not a crop field. Use x, y, width and height."] for name in unknown})
        return super().to_internal_value(data)

    def validate(self, attrs):
        errors = {}
        if attrs["x"] + attrs["width"] > 1.0 + EDGE_TOLERANCE:
            errors["width"] = ["The crop goes past the right edge (x + width must be at most 1)."]
        if attrs["y"] + attrs["height"] > 1.0 + EDGE_TOLERANCE:
            errors["height"] = ["The crop goes past the bottom edge (y + height must be at most 1)."]
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class GeometrySerializer(serializers.Serializer):
    """Optional crop, quarter-turn and straighten; see ``enhancement/geometry.py``."""

    rotate = serializers.ChoiceField(
        choices=ROTATIONS, required=False, default=0,
        help_text="Clockwise quarter turns: 0, 90, 180 or 270. Rotate-left is 270.",
    )
    straighten = StrictFloatField(
        min_value=-STRAIGHTEN_LIMIT, max_value=STRAIGHTEN_LIMIT, required=False, default=0.0,
        help_text=(
            "Degrees, -45 to 45; positive turns the photo clockwise. The photo is then zoomed to the largest centred "
            "rectangle of the same shape inside it, so no empty corner shows."
        ),
    )
    crop = CropSerializer(
        required=False, allow_null=True, default=None,
        help_text="A rectangle in 0-1 fractions of the frame after rotate and straighten. Omitted or null keeps the whole frame.",
    )

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError({"non_field_errors": ["Send the geometry as an object."]})
        unknown = sorted(set(data) - set(self.fields))
        if unknown:
            raise serializers.ValidationError({name: ["Not a geometry field. Use rotate, straighten and crop."] for name in unknown})
        return super().to_internal_value(data)


def normalize(geometry):
    """A validated geometry in its stored form, or ``None`` when it changes nothing."""
    if not geometry:
        return None
    rotate = int(geometry.get("rotate") or 0) % 360
    straighten = round(float(geometry.get("straighten") or 0.0), 3)
    crop = geometry.get("crop")
    crop = {key: round(float(crop[key]), 6) for key in ("x", "y", "width", "height")} if crop else None
    if crop == FULL_FRAME:
        crop = None
    if rotate == 0 and straighten == 0.0 and crop is None:
        return None
    return {"rotate": rotate, "straighten": straighten, "crop": crop}


def is_neutral(geometry):
    return normalize(geometry) is None


def straighten_scale(width, height, degrees):
    """How much a ``width`` x ``height`` frame turned by ``degrees`` is zoomed so that no empty corner shows."""
    theta = math.radians(abs(degrees))
    cos, sin = math.cos(theta), math.sin(theta)
    return min(width / (width * cos + height * sin), height / (width * sin + height * cos))


def _turned_size(width, height, rotate):
    return (height, width) if rotate in (90, 270) else (width, height)


def _plan(width, height, geometry):
    """``(frame_w, frame_h, x0, y0, out_w, out_h)`` in pixels of the turned, straightened frame."""
    turned_w, turned_h = _turned_size(width, height, geometry["rotate"])
    if geometry["straighten"]:
        scale = straighten_scale(turned_w, turned_h, geometry["straighten"])
        frame_w, frame_h = turned_w * scale, turned_h * scale
    else:
        frame_w, frame_h = float(turned_w), float(turned_h)
    crop = geometry["crop"] or FULL_FRAME
    x0, y0 = crop["x"] * frame_w, crop["y"] * frame_h
    out_w = max(1, min(int(round(crop["width"] * frame_w)), int(math.floor(frame_w - x0 + 0.5))))
    out_h = max(1, min(int(round(crop["height"] * frame_h)), int(math.floor(frame_h - y0 + 0.5))))
    return frame_w, frame_h, x0, y0, out_w, out_h


def output_size(width, height, geometry):
    """``(width, height)`` of an image of this size after ``geometry`` (unchanged for none)."""
    geometry = normalize(geometry)
    if geometry is None:
        return int(width), int(height)
    return _plan(width, height, geometry)[4:]


def check_size(width, height, geometry):
    """Refuse a geometry whose result would be too small to be a photograph."""
    out_w, out_h = output_size(width, height, geometry)
    if min(out_w, out_h) < MIN_CROP_PIXELS:
        raise serializers.ValidationError({"geometry": [f"The crop is too small: the result would be {out_w} x {out_h} pixels."]})


_TURNS = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}


def apply(image, geometry, *, interpolation=cv2.INTER_CUBIC):
    """``image`` (H x W, or H x W x C) turned, straightened and cropped; the same array when the geometry is neutral."""
    geometry = normalize(geometry)
    if image is None or geometry is None:
        return image
    if geometry["rotate"]:
        image = cv2.rotate(image, _TURNS[geometry["rotate"]])
    height, width = image.shape[:2]
    frame_w, frame_h, x0, y0, out_w, out_h = _plan(width, height, {**geometry, "rotate": 0})
    if not geometry["straighten"]:
        left, top = int(round(x0)), int(round(y0))
        left, top = min(left, width - out_w), min(top, height - out_h)
        return image[top:top + out_h, left:left + out_w].copy()
    # One resampling: the output pixel (u, v) is the frame pixel (offset + crop origin + (u, v)), and the frame is
    # the centred zoomed rectangle of the photo turned about its centre.
    # OpenCV puts pixel centres on integers, so the photo's centre is ((width - 1) / 2, (height - 1) / 2).
    matrix = cv2.getRotationMatrix2D(((width - 1) / 2.0, (height - 1) / 2.0), -geometry["straighten"], 1.0)
    matrix[0, 2] -= (width - frame_w) / 2.0 + x0
    matrix[1, 2] -= (height - frame_h) / 2.0 + y0
    # BORDER_REPLICATE only matters within half a pixel of the rectangle's corners (rounding); nothing empty shows.
    return cv2.warpAffine(image, matrix, (out_w, out_h), flags=interpolation, borderMode=cv2.BORDER_REPLICATE)


def apply_alpha(alpha, geometry):
    return apply(alpha, geometry, interpolation=cv2.INTER_LINEAR)


def contract():
    """What the editor configuration endpoint says about geometry."""
    return {
        "order": ["rotate", "straighten", "crop", "tone controls"],
        "rotate": {"choices": list(ROTATIONS), "default": 0, "direction": "clockwise"},
        "straighten": {"minimum": -STRAIGHTEN_LIMIT, "maximum": STRAIGHTEN_LIMIT, "default": 0.0, "step": 0.1,
                       "direction": "positive is clockwise", "fill": "zoom to the largest centred rectangle of the same shape"},
        "crop": {"units": "fractions of the frame after rotate and straighten", "minimum_fraction": MIN_CROP_FRACTION,
                 "minimum_pixels": MIN_CROP_PIXELS, "default": None},
        "aspect_presets": {name: (round(value, 6) if isinstance(value, float) else value) for name, value in ASPECT_PRESETS.items()},
    }
