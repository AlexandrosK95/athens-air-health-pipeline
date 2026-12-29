import unittest
from unittest.mock import patch, Mock

import duckdb
import pandas as pd

from ingestion.historical_backfill import (
    air_row, initialize_history, write_rows, fetch_weather, OpenAQClient,
)
from transform.data_quality import mass_ug
from transform.exposure_scoring import haversine_distance, score_locations
from transform.transforms import classify_aqi

START = pd.Timestamp("2026-10-01", tz="UTC")
END = START + pd.Timedelta(days=1)
SENSOR = dict(sensor_id=5, station_id=2, station_name="Test", latitude=37.97,
              longitude=23.72, pollutant="pm25", unit="µg/m³")
ROW = dict(value=20, period={"datetimeFrom": {"utc": "2026-10-01T00:00:00Z"},
                            "datetimeTo": {"utc": "2026-10-01T01:00:00Z"}},
           coverage={"percentComplete": 100})


class PhaseOneTests(unittest.TestCase):
    def test_units_and_invalid_values(self):
        self.assertAlmostEqual(mass_ug(0.02, "mg/m³"), 20)
        for value, unit in [(-1, "µg/m³"), (float("nan"), "µg/m³"), (1, "ppm")]:
            with self.assertRaises(ValueError):
                mass_ug(value, unit)
        self.assertEqual(classify_aqi("pm25", 0.02, "mg/m³"), "moderate")
        self.assertEqual(classify_aqi("pm25", 10, "ppm"), "unknown")
        self.assertEqual(classify_aqi("co", 4000, "µg/m³"), "good")

    def test_air_hour_bounds_and_coverage(self):
        row = air_row(SENSOR, ROW, START, END)
        self.assertEqual(row[6], START + pd.Timedelta(hours=1))
        self.assertIsNone(air_row(SENSOR, ROW, START, START + pd.Timedelta(hours=1)))
        with self.assertRaises(ValueError):
            air_row(SENSOR, {**ROW, "coverage": {"percentComplete": 50}}, START, END)

    def test_duckdb_idempotence_and_exact_timestamp_join(self):
        air = air_row(SENSOR, ROW, START, END)
        with duckdb.connect(":memory:") as con:
            initialize_history(con)
            write_rows(con, "hist_air_quality", [air, air])
            write_rows(con, "hist_weather", [(2, START, 22, 50, 5, 0, 37.9, 23.7)])
            self.assertEqual(con.execute("SELECT COUNT(*) FROM hist_air_quality").fetchone()[0], 1)
            self.assertTrue(con.execute("SELECT weather_missing FROM ml_hourly_observations").fetchone()[0])
            write_rows(con, "hist_weather", [(2, air[6], 23, 45, 5, 0, 37.9, 23.7)])
            self.assertEqual(con.execute("SELECT temperature_2m, weather_missing FROM ml_hourly_observations").fetchone(), (23.0, False))

    def test_weather_utc_and_validation(self):
        response = Mock()
        response.json.return_value = {
            "latitude": 38, "longitude": 23.75, "utc_offset_seconds": 0,
            "hourly_units": {"temperature_2m": "°C", "relative_humidity_2m": "%",
                             "wind_speed_10m": "km/h", "precipitation": "mm"},
            "hourly": {"time": ["2026-10-01T00:00", "2026-10-01T01:00"],
                       "temperature_2m": [21, 22], "relative_humidity_2m": [101, 70],
                       "wind_speed_10m": [-2, 5], "precipitation": [0, 1]}
        }
        with patch("ingestion.historical_backfill.requests.get", return_value=response):
            rows = fetch_weather(SENSOR, START, END)
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[0][3])
        self.assertIsNone(rows[0][4])
        with duckdb.connect(":memory:") as con:
            initialize_history(con)
            write_rows(con, "hist_weather", rows)
            self.assertTrue(con.execute("SELECT relative_humidity_2m IS NULL FROM hist_weather ORDER BY timestamp_utc LIMIT 1").fetchone()[0])
        self.assertEqual(rows[1][1], START + pd.Timedelta(hours=1))

    def test_pagination(self):
        session = Mock()
        first, second = Mock(), Mock()
        first.status_code = second.status_code = 200
        first.json.return_value = {"results": list(range(1000))}
        second.json.return_value = {"results": [1000]}
        session.get.side_effect = [first, second]
        with patch("ingestion.historical_backfill.time.sleep"):
            self.assertEqual(list(OpenAQClient("test", session).pages("locations")), list(range(1001)))
        self.assertEqual(session.get.call_args_list[1].kwargs["params"]["page"], 2)

    def test_haversine_and_time_aware_fallback(self):
        self.assertAlmostEqual(haversine_distance(0, 0, 0, 1), 111.195, places=2)
        self.assertAlmostEqual(haversine_distance(37.97, 23.72, 37.97, 23.72), 0)
        locations = pd.DataFrame([dict(driver_id=1, stop_num=1, latitude=37.97,
                                       longitude=23.72, timestamp=START.isoformat())])
        rows = [
            (1, 37.97, 23.72, "pm25", 20, "µg/m³", START),
            (1, 37.97, 23.72, "pm25", 99, "µg/m³", START + pd.Timedelta(hours=1)),
            (1, 37.97, 23.72, "pm25", 90, "µg/m³", START - pd.Timedelta(hours=4)),
            (2, 38.10, 23.72, "pm10", 35, "µg/m³", START),
        ]
        aq = pd.DataFrame(rows, columns=["station_id", "latitude", "longitude",
                                        "pollutant", "value", "unit", "timestamp"])
        result = score_locations(locations, aq).set_index("pollutant")
        self.assertEqual(result.loc["pm25", "exposure_value"], 20)
        self.assertEqual(result.loc["pm10", "method"], "weight")
        self.assertEqual(result.loc["pm10", "exposure_value"], 35)
        self.assertTrue(score_locations(locations, aq.iloc[:0]).empty)


if __name__ == "__main__":
    unittest.main()
