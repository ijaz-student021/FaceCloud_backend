# Feature 15: Face Detection and Validation

## Status

Complete OpenCV baseline with a feature-flagged full-resolution per-face metrics
contract. A future commercially reviewed landmark detector can replace the
baseline through the detector adapter without changing the API contract.

## Workflow and decisions

Every successfully preprocessed image is automatically checked with the bundled
OpenCV frontal-face detector. The original is never changed and results are
stored idempotently in PostgreSQL.

- `accepted`: one face big and clear enough to recognise (anywhere in the frame that is not cut by an edge), or **a group photograph of any number of people when at least one
  face is big and clear enough to recognise**. "Recognise" is the person-folder rule (`identities.services.face_grouping_check`): big enough to enhance (160 px, or 6 % / 1.2 % of
  the frame), or at least `IDENTITY_MIN_FACE_EDGE_PIXELS` (48) on its shorter side with detector confidence at least `IDENTITY_SMALL_FACE_MIN_CONFIDENCE` (0.80). A single face under
  the enhancement bar is accepted with the tip "a closer shot gives better results" (since 2026-12-02; it used to need a manual look).
  Faces too small to group (under `IDENTITY_MIN_FACE_EDGE_PIXELS`, or small and not clear enough) are skipped, and the message says how many.
- `rejected`: no longer used for faces. Rejection is for photographs that are unusable as images (the quality check: almost black, blown out, tiny).
- `needs_review`: no face found; a single face too small to recognise (`face_too_small`; the photograph is kept); a single face cut off by or within 1% of
  an edge (`face_off_center`); a group photograph where no face is big enough (`group_face_too_small`). In a personal workspace nobody can review, so these show as accepted with
  tips (`docs/FRONTEND_API_GUIDE.md`, section 3); in an organization a moderator decides.
- `failed`: validation could not complete safely.

Results contain face count, detector score and its confidence type, bounding
boxes, area ratios, decision, machine-readable reason, explanation, detector
version, coordinate provenance, and duration. Reasons include
`no_face_detected`, `face_too_small`, `face_off_center`,
`group_face_too_small`, `large_group_detected` (no longer produced; old rows keep it) and `detector_failed`.

Group photographs of any size are supported. Person folders take the 20 largest usable faces of a photograph (`IDENTITY_MAX_FACES_PER_IMAGE`); the others are
recorded as skipped in the analysis evidence, and the photograph is still accepted and enhanced.

## API integration

- `POST /api/validation/images/{image_id}/` runs validation.
- `GET /api/validation/images/{image_id}/` retrieves it.
- My Images includes `face_validation` and accepts `accepted` and `needs_review` filters.
- Dashboard totals and activity use persisted validation decisions.

Every query is owner-scoped. Another user's result returns HTTP 404.

## Full-resolution per-face metrics

`PER_FACE_METRICS_ENABLED` controls the new metrics contract and defaults to
`False` for a controlled rollout. When enabled, detection still runs on the
standardized image, but every box is mapped onto the EXIF-oriented,
full-resolution original. The result records the source and target dimensions,
independent X/Y scale factors, mapping method, and both standardized and
full-resolution boxes.

Each successfully mapped full-resolution face crop records:

- Laplacian-variance blur score
- Mean luminance
- Highlight-clipping percentage
- Crop width and height
- Whether the face touches an image boundary
- Full-resolution landmarks when supplied by the detector
- Landmark confidence when supplied by the detector
- An explicit pose/occlusion availability state

If the original cannot be decoded, validation continues safely and stores an
auditable `unavailable` metrics state. It does not fabricate measurements.

## Detector confidence limitation

The bundled Haar detector does not provide calibrated probability. Its
`detectMultiScale3` level weight is bounded into a legacy internal score and is
labelled `internal_heuristic_not_probability`. It must not be displayed as a
percentage or used as a probability. GFPGAN gating remains disabled until a
commercially reviewed landmark detector and empirically validated score
threshold are available.

## Future detector adapter

The validation service consumes detector-neutral boxes, scores, landmarks,
landmark scores, detector version, and confidence provenance. The current Haar
adapter supplies no landmarks, so pose and occlusion are recorded as unavailable
rather than estimated from an invented heuristic.

`IDENTITY_EMBEDDING_ENABLED`, `GFPGAN_ENABLED`, and `GFPGAN_QUEUE_ENABLED`
remain disabled. No embedding or GFPGAN dependency is introduced by this
checkpoint.

## Accuracy, fairness, and verification

Validation uses facial geometry, not skin tone, ethnicity, gender, or identity.
Before production, benchmark it across lighting, skin tones, camera quality,
poses, age groups, and accessibility cases using consented data.

Automated tests cover portrait acceptance, 3–5-person group acceptance, review
decisions, backward-compatible disabled flags, coordinate mapping,
full-resolution crop measurements, landmark mapping, boundary detection,
unavailable-source fallback, persistence, and cross-user privacy.
