# BOUNDS: SPC lightning probability vs. local detector

Version 1, 2026-12-03

## Goal

Compare SPC lightning probabilities with what the home station detected.
Everything else comes after.

## In scope

**Forecast:** SPC calibrated REFS thunder probability (REFSCT) at the station
point, in its 1-hour, 4-hour and full-period products.

**Observation:** Ambient WH31L (AS3935) lightning data, 5-minute history
(all station fields are kept).

**Output:** one row per forecast cycle and window, holding:

- cycle time, window start and end (UTC), duration
- probability (0-100) at the point
- lightning observed in the window, per source: `yes`, `no detection` or `no data`

REFSCT timestamps mark the END of the window: start = end - duration.

**Archiving (first step):** save REFSCT and GREFS (4-h and 24-h tornado, hail,
wind) with `archive_refs.py`, REFSCT as far back as available
and GREFS from the 2026-09-18 18Z cycle. Whole CONUS grids are kept. GREFS is archived now but compared later.
The time-lagged GREFS (`grefs-tl-*`, an earlier-posted version of the same run)
is saved from the 2026-12-03 00Z cycle, with no backfill.

## Event definition (station owner, 2026-12-03)

A forecast event is any SPC contour above the minimum at the station point. For
lightning the minimum is 10% (probability >= 10%).

For later hazards, SPC convective outlook minimums are: tornado 2%, wind 5%,
hail 5% (not checked against the GREFS viewer contours).

Archive floor: the oldest REFSCT stores found are 2026-04-02 12Z. The publicly
listed period starts 2026-09-18 18Z.

## Scoring (station owner, 2026-12-03)

**Lightning observed:** 2 or more strikes in the forecast window within 20 km,
from the station detector. If a convective day has only one nearby strike, it also
counts when the gauge recorded rain within an hour of it (added 2026-12-03, chosen from the early one-strike days; test it on
later data). GOES GLM can be added later as a second source.

| | observed | not observed |
|---|---|---|
| forecast >= 10% | hit | false alarm |
| forecast < 10% | **miss** | correct quiet |

Only the miss was stated by the owner; the other three cells follow from it.
Assumption to confirm: "multiple" means 2 or more. A window with no data is not
scored.

## What the forecast probability means (reference)

REFSCT is calibrated thunder guidance based on the HREFCT procedure,
recalibrated for REFS (station owner, 2026-12-03).

