# Small faces in person folders (2026-12-02)

## The problem on the live server

A personal account uploaded a full-length photo and a group photo. Neither got a person folder; only a head-and-shoulders portrait did. The live face check recorded these faces, in the standardised photograph:

| Photo | Faces | Size | Share of the frame | Detector confidence |
|---|---|---|---|---|
| Full-length photo (1086 x 1448) | 1 | 124 x 166 px | 1.31 % | 0.919 |
| Group photo (1095 x 1216) | 9 | from 85 x 110 down to 36 x 51 px | 0.70 % to 0.14 % | 0.885 to 0.940 |

Grouping used the bar for "big enough to enhance". A face had to be at least 160 px on its shorter side (`FACE_MIN_EDGE_PIXELS`), or fill at least 6 % of the frame (1.2 % in a group photo). Every one of these faces failed, so each was recorded as `face_too_small` and grouped nowhere.

## What was measured

The aim was to find how small a face can be and still be recognised correctly. Setup:

- **Data:** the local database copy, read-only. Production detector (YuNet), production embedding (SFace `sface_2021dec_v1`) and production decision rule (`decide_group`).
- **Thresholds:** SFace's own limits, match 0.45, new folder below 0.36, margin 0.06. The 0.82 / 0.68 settings are only fallbacks for a provider without limits.
- **Faces:** 22 test faces of 5 people, one per distinct shot, all with a source face of at least 200 px.
- **Comparisons:** each face against its own person's average face (that shot left out), and against 28 other people's average faces. That is 588 different-person comparisons per size.
- **Shrinking:** each photo was shrunk so the face measured 160, 128, 124, 96, 85, 80, 66, 64, 56, 48, 44, 40, 36 or 32 px.
- **Two modes:**
  - **Plain:** the shrunk photo on its own.
  - **Phone:** the shrunk photo inside a 12 MP frame, as a phone photo is detected.

| Face edge | Same person auto-joined (phone mode) | Different person ≥ 0.36 / ≥ 0.45 | Wrong joins | Detector confidence, main set (min / median, phone mode) |
|---|---|---|---|---|
| full | 90.9 % (20 of 22) | 0.2 % / 0 % | 0 | 0.92 / 0.95 (no phone mode) |
| 124 | 95.2 % | 0.2 % / 0 % | 0 | 0.91 / 0.93 |
| 85 | 95.2 % | 0 % / 0 % | 0 | 0.90 / 0.92 |
| 56 | 95.2 % | 0.2 % / 0 % | 0 | 0.89 / 0.90 |
| 48 | 95.2 % | 0.2 % / 0 % | 0 | 0.84 / 0.90 |
| 40 | 95.2 % | 0.2 % / 0 % | 0 | 0.81 / 0.89 |
| 36 | 95.2 % | 0.9 % / **0.2 %** (max 0.471) | 0 | 0.79 / 0.88 |
| 32 | 95.0 %, and 1 face no longer found | 0.5 % / 0 % | 0 | 0.70 / 0.87 |

Notes on the table:

- **Misses:** the same-person misses at every size are one person whose two shots score only 0.28 to 0.29 against each other even at full resolution.
- **36 px:** this is the first size where a different person crosses the match line. That face went to review rather than a wrong join only because the right folder scored higher.
- **Plain mode:** nothing degraded at all, even at 32 px.

## Decision

- **`IDENTITY_MIN_FACE_EDGE_PIXELS = 48`**
  - The measured edge is 40 px; 48 px adds a margin for real blur, noise and pose.
  - With 48 px the live full-length face (124 px) and 6 of the 9 group-photo faces are grouped. The three smallest (36 to 47 px) are not.
- **`IDENTITY_SMALL_FACE_MIN_CONFIDENCE = 0.80`**
  - This is stricter than the general floor (`YUNET_SCORE_THRESHOLD`, 0.75 on the live server), so a small, unsure detection on food or an object still opens no folder.
  - At 48 px good faces scored at least 0.84, and every live face above was at least 0.885.
- **Enhancement is unchanged.** The face check's own decision, and its "a closer shot gives better results" tip, still use the 160 px / 6 % / 1.2 % bar.

## Caveats

- **Circular labels.** The person labels come from the system's own folders, so same-person scores are optimistic. The folders were merged into people by clustering.
- **Small sample.** 22 faces, 14 of them one person. Zero wrong joins in about 21 faces per size bounds the rate only below about 14 % (95 %).
- **Clean simulation.** The faces are cleanly shrunk, mostly frontal, well-lit portraits. Real distant faces are blurrier and more turned, so real results at small sizes are likely somewhat worse.
- **Pictures of people count as people.** A framed portrait on a wall is a face to the detector and can get its own folder. The owner can hide or delete such a folder.

## Existing photographs

`python manage.py group_small_faces [--owner ID] [--apply]` analyses again, in upload order, every photograph where the new rule groups more faces than before and none of its faces is in a folder yet. It is a dry run without `--apply`. A photograph that already has a face in a folder is listed and left alone.
