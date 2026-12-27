# StationComparisonScripts
Set of scripts to compare a personal weather station to observations/other stations

## Contents

### Core Comparison Scripts
- `BarMatrix.py` — Temperature×Humidity matrix with marginal bars and density contours
- `bymonth.py` — Unified monthly weather calendar with calendar and visual formats
- `bymonth_viz.py` — Compact monthly calendar with integrated mini-charts, sparklines, and day-level summaries (standalone visual format)
- `consecutive_days.py` — Detect consecutive days of high/low temperature/rain
- `diurnal.py` — High-resolution daily profile extraction from ~1min-level data
- `plotter.py` — Interactive visualization of station comparisons and model forecasts

### Data Collection Scripts
- `collect_models.py` — Fetch fast-turnaround model tiers (HRRR/RRFS) only
- `collect_stations.py` — Fetch NWS station obs (KSGF, KBBG) and Ambient Weather obs
- `collect_urma.py` — Gold-standard URMA/RTMA sweep with deep backfill and anomaly repair

### Forecasting
- `hyperlocal/coldpool.py` — Valley cold-air-pool low-temperature prediction, fitted to the database (see `hyperlocal/README.md`)

### Forecast Verification
- `forecast_verify.py` — Archives Wunderground (The Weather Company), NWS point, OpenWeather and NBM forecasts as issued and scores them against airport ASOS observations (see "Forecast comparison" below)
- `mrms_map.py` — Radar-estimated rainfall (NOAA MRMS) between any two dates: a map drawn by IEM, and totals at airports (see "Rainfall maps" below)

### Shared Library
- `weather_common.py` — Common utilities for database operations, data fetching, and parsing

## Settings

Put these in a local `.env` file (never committed) or the environment:

- `AMBIENT_API_KEY`, `AMBIENT_APP_KEY`, `AMBIENT_STATION_MAC` - the Ambient Weather API credentials and the station's MAC
- `AMBIENT_STATION_ID` - the id the station goes by in the database's `station_obs` and `clearsky_calibration` tables, and in `--station` (default `AMBIENT`; `station_ids.py`). A database whose rows carry another id keeps working when that id is set here.
- `WEATHER_LAT`, `WEATHER_LON`, `WEATHER_DB_PATH` - location and database file (default `weather_archive.db`)

## Use

### Quick Start
```bash
# View this month (current month) - detailed calendar table
python bymonth.py --calendar

# View specific month - compact visual calendar  
python bymonth.py --viz 2026-08

# Quick comparison matrix
python BarMatrix.py --station AMBIENT

# Both formats side-by-side (HTML only)
python bymonth.py --both

# Inspect database structure
python bymonth.py --inspect

# View interactive plots
python plotter.py
```


### Data Collection
```bash
# Fetch latest station observations (last 48h)
python collect_stations.py --station KSGF,KBBG

# Fetch model forecasts (last 48h)
python collect_models.py

# Gold-standard URMA/RTMA data (last 48h)
python collect_urma.py

# Re-download any data
python collect_stations.py --station KSGF --force
python collect_models.py --force
python collect_urma.py --force
```