HREFCT, from Harrison et al. 2022, *Wea. Forecasting* 37, 1103-1115,
https://doi.org/10.1175/WAF-D-22-0001.1
(read at https://dharrisonwx.com/papers/hrefct_final.pdf):

- probability of at least one **cloud-to-ground** flash within **20 km** of a
  point; truth data NLDN on the 40 km (NCEP 212) grid
- 1-h, 4-h and 24-h (convective day) windows; the 4-h value at f04 covers f00-f04
- 12Z runs, 2020-06 to 2021-05, CONUS: best CSI 0.19 at 20% (1-h), 0.28 at 30%
  (4-h), 0.43 at 40% (24-h); 1-h and 4-h reliable within 5%, 24-h under by 5-10%
  at 40% and above

These figures are HREF's, not REFS's. Our observation differs: the station
detector also senses in-cloud lightning, and an event needs 2 strikes (or the
rain rule), not one CG flash.

Read from NOMADS REFSCT GRIB2 (2026-12-03 00Z, f012), values identical to the
saved Zarr stores: 1-h and 4-h `valid_time` is the window END; full-period
`valid_time` is the window START, and it ends at the next 12Z (24 h at 12Z, less
later in the day). Full-period is scored for whole convective days only (start
12Z). Forecast day 1 is 4-27 h after the cycle, day 2 is 28-51 h.

`nearby` (station owner, 2026-12-03): no event, but 2+ strikes at any distance.
It is shown beside the counts and does not change a result.

## Starting thresholds

These come from the design conversation and may be adjusted from observations.

| Use | Threshold |
|---|---|
| Prep (awake) | first 1-hour value >= 10% |
| Wake (overnight) | 1-hour value >= 20% for 2 consecutive hours |
| All-day check | full-period >= 40% with no 1-hour value >= 20% |

## Time-sensitive: the SPC store is rolling

The station owner reports that old forecasts drop off, and gives 2026-09-18 18Z
as the start. The SPC viewer is the only archive they have found.

The viewer stops at September, but the server still serves older stores. 1-hour
REFSCT values decoded for 2026-04-07 and 2026-06-06 (12Z). REFSCT is therefore
backfilled as far as the server answers; GREFS starts at 2026-09-18 18Z. Stores before
2026-09-18 18Z are treated as pre-production (the station owner's judgement, not
confirmed): score them separately from later ones. Product arrival times (V7) are
answered only from 2026-09-18 18Z on.

## Limits

- **No detection is not proof of no lightning.** The WH31L cannot rule out a
  strike. Results measure agreement with this detector, not forecast accuracy.
- **Detector settings matter.** Record the sensitivity setting and any change.
- **Short overlap.** Detector history starts about fall 2025. Forecasts exist
  only from what the store still holds. The older backfill should add spring and
  summer cases; how many is unknown until it finishes.
- **What the probability measures is unconfirmed.** "At least one cloud-to-ground
  flash within 20 km" is inherited from the older HREF product. The detector's range is
  0-40 km and it also responds to in-cloud lightning.

## Later, not now

- Rain alongside lightning: separate "thundered but no rain" days from days with
  rain (station rain data is already saved)
- GOES GLM satellite lightning as a second observation source
- Day 1 thunderstorm outlook as context
- Wind, hail, tornado, fire weather, soil and flood
- Phone alerts, LightningCast, the full alert ladder
- Integration with simplemodelviewer

## Planned next: file catalog / journal (`data/catalog.db`, before packing)

SQLite record of every store (product, cycle, status, fetch and arrival times)
and file (name, size, hash, which tar), plus failures and absences. Built from
what is on disk, with no requests to SPC. Packing below depends on it.

## GLM backfill (started 2026-12-03)

`glm_backfill.py` saves CONUS flashes for whole convective days since
2026-04-02: first days with a nearby detector strike, then days with REFSCT
>= 10% and no strike. A check and audit tool only; scoring is unchanged.

## Planned: performance diagram (after the backfill)

Add to the summary: detection rate against 1 - false alarm ratio, one curve
each for the 1-hour and 4-hour products, points at 5, 10, 20, 30, 40 and 50%,
with CSI and bias lines. Pre-production and public periods kept separate.

## Grid scores (built 2026-12-03)

`grid_scores.py` scores REFSCT 1-h and 4-h over the whole grid against GLM and
writes `GRID.md`. It checks the product; station scores are unaffected.

**Bad or empty source files** (user, 2026-12-03): skip cleanly, note it in the
log and move on. Pre-production data is bonus information.

**All days** (user, 2026-12-04): `glm_backfill.py --all` also fetches every other
day since 2025-11-20, after the days below, as a CONUS record.

**Which days get GLM** (user, 2026-12-03): days with a recorded strike, or
where SPC showed >= 10% at the station in any window at any lead. SPC files are
kept for every day, whatever the probability. From 2025-11-20 (first detector value);
HREF thunder at or above 10% also counts (added
2026-12-03), so the two products are sampled alike, including before REFSCT
starts (2026-04-02).

**Reminder, when the >= 10% GLM days (priority 2) are complete:** re-run
`grid_scores.py` and re-check "4-hour over 50% reads about 5 points low"
(2026-12-03, a few lightning-chosen days, against GLM). The 1-hour product read
about 20 points low there.

## Day notes (built 2026-12-03, going forward)

`note.sh` (Termux, nano) saves a block per sitting; `import_notes.py FILE` reads
it into `data/notes.jsonl`:

    ## 2026-12-04 03:00 -0600 | storm day 2026-12-03
    d1: free text

- The header is when it was written. Storm day is 12Z to 12Z, so a note before
  12Z belongs to the day still running; the note screen says which.
- Lead: `d1` the storm day, `d3` two days later, `d-1` the day before; `d0` is
  not accepted.
- Append-only; re-importing skips lines already stored; lines that do not parse
  are kept and listed. Import time is recorded.
- Files arrive by being put in `notes_inbox/` (ignored by git) or pasted in
  chat; `python3 import_notes.py` reads the folder.
- `coverage.csv` column `notes`: 1 if a note is about that day.
- Not built: attachments, a separate time for
  when something happened, time source (clock / estimate / radar).

## Packing (built 2026-12-04, REFS only)

`archive_refs.py` packs each run into `data/refs/YYYY/MM/DD/run_HH.tar` once all
its stores are complete and 36 h settled; folders are removed only after every
file reads back identical. `stores.py` reads both forms. Runs saved before this
stay folders until `python3 stores.py --pack`. HREF is not packed.

## Original packing plan (one tar per day; replaced by per run)

Reason: on 2026-12-03, files under 4 KB held 8.9 MB of data but used 48.7 MB of
disk (about 5.5x).

1. One uncompressed tar per finished cycle day, file bytes unchanged.
2. Verify every member against its original (hash) before removing anything.
3. Teach `archive_refs.py`, `pair.py`, `coverage.py` and `progress.py` to read
   packed days, so the downloader does not fetch them again.
4. Do this with no download running, before the repo move.

## Planned: move into StationComparisonScripts

As a subfolder, after the backfill finishes. Steps:

1. Read settings from the repo `.env` or the environment, not `hyperlocal/.env`.
2. Keep `data/station.db` at first; consider merging with `weather_archive.db` and
   `weather_common.py` later.
3. Move the folder with no download running, then update the cron entries.
4. Write a short README: purpose and limits.
5. Keep `.gitignore` with it; leave the chat export outside the repo.
6. Check what would be committed before committing.

## Open

1. What is the oldest available cycle, and does the model version change in it?
2. Answered: `data/station.db`. Table `obs` is the Ambient download (from
   2026-06-15); `obs_hyperlocal` holds older rows (from 2025-01-23, lightning
   from 2025-11-20) under different field names.
3. REFSCT's radius and lightning type are not in its GRIB2 metadata (checked
   2026-12-03: template 4.9, thunderstorm probability, no radius or CG field).
   They rest on the HREFCT paper and the REFS recalibration statement.
   Decision (station owner, 2026-12-03): keep 20 km until obvious differences
   appear. It could be tested by reliability at several radii (GLM or NLDN).
4. Which machine runs the recurring copy?
