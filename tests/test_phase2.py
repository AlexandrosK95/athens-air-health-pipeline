import unittest

import numpy as np
import pandas as pd

from ml.train_forecast import build_features, chronological_split, train_and_evaluate


def sample():
    rows = []
    for sensor in (1, 2):
        for i, t in enumerate(pd.date_range("2026-10-01", periods=100, freq="h", tz="UTC")):
            if sensor == 1 and i == 2:
                continue
            rows.append((sensor, sensor, t, 37.97, 23.72,
                         20 + sensor + 5*np.sin(i*2*np.pi/24)))
    return pd.DataFrame(rows, columns=["sensor_id", "station_id", "timestamp_utc",
                                       "latitude", "longitude", "concentration_ug_m3"])


class ForecastTests(unittest.TestCase):
    def test_exact_target_and_lags_no_cross_sensor(self):
        data = build_features(sample())
        first = pd.Timestamp("2026-10-01", tz="UTC")
        self.assertFalse(((data.sensor_id == 1) & (data.timestamp_utc == first+pd.Timedelta(hours=1))).any())
        row = data[(data.sensor_id == 1) & (data.timestamp_utc == first+pd.Timedelta(hours=3))].iloc[0]
        self.assertEqual(row.lag_1h_missing, 1)
        self.assertEqual(row.lag_1h, row.pm25_now)
        self.assertEqual(row.target_timestamp, row.timestamp_utc+pd.Timedelta(hours=1))
        row2 = data[(data.sensor_id == 2) & (data.timestamp_utc == first)].iloc[0]
        self.assertEqual(row2.lag_1h_missing, 1)

    def test_chronological_split_no_cross_boundary_label(self):
        train, test = chronological_split(build_features(sample()), "2026-10-03")
        cutoff = pd.Timestamp("2026-10-03", tz="UTC")
        self.assertLess(train.target_timestamp.max(), cutoff)
        self.assertGreaterEqual(test.timestamp_utc.min(), cutoff)

    def test_model_and_baseline_share_test_rows(self):
        _, report, predictions = train_and_evaluate(sample(), "2026-10-03")
        self.assertEqual(len(predictions), report["test_rows"])
        self.assertTrue(np.allclose(predictions.pm25_now, predictions.persistence_prediction))
        self.assertTrue(np.isfinite(predictions.random_forest_prediction).all())
        self.assertGreaterEqual(report["random_forest"]["mae"], 0)


if __name__ == "__main__":
    unittest.main()
