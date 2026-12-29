"""Opt-in historical ingestion for ML; does not change the live pipeline.

All timestamps represent UTC. Air quality timestamps are the END of hourly
measurement intervals, not the time when they became available via the API.
"""
import argparse
import logging
import math
import os
import time
from datetime import date, timedelta
from pathlib import Path

import duckdb
import pandas as pd
import requests
from dotenv import load_dotenv
from transform.data_quality import mass_ug

LOG = logging.getLogger(__name__)
OPENAQ = "https://api.openaq.org/v3"
ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
WEATHER_VARS = ["temperature_2m", "relative_humidity_2m",
                "wind_speed_10m", "precipitation"]
DB_PATH = Path(__file__).resolve().parents[1] / "data" / "athens-air-health.duckdb"
POLLUTANTS = ("pm25", "pm10", "no2", "o3", "co")


def utc(value):
    """Parse an explicitly timezone-aware timestamp; never guess local time."""
    ts = pd.Timestamp(value)
    if pd.isna(ts) or ts.tzinfo is None:
        raise ValueError(f"Expected timezone-aware timestamp: {value}")
    return ts.tz_convert("UTC")


class OpenAQClient:
    def __init__(self, key, session=None):
        if not key:
            raise ValueError("Set OPENAQ_API_KEY in .env")
        self.session = session or requests.Session()
        self.headers = {"X-API-KEY": key}
        self.last_request = 0.0

    def pages(self, path, **params):
        """Paginate with a conservative request interval; fail on API errors."""
        page = 1
        limit = 1000
        while True:
            for attempt in range(3):
                time.sleep(max(0, 2.1 - (time.monotonic() - self.last_request)))
                self.last_request = time.monotonic()
                response = self.session.get(f"{OPENAQ}/{path}", headers=self.headers,
                                            params={**params, "page": page, "limit": limit},
                                            timeout=60)
                if response.status_code not in (429, 500, 502, 503, 504):
                    break
                if attempt < 2:
                    # Do not hammer the API if the quota has been exhausted.
                    try:
                        delay = float(response.headers.get("Retry-After", 60))
                    except ValueError:
                        delay = 60
                    if delay > 120:
                        response.raise_for_status()
                    time.sleep(max(2, delay))
            response.raise_for_status()
            payload = response.json()
            rows = payload["results"]
            if not isinstance(rows, list):
                raise ValueError("Invalid OpenAQ results")
            yield from rows
            actual_limit = int((payload.get("meta") or {}).get("limit") or limit)
            if not rows or len(rows) < actual_limit:
                return
            page += 1


def discover_sensors(client, pollutant):
    """Keep sensor identity, including co-located instruments."""
    for loc in client.pages("locations", coordinates="37.97,23.72", radius=20000):
        if loc.get("isMobile"):
            continue
        coords = loc.get("coordinates") or {}
        try:
            lat, lon = float(coords["latitude"]), float(coords["longitude"])
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        for sensor in client.pages(f"locations/{loc['id']}/sensors"):
            param = sensor.get("parameter") or {}
            if param.get("name") != pollutant:
                continue
            yield {"sensor_id": int(sensor["id"]), "station_id": int(loc["id"]),
                   "station_name": loc.get("name") or "Unknown",
                   "latitude": lat, "longitude": lon, "pollutant": pollutant,
                   "unit": param.get("units")}


def air_row(sensor, row, start, end):
    """Reject invalid or misaligned hours; keep coverage and original unit."""
    period = row["period"]
    begin = utc(period["datetimeFrom"]["utc"])
    ts = utc(period["datetimeTo"]["utc"])
    if ts - begin != pd.Timedelta(hours=1) or ts != ts.floor("h"):
        raise ValueError("Not a complete hourly interval")
    if not start <= ts < end:
        return None
    param = row.get("parameter") or {}
    if param.get("name", sensor["pollutant"]) != sensor["pollutant"]:
        raise ValueError("Unexpected pollutant")
    unit = param.get("units", sensor["unit"])
    value = mass_ug(row["value"], unit)
    coverage = (row.get("coverage") or {}).get("percentComplete")
    if coverage is not None:
        coverage = float(coverage)
        if not math.isfinite(coverage) or not 0 <= coverage <= 100:
            raise ValueError("Invalid coverage")
        if coverage < 75:
            raise ValueError("Insufficient hourly completeness")
    return (sensor["sensor_id"], sensor["station_id"], sensor["station_name"],
            sensor["latitude"], sensor["longitude"], sensor["pollutant"], ts,
            value, float(row["value"]), unit, coverage)