### Web API downloads (optional)
Inside each tier the point value is tried from a web API before the GRIB download; when the API has nothing for the hour, fails, or is out of quota, the GRIB download runs as before. The tiers and their order are unchanged.
- `urma`, `rtma` — NOAA's own AWS file first (`noaa`), only the part that is needed: the header of each of the four maps (temperature, two wind parts, cloud) and 256 squares of one row, 3 to 5 KB an hour. No key, GDAL or eccodes. The request covers about 400 miles, so it does not tell where the station is. Hours without an index file (most URMA before 2025) are read too, by going from map to map. Three failed hours in a row turn it off for the run. For a long backfill use `--backfill-reverse --parallel 4`; the ordinary run ignores `--parallel`.
- `urma`, `rtma` — [dynamical.org's point API](https://dynamical.org/api/) next (no key, no account). The point goes as a grid cell index worked out locally (the NDFD Lambert grid), so no coordinates are sent and the cell is the same one the AWS read uses; one request fetches the cell's whole UTC day (temperature, 10 m wind, cloud; 72 of the roughly 120 variable-hours its read budget allows), cached for the run, at least 1.5 s between requests (`DYNAMICAL_MIN_GAP`), `Retry-After` honoured once, GRIB on anything else. Same values as the AWS file. `DYNAMICAL_HOME=off` keeps the home station off it (its cell index is a 2.5 km location).
- `urma`, `rtma` — [GribStream](https://gribstream.com) (`GRIBSTREAM_TOKEN`; 4 credits per hour, free plan 1200 a day). Same values as the GRIB files.
- `hrrr_fNN`, `rrfs_fNN` — [Open-Meteo](https://open-meteo.com) (no key); its newest run for that hour. Set `WEATHER_ELEVATION_FT` so it does not adjust temperature to its own terrain height.
- The APIs give no 3x3 stencil spread (`temp_sd`) or precipitation; those stay empty on API rows.
- `WEATHER_API_DOWNLOADS=off` disables it, or `noaa` / `dynamical` / `gribstream` / `openmeteo` / `gribfast` picks some. GribStream, Open-Meteo and dynamical.org receive a station's latitude and longitude, except the home station's (only the local AWS read gets that).
- `urma`, `rtma` also have `gribfast`: the AWS file read by byte range (the index, then the four messages, about 6 MB each) with GDAL's `gdallocationinfo`, no key and no eccodes, tried when GribStream has nothing or its credits are out. It needs GDAL's command line tools; without them it is skipped. `api_download.grib_points()` reads several stations from one download (46 stations took the same time as one).
- `GRIBSTREAM_DAILY_CREDITS` (default 1200) is counted in `.gribstream_credits.json`, so separate runs add up; the free plan covers 300 URMA hours a day, and a long backfill is mostly read from the AWS files.
- Open-Meteo is built from model forecasts stitched together ("its newest run for that hour"), good for winds aloft but not the same thing as the HRRR analysis (f00), and its own notes say it is not meant for long series.

### Collection notes
- Ambient: the API answers an empty page for an `endDate` inside an outage in the station's record (a power or network outage). `fetch_ambient_station` retries the page, then steps a day back and continues (`AMBIENT_MAX_GAP_DAYS`, 30 empty days in a row end the history), so one outage no longer ends a deep backfill.
- Wunderground: HTTP 401 "API key is throttled" is the daily call limit. `collect_wunderground.py` stops cleanly (exit code 3) with what it saved kept; run it again after the reset. A 204 (the station sent nothing that day) is not an error; 429/5xx are retried.

### Forecast comparison
Is Wunderground's forecast better than the NWS point forecast? `forecast_verify.py` saves both as issued, twice a day, and scores highs, overnight lows and precipitation (yes/no) by days ahead. It needs Python 3.9+, `requests` (and `numpy` to score; on Termux and Windows also `tzdata`) and `WUNDERGROUND_API_KEY`; not the `AMBIENT_*` settings.

```bash
python forecast_verify.py collect --station KJLN              # the station is the truth and the forecast point
python forecast_verify.py collect --station KJLN,KSGF,KDEN    # several cities, same run
python forecast_verify.py status
python forecast_verify.py score --station KJLN                # --issue am|pm, --by-station, --csv pairs.csv
```

Crontab, in Central time. Before 6 AM and before 6 PM standard time, so that the day's (or night's) windows are still ahead:
```
40 5  * * * cd /path/to/StationComparisonScripts && python forecast_verify.py collect --station KJLN,KSGF >> forecast_verify.log 2>&1
10 17 * * * cd /path/to/StationComparisonScripts && python forecast_verify.py collect --station KJLN,KSGF >> forecast_verify.log 2>&1
```

- Stability: `stability --station KJLN --png stability.png` measures how much each source's forecast for one date jumps around from run to run (Flip-Flop Index, mean and biggest change, and how much of the movement helped), on the same runs for every source. It needs no observations, only four runs before a date arrives. Read it next to the accuracy: a forecast that never changes is perfectly stable.
- Everything is kept as received, compressed: Wunderground's whole answer, the NWS forecast and its gridpoint data (wind, gusts, sky, rain, snow, ice and more), the station's part of the NBM bulletins, the METARs and the climate reports. `rebuild` works out the forecasts and observed values again from those, without the network, after a parser is fixed. `status` shows the size.
- Board: `board --station KJLN` draws `2026-12-27_1630_board_KJLN.png` (the date and time it was drawn, so none is overwritten; `--out` for a name of your own): a sheet with, on the left, each source's forecast for the last days and how far off it was (its final forecast, the last before that day or night began; `--ahead N` for the one made N days before), in the middle today so far, on the right each source's newest forecast with its change since the run before. It fetches the newest observations each time (`--offline` does not), so it can be run as often as you like between the two collections.
- PNGs (`forecast_plot.py`, needs `matplotlib`): `plot --station KJLN` draws a column a day with the sources side by side: their final forecasts against the observation on past days, their newest forecasts on the days to come; `score --png scores.png` draws the scores. `plot --google` adds Google's forecast (`GOOGLE_WEATHER_API_KEY`), fetched on the spot and not saved, because its terms allow daily forecasts to be kept for 24 hours only.
- Reach: Wunderground 5 days (`--wu-days 7` or `10` if the key allows it), NWS 7 to 7.5 days, NBM about 10. The NBM is automated guidance, not an official NWS forecast. Days 8-10 are pooled.
- One Wunderground call per station and run.
- OpenWeather (optional): with `OPENWEATHER_API_KEY` set, `collect` also saves OpenWeather's forecast (data from [OpenWeather](https://openweathermap.org/), ODbL). It needs their One Call subscription, which asks for a card: the first 1,000 calls a day are free, but the default cap is 2,000, so set it to 1,000. Four calls per station and run. Highs reach about 9 days ahead; overnight lows and rain only the next night or two, because its daily low is midnight to midnight and only its 48 hourly values fit the overnight window.
- Forecasts cannot be backfilled: a missed run is lost. Observations can, for about 6 days.
- No verdict before 30 dates. More cities steady the averages, but the same day in nearby cities is not independent evidence, so far-apart ones add more. The interval counts dates, not cases.
- Stations: ASOS sites in the contiguous US. Those with an NWS climate report (KJLN and most larger airports) lose the fewest observations.
- The method is at the top of the script.

### Rainfall maps
```bash
python mrms_map.py --from 2026-07-01 --to 2026-08-31 --range 0 5                  # both days included; Springfield's area
python mrms_map.py --from 2026-07-01 --to 2026-08-31 --show departure             # or percent (of average)
python mrms_map.py --from 2026-07-01 --station KJLN,KSGF                          # through yesterday, with airport totals
python mrms_map.py --from 2026-07-01 --station KJLN --gauge --daily --no-map      # your own gauge beside them, day by day
python mrms_map.py --from 2026-07-01 --state MO                                   # or --county MOC097, --wfo TSA
```
Needs only `requests`. Drawn by [IEM's Autoplot 84](https://mesonet.agron.iastate.edu/plotting/auto/?q=84) from MRMS (since 2001), PRISM or Stage IV (`--source`). The airport totals are for a grid cell of about 8 miles, coarser than the map. `--gauge` reads your Ambient station's daily rain from the database (`WEATHER_DB_PATH`, `AMBIENT_STATION_ID`) and compares only the days it covers; the gauge is at home and the others at the airport, so single storms can differ a lot.

### Advanced Usage
```bash
# Use a different database file
python bymonth.py --db "/path/to/weather_archive.db"

# Inspect database structure
python bymonth.py --inspect

# Export monthly summary in text format
python bymonth.py 2026-08 --format text --out aug.txt

# View interactive plots
python plotter.py
```

## bymonth.py Usage

### Basic Calendar Views
- `python bymonth.py --calendar` - Current month calendar format (default)
- `python bymonth.py --viz` - Current month visual calendar format
- `python bymonth.py --both` - Both formats side-by-side (HTML only)
- `python bymonth.py --calendar 2026-08` - Specific month calendar format
- `python bymonth.py --viz 2026-08` - Specific month visual calendar format
- `python bymonth.py --both 2026-08` - Both formats for specific month (HTML only)

### Station Selection
- `--station AMBIENT,KBBG` - Restrict to specific stations (comma-separated)
- `--dewpoint-c AMBIENT` - Convert dewpoint from °C to °F for specific station

### Output Options
- `--format html` - HTML output (default)
- `--format text` - Text output
- `--out filename` - Custom output filename
- `--open` - Open HTML in browser

### Database & Advanced
- `--db path/to/db.sqlite` - Specify custom database file
- `--inspect` - Dump database structure and sample data
- `--tz America/Chicago` - Set timezone for day boundaries
- `--first-weekday {sun|mon}` - Start week on Sunday or Monday
- `--title "My Weather Summary"` - Custom title for output

## Options

The scripts support several common command-line options:

### Time Range Options
- `--days N` — Lookback window in days (default: varies by script)
- `--hours N` — Lookback window in hours (overrides --days)
- `--start-date YYYY-MM-DD` — Start date (inclusive)
- `--end-date YYYY-MM-DD` — End date (inclusive)

### Station Options
- `--station ID` — Station identifier (e.g., "AMBIENT", "KSGF", "KBBG")
- Can accept comma-separated list for multiple stations

### Output Options
- `--format {html,text}` — Output format (bymonth.py, bymonth_viz.py)
- `--output FILE` or `-o FILE` — Output file path
- `--open` — Open HTML output in browser (where supported)

### Database Options
- `--db PATH` — Path to SQLite database (default: weather_archive.db)

### Model-Specific Options
- `--enable-rrfs` — Include RRFS in model fetch (collect_models.py)
- `--hrrr-max-lead N` — Maximum HRRR forecast lead hours (collect_models.py)

### Maintenance Options
- `--vacuum` — Reclaim disk space from overwritten rows (collect_urma.py)
- `--backup` — Snapshot and gzip the database (collect_urma.py)
- `--inspect` — Dump table/device/sample row and exit
