# SPCToLocal

Compares SPC HREF and REFS lightning probabilities with what a home station's
lightning detector (Ambient WH31L) recorded, and checks the same forecasts over
CONUS against GOES GLM satellite flashes.

## Limits

- No detection is not proof of no lightning: station results measure agreement
  with one detector.
- GLM includes in-cloud flashes.
- Linux only (uses `fcntl`).

## Needs

Python 3 with `numpy` and `Pillow`; `libblosc`; ecCodes command-line tools;
`ncdump` (netCDF).

## Settings

Read from `../hyperlocal/.env`: `AMBIENT_API_KEY`, `AMBIENT_APP_KEY`,
`AMBIENT_STATION_MAC`, `WEATHER_LAT`, `WEATHER_LON`. Never commit that file.
Everything downloaded goes in `data/` here, which git ignores.

## Main scripts

- `fetch_ambient.py` - station history
- `archive_refs.py`, `archive_href.py` - save SPC forecasts (keep the request rate low)
- `glm_backfill.py` - GLM flashes
- `pair.py`, `bins.py` - station comparison
- `grid_scores.py` - REFS against GLM over the grid
- `coverage.py` - what has been saved
- `python3 -m unittest` - offline tests

Rules and decisions are in [BOUNDS.md](BOUNDS.md).