def fetch_air(client, sensor, start, end):
    batch, rejected = [], 0
    # Request preceding interval as our timestamp convention uses interval END.
    cursor = start - pd.Timedelta(hours=1)
    while cursor < end:
        stop = min(cursor + pd.Timedelta(days=30), end)
        for row in client.pages(f"sensors/{sensor['sensor_id']}/hours",
                                datetime_from=cursor.isoformat(), datetime_to=stop.isoformat()):
            try:
                item = air_row(sensor, row, start, end)
                if item is not None:
                    batch.append(item)
            except (KeyError, TypeError, ValueError, OverflowError):
                rejected += 1
        cursor = stop
    LOG.info("Sensor %s: %s accepted rows, %s rejected", sensor["sensor_id"], len(batch), rejected)
    return batch


def fetch_weather(sensor, start, end):
    """Historical reanalysis at the station's requested coordinates, UTC."""
    params = {"latitude": sensor["latitude"], "longitude": sensor["longitude"],
              "start_date": start.date().isoformat(),
              "end_date": (end - pd.Timedelta(seconds=1)).date().isoformat(),
              "hourly": ",".join(WEATHER_VARS), "timezone": "GMT", "models": "era5",
              "temperature_unit": "celsius", "wind_speed_unit": "kmh",
              "precipitation_unit": "mm"}
    response = requests.get(ARCHIVE, params=params, timeout=60)
    response.raise_for_status()
    payload = response.json()
    hourly = pd.DataFrame(payload["hourly"])
    expected = {"temperature_2m": "°C", "relative_humidity_2m": "%",
                "wind_speed_10m": "km/h", "precipitation": "mm"}
    if any(payload["hourly_units"].get(k) != v for k, v in expected.items()):
        raise ValueError("Unexpected weather units")
    if payload.get("utc_offset_seconds") != 0:
        raise ValueError("Expected UTC weather data")
    hourly["timestamp"] = pd.to_datetime(hourly["time"], utc=True, errors="coerce")
    for col in WEATHER_VARS:
        hourly[col] = pd.to_numeric(hourly[col], errors="coerce")
        hourly.loc[~hourly[col].map(math.isfinite), col] = None
    hourly.loc[~hourly["relative_humidity_2m"].between(0, 100), "relative_humidity_2m"] = None
    for col in ["wind_speed_10m", "precipitation"]:
        hourly.loc[hourly[col] < 0, col] = None
    hourly = hourly[(hourly["timestamp"] >= start) & (hourly["timestamp"] < end)]
    hourly = hourly[hourly["timestamp"] == hourly["timestamp"].dt.floor("h")]
    # Python None maps to SQL NULL (float NaN is not necessarily SQL NULL).
    def nullable(value):
        return None if pd.isna(value) else float(value)
    return [(sensor["station_id"], row.timestamp,
             *(nullable(getattr(row, col)) for col in WEATHER_VARS),
             float(payload["latitude"]), float(payload["longitude"]))
            for row in hourly.itertuples(index=False)]


