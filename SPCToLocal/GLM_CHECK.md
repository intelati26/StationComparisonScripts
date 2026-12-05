# Sketch: GLM check for suspect detector days

Status: built as `glm_check.py`, first run 2026-12-03 (1-2 strike days; control
passed). Only CONUS flashes are kept, in `data/glm/conus/`.

## Question

On a convective day (12Z-12Z) where the detector counted fewer than 2 strikes
within 20 km, did the satellite see lightning there at the same time?

It labels detections. It does not change the 2-strike scoring rule.

## Cases

- Default: days with 1 or 2 strikes within 20 km. Days with 0
  have no detection to check; that would be a separate missed-strike audit.
- Option `--max-strikes` / `--dry` to also check dry days with more strikes.
- Option `--day YYYY-MM-DD` for days remembered as clear or hazy.
- **Control (run first):** a few 5-minute rows from the day with the most strikes on record. If these
  do not come back confirmed, the method is wrong.

## Data

- `s3://noaa-goes19/GLM-L2-LCFA/YYYY/DDD/HH/`, public, no account.
- One file per 20 s; one measured hour was 180 files, 72.7 MB.
- Whole-disk files, so the station location is never sent.

## Window

A detection is only known to lie inside its 5-minute row. Take the row's start
minus 2 min to its end plus 2 min: about 27 files, about 11 MB per detection.
A handful of days is on the order of 100 MB.

Rows after 2026-06-15 also carry `lightning_time` (last strike), which could
narrow the window.

## Method

1. Find detector rows to check (reuse `pair.strikes()`).
2. List and download only the files in each window to `data/glm/` (cached).
3. Read `flash_lat`, `flash_lon`, `flash_time_offset_of_first_event`,
   `flash_quality_flag`. `ncdump` is installed; `h5py` and `netCDF4` are not.
   Apply the files' scale and offset attributes to packed values.
4. Compute each flash's distance to the station (not written to any output).
5. Label the detection:

| label | meaning |
|---|---|
| `confirmed` | a GLM flash within 20 km in the window |
| `nearby` | none within 20 km, but one within 40 km |
| `unsupported` | no flash within 40 km |
| `no data` | files missing for part of the window |

6. Append to `data/glm_check.csv`: day, row time, detector count and miles,
   nearest flash km, flash counts within 20 and 40 km, files read / expected,
   satellite, script version. Finished rows are skipped on re-run.

## Limits

- GLM misses some flashes, especially small ones, so `unsupported` means
  "not corroborated", not "proven false".
- GLM location error is several km: treat distances near 20 km as borderline.
- GLM includes in-cloud flashes, as the detector does.
- Add a haze/humidity/temperature column from the station to look for a pattern
  among unsupported detections.

## Rough use

    python3 glm_check.py --control
    python3 glm_check.py
    python3 glm_check.py --day YYYY-MM-DD
