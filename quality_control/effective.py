"""Review only where someone can review.

A quality verdict ``needs_review`` means "a person has to look at this". In an organization that person is a moderator. A photograph in a **personal workspace** (or in no
organization) has no moderator: nobody can ever decide it, so the verdict is information, not a state. What a person sees for such a photograph is ``accepted`` with tips
("a little dim", "no face found"), never "In review".

* ``decision`` on the stored quality decision stays exactly what the checks found (it is evidence, and what an administrator reads).
* ``effective_decision`` is what it means for the person: ``accepted`` for a personal ``needs_review``, otherwise the stored verdict. ``rejected`` is never softened here.
* ``moderator_can_decide(image)`` is the one rule, used by the status word, the progress and batch status, the My Images filter, the dashboard counts, the notification, the activity
  entry, the ``accepted_results`` package and the quality serializers.

The same rule is written as a database condition (``effective_q``) so filters and counts agree with the Python version.
"""
from django.db.models import Q

# Reason codes as the checks write them (quality_control/services.py, validation/services.py), as a tip for a person whose photograph was accepted anyway. They are
# suggestions in plain words: nothing here asks the person to do anything, and nothing says "review".
TIP_SENTENCES = {
    "face_too_small": "The face is small in this photo; a closer shot gives better results.",
    "group_face_too_small": "The faces in this photo are small; a closer shot gives better results.",
    "severe_blur": "This photo is blurry; a steadier shot is sharper.",
    "borderline_blur": "This photo is a little blurry.",
    "resolution_too_low": "This photo is small; the original, larger file gives better results.",
    "borderline_resolution": "This photo has a low resolution; a larger file gives better results.",
    "severe_underexposure": "This photo is very dark.",
    "underexposed": "This photo is a little dark; more light gives better results.",
    "severe_overexposure": "This photo is very bright.",
    "overexposed": "This photo is a little bright.",
    "contrast_too_low": "This photo looks flat, with little difference between light and dark.",
    "borderline_contrast": "This photo has low contrast.",
    "excessive_noise": "This photo is grainy, usually from low light.",
    "overall_score_below_acceptance": "The overall quality of this photo is modest.",
    "no_face_detected": "No face was found in this photo, so it is not placed in a person folder.",
    "large_group_detected": "This photo has many faces; the largest are grouped.",
    "face_off_center": "A face is cut off by, or very close to, the edge of this photo.",
    "face_validation_rejected": "The face in this photo was not clear.",
    "face_validation_required": "The face check was not sure about this photo.",
    "detector_failed": "The face check could not run on this photo.",
}


def _rejection_applies():
    from django.conf import settings

    return bool(settings.QUALITY_CHECKS_REJECT)


def moderator_can_decide(image):
    """Whether a moderator could ever decide ``image``: it is filed under an organization that is not a personal workspace."""
    organization = image.batch.organization
    return organization is not None and not organization.is_personal


def _person_rejected(image, decision):
    """Whether ``decision`` is a "rejected" that a moderator or an administrator wrote: that one is never softened (quality_control.models: ``decided_by_person``)."""
    quality = getattr(image, "quality_decision", None)
    return decision == "rejected" and quality is not None and quality.decision == "rejected" and bool(getattr(quality, "decided_by_person", False))


def effective_decision(image, decision=None):
    """What the stored verdict means for the person who owns ``image``. ``decision`` defaults to the photograph's saved quality decision (``""`` when there is none)."""
    if decision is None:
        quality = getattr(image, "quality_decision", None)
        decision = quality.decision if quality is not None else ""
    if _person_rejected(image, decision):
        return "rejected"
    if decision == "rejected" and not _rejection_applies() and getattr(image, "status", "") != "rejected":
        decision = "needs_review"                 # a row from before quality checks stopped refusing photographs (an upload marked rejected, e.g. too blurry, stays rejected)
    if decision == "needs_review" and not moderator_can_decide(image):
        return "accepted"
    return decision


def review_required(image, decision=None):
    """Whether the photograph is waiting for a moderator: a ``needs_review`` verdict in an organization."""
    if decision is None:
        quality = getattr(image, "quality_decision", None)
        decision = quality.decision if quality is not None else ""
    if _person_rejected(image, decision):
        return False                                    # a person already decided it: nothing waits for a moderator
    if decision == "rejected" and not _rejection_applies() and getattr(image, "status", "") != "rejected":
        decision = "needs_review"
    return decision == "needs_review" and moderator_can_decide(image)