def initialize_history(con):
    con.execute("""
        CREATE TABLE IF NOT EXISTS hist_air_quality (
          sensor_id BIGINT, station_id BIGINT, station_name VARCHAR,
          latitude DOUBLE, longitude DOUBLE, pollutant VARCHAR,
          timestamp_utc TIMESTAMPTZ, concentration_ug_m3 DOUBLE,
          original_value DOUBLE, original_unit VARCHAR, coverage_pct DOUBLE,
          PRIMARY KEY (sensor_id, timestamp_utc)
        );
        CREATE TABLE IF NOT EXISTS hist_weather (
          station_id BIGINT, timestamp_utc TIMESTAMPTZ, temperature_2m DOUBLE,
          relative_humidity_2m DOUBLE, wind_speed_10m DOUBLE, precipitation DOUBLE,
          grid_latitude DOUBLE, grid_longitude DOUBLE,
          PRIMARY KEY (station_id, timestamp_utc)
        );
        CREATE OR REPLACE VIEW ml_hourly_observations AS
        SELECT a.*, w.temperature_2m, w.relative_humidity_2m,
               w.wind_speed_10m, w.precipitation,
               (w.temperature_2m IS NULL OR w.relative_humidity_2m IS NULL
                OR w.wind_speed_10m IS NULL OR w.precipitation IS NULL) AS weather_missing
        FROM hist_air_quality a
        LEFT JOIN hist_weather w ON a.station_id = w.station_id
            AND a.timestamp_utc = w.timestamp_utc;
    """)


def write_rows(con, table, rows):
    """Insert a batch once; repeated identical keys do not multiply records."""
    if not rows:
        return
    placeholders = ",".join("?" for _ in rows[0])
    con.executemany(f"INSERT OR IGNORE INTO {table} VALUES ({placeholders})", rows)


def run_backfill(start, end, pollutant="pm25", max_sensors=3, db_path=DB_PATH):
    start, end = utc(start), utc(end)
    if end <= start or start != start.floor("h") or end != end.floor("h"):
        raise ValueError("Specify a nonempty whole-hour UTC interval")
    if end > pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=6):
        raise ValueError("ERA5 data are delayed; choose an end at least 6 days ago")
    if pollutant not in POLLUTANTS or max_sensors < 1:
        raise ValueError("Invalid pollutant or max_sensors")
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    client = OpenAQClient(os.getenv("OPENAQ_API_KEY"))
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    total_sensors = 0
    weather_done = set()
    with duckdb.connect(str(db_path)) as con:
        con.execute("SET TimeZone='UTC'")
        initialize_history(con)
        for sensor in discover_sensors(client, pollutant):
            rows = fetch_air(client, sensor, start, end)
            if not rows:
                continue
            if sensor["station_id"] not in weather_done:
                weather = fetch_weather(sensor, start, end)
                write_rows(con, "hist_weather", weather)
                weather_done.add(sensor["station_id"])
            write_rows(con, "hist_air_quality", rows)
            total_sensors += 1
            if total_sensors >= max_sensors:
                break
        if not total_sensors:
            raise RuntimeError("No valid historical data found; check API coverage and units")
        report = con.execute("""
            SELECT sensor_id, station_id, pollutant, COUNT(*) AS available_hours,
                   COUNT(*) FILTER (WHERE NOT weather_missing) AS matched_weather_hours,
                   MIN(timestamp_utc) AS first_hour, MAX(timestamp_utc) AS last_hour
            FROM ml_hourly_observations
            WHERE timestamp_utc >= ? AND timestamp_utc < ? AND pollutant = ?
            GROUP BY ALL ORDER BY sensor_id
        """, [start, end, pollutant]).df()
        report["requested_hours"] = int((end-start)/pd.Timedelta(hours=1))
        report["coverage_pct"] = (100 * report["available_hours"] / report["requested_hours"]).round(1)
        return report


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True, type=date.fromisoformat, help="UTC date, inclusive")
    parser.add_argument("--end", required=True, type=date.fromisoformat, help="UTC date, exclusive")
    parser.add_argument("--pollutant", default="pm25", choices=POLLUTANTS)
    parser.add_argument("--max-sensors", default=3, type=int)
    args = parser.parse_args()
    print(run_backfill(pd.Timestamp(args.start, tz="UTC"), pd.Timestamp(args.end, tz="UTC"),
                       args.pollutant, args.max_sensors).to_string(index=False))