def tips_for(reasons):
    """Plain sentences for reason codes (unknown codes are skipped), in order, without repeats."""
    seen, tips = set(), []
    for code in reasons or []:
        sentence = TIP_SENTENCES.get(code) if isinstance(code, str) else None
        if sentence and sentence not in seen:
            seen.add(sentence)
            tips.append(sentence)
    return tips


def image_reason_codes(image):
    """The reasons the checks gave for ``image``: the quality reasons, then the face check's when it had a doubt."""
    codes = []
    quality = getattr(image, "quality_decision", None)
    if quality is not None:
        codes += [code for code in (quality.rejection_reasons or []) if isinstance(code, str)]
    validation = getattr(image, "face_validation", None)
    if validation is not None and validation.decision in ("needs_review", "rejected") and validation.rejection_reason:
        codes.append(validation.rejection_reason)
    return codes


def face_tips(image):
    """Tips about the faces of a photograph that was accepted: a single face smaller than the enhancement bar, how many are too small to be grouped (a group
    photograph), and the cap of grouped faces."""
    from django.conf import settings

    validation = getattr(image, "face_validation", None)
    faces = list(getattr(validation, "faces", None) or []) if validation is not None else []
    if not faces or validation.decision != "accepted":
        return []
    if len(faces) == 1:
        from validation.services import MIN_FACE_AREA_RATIO, _face_is_usable

        face = faces[0]
        small_for_enhancement = all(key in face for key in ("area_ratio", "width", "height")) and not _face_is_usable(face, MIN_FACE_AREA_RATIO)
        return [TIP_SENTENCES["face_too_small"]] if small_for_enhancement else []
    from identities.services import face_grouping_check

    # The same rule the grouping uses (a small face is still grouped when it is big and clear enough to recognise); only the faces it skips for their size count.
    checks = [face_grouping_check(face, len(faces)) for face in faces]
    small = sum(1 for ok, why in checks if not ok and why.get("reason") in ("face_too_small", "small_face_unsure"))
    usable = [face for face, (ok, _why) in zip(faces, checks) if ok]
    tips = []
    if small:
        tips.append(f"{small} {'face is' if small == 1 else 'faces are'} too small to place in a person folder; a closer shot would include {'it' if small == 1 else 'them'}.")
    if len(usable) > settings.IDENTITY_MAX_FACES_PER_IMAGE:
        tips.append(f"This photo has many faces; the {settings.IDENTITY_MAX_FACES_PER_IMAGE} largest are placed in person folders.")
    return tips


def moderated_q(batch_path="batch"):
    """A database condition for "filed under an organization that is not personal" (a moderator can decide it); ``batch_path`` is how the model reaches its batch."""
    return Q(**{f"{batch_path}__organization__isnull": False}) & Q(**{f"{batch_path}__organization__is_personal": False})


def _person_path(decision_path):
    return decision_path[: -len("decision")] + "decided_by_person"


def person_rejected_q(*, decision_path="quality_decision__decision"):
    """The database condition for "a moderator or an administrator rejected it" (the same rule as ``_person_rejected``)."""
    return Q(**{decision_path: "rejected", _person_path(decision_path): True})


def rejected_for_owner_q(*, decision_path="quality_decision__decision", status_path="status"):
    """"Rejected" as the owner sees it: refused at upload, or rejected by a person, or (only while QUALITY_CHECKS_REJECT is on) rejected by the checks."""
    condition = Q(**{status_path: "rejected"}) | person_rejected_q(decision_path=decision_path)
    if _rejection_applies():
        condition |= Q(**{decision_path: "rejected"})
    return condition


def effective_q(wanted, *, decision_path="quality_decision__decision", batch_path="batch"):
    """The condition for "the effective verdict is ``wanted``" on a queryset of photographs (the defaults) or of anything that reaches them (change the paths).

    ``accepted`` also matches a stored ``needs_review`` that no moderator can decide; ``needs_review`` matches only one a moderator can. A "rejected" a person wrote is
    never softened into either.
    """
    person = person_rejected_q(decision_path=decision_path)
    stored = Q(**{decision_path: wanted}) if wanted != "rejected" else (Q(**{decision_path: "rejected"}) if _rejection_applies() else person)
    review = Q(**{decision_path: "needs_review"}) if _rejection_applies() else Q(**{f"{decision_path}__in": ["needs_review", "rejected"]}) & ~person
    if wanted == "accepted":
        return stored | (review & ~moderated_q(batch_path))
    if wanted == "needs_review":
        return review & moderated_q(batch_path)
    return stored
