"""Retrospective one-hour PM2.5 forecasting experiment using DuckDB history.

Run from the repository root. No API calls or writes to the source database.
"""
import argparse
import json
from pathlib import Path

import duckdb
import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

ROOT = Path(__file__).resolve().parents[1]
FEATURES = [
    "pm25_now", "lag_1h", "lag_1h_missing", "lag_24h", "lag_24h_missing",
    "hour_sin", "hour_cos", "weekday_sin", "weekday_cos", "latitude", "longitude",
]
HOUR = pd.Timedelta(hours=1)


def load_observations(db_path, sensors):
    """Read immutable historical PM2.5 observations, filtered by sensor."""
    placeholders = ",".join("?" for _ in sensors)
    with duckdb.connect(str(db_path), read_only=True) as con:
        con.execute("SET TimeZone='UTC'")
        return con.execute(f"""
            SELECT sensor_id, station_id, timestamp_utc, latitude, longitude,
                   concentration_ug_m3
            FROM ml_hourly_observations
            WHERE pollutant = 'pm25' AND sensor_id IN ({placeholders})
            ORDER BY sensor_id, timestamp_utc
        """, list(sensors)).df()


def build_features(observations):
    """Match exact UTC offsets within each sensor, never adjacent row numbers."""
    df = observations.copy()
    df["timestamp_utc"] = pd.to_datetime(df["timestamp_utc"], utc=True, errors="coerce")
    df["concentration_ug_m3"] = pd.to_numeric(df["concentration_ug_m3"], errors="coerce")
    df = df.dropna(subset=["timestamp_utc", "sensor_id", "latitude", "longitude",
                           "concentration_ug_m3"])
    df = df[np.isfinite(df["concentration_ug_m3"]) & (df["concentration_ug_m3"] >= 0)
            & df["latitude"].between(-90, 90) & df["longitude"].between(-180, 180)]
    if not df["timestamp_utc"].eq(df["timestamp_utc"].dt.floor("h")).all():
        raise ValueError("Non-hourly timestamp")
    if df.duplicated(["sensor_id", "timestamp_utc"]).any():
        raise ValueError("Duplicate sensor/hour observations")
    values = df[["sensor_id", "timestamp_utc", "concentration_ug_m3"]]
    result = df.rename(columns={"concentration_ug_m3": "pm25_now"})
    for hours in (1, 24):
        name = f"lag_{hours}h"
        lag = values.rename(columns={"concentration_ug_m3": name}).copy()
        lag["timestamp_utc"] += hours * HOUR
        result = result.merge(lag, on=["sensor_id", "timestamp_utc"], how="left",
                              validate="one_to_one")
        result[f"{name}_missing"] = result[name].isna().astype(int)
        # Causal fallback: current reading, not backward-fill from the future.
        result[name] = result[name].fillna(result["pm25_now"])
    future = values.rename(columns={"timestamp_utc": "target_timestamp",
                                    "concentration_ug_m3": "target_pm25"})
    result["target_timestamp"] = result["timestamp_utc"] + HOUR
    result = result.merge(future, on=["sensor_id", "target_timestamp"], how="inner",
                          validate="one_to_one")
    # Calendar features are known at issue time. Use UTC consistently.
    hour = result["timestamp_utc"].dt.hour
    weekday = result["timestamp_utc"].dt.dayofweek
    for name, value, period in (("hour", hour, 24), ("weekday", weekday, 7)):
        result[f"{name}_sin"] = np.sin(2 * np.pi * value / period)
        result[f"{name}_cos"] = np.cos(2 * np.pi * value / period)
    return result.sort_values(["timestamp_utc", "sensor_id"]).reset_index(drop=True)


def chronological_split(data, test_start):
    cutoff = pd.Timestamp(test_start)
    cutoff = cutoff.tz_localize("UTC") if cutoff.tzinfo is None else cutoff.tz_convert("UTC")
    # Training labels must be strictly before the test boundary.
    train = data[data["target_timestamp"] < cutoff].copy()
    test = data[data["timestamp_utc"] >= cutoff].copy()
    if train.empty or test.empty:
        raise ValueError("Empty train/test set; choose cutoff within historical coverage")
    unknown = set(test["sensor_id"]) - set(train["sensor_id"])
    if unknown:
        raise ValueError(f"Sensors without training examples: {sorted(unknown)}")
    return train, test


def metrics(actual, predicted):
    return {
        "mae": float(mean_absolute_error(actual, predicted)),
        "rmse": float(np.sqrt(mean_squared_error(actual, predicted))),
        "r2": float(r2_score(actual, predicted)) if len(actual) >= 2 and np.var(actual) > 0 else None,
    }


def train_and_evaluate(observations, test_start):
    data = build_features(observations)
    train, test = chronological_split(data, test_start)
    model = RandomForestRegressor(
        n_estimators=200, max_depth=10, min_samples_leaf=5, random_state=42, n_jobs=1
    )
    model.fit(train[FEATURES], train["target_pm25"])
    predictions = test[["sensor_id", "station_id", "timestamp_utc", "target_timestamp",
                        "target_pm25", "pm25_now"]].copy()
    predictions["persistence_prediction"] = test["pm25_now"]
    predictions["random_forest_prediction"] = model.predict(test[FEATURES])
    predictions = predictions.rename(columns={"timestamp_utc": "issue_timestamp_utc"})
    y = predictions["target_pm25"]
    report = {
        "task": "retrospective one-hour PM2.5 forecast (ug/m3)",
        "test_start_utc": str(pd.Timestamp(test_start, tz="UTC") if pd.Timestamp(test_start).tzinfo is None
                              else pd.Timestamp(test_start).tz_convert("UTC")),
        "observations": len(observations), "usable_pairs": len(data),
        "train_rows": len(train), "test_rows": len(test),
        "boundary_excluded_rows": len(data)-len(train)-len(test),
        "train_target_last_utc": str(train["target_timestamp"].max()),
        "test_issue_first_utc": str(test["timestamp_utc"].min()),
        "persistence": metrics(y, predictions["persistence_prediction"]),
        "random_forest": metrics(y, predictions["random_forest_prediction"]),
        "by_sensor": {},
    }
    for sensor, group in predictions.groupby("sensor_id"):
        report["by_sensor"][str(sensor)] = {
            "test_rows": len(group),
            "persistence": metrics(group["target_pm25"], group["persistence_prediction"]),
            "random_forest": metrics(group["target_pm25"], group["random_forest_prediction"]),
        }
    base = report["persistence"]["mae"]
    report["mae_improvement_pct"] = (
        100 * (base-report["random_forest"]["mae"]) / base if base > 0 else None
    )
    return model, report, predictions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "athens-air-health.duckdb")
    parser.add_argument("--sensors", type=int, nargs="+", required=True)
    parser.add_argument("--test-start", required=True, help="UTC boundary, YYYY-MM-DD")
    parser.add_argument("--output", type=Path, default=ROOT / "data" / "ml" / "pm25")
    args = parser.parse_args()
    observations = load_observations(args.db, args.sensors)
    model, report, predictions = train_and_evaluate(observations, args.test_start)
    args.output.mkdir(parents=True, exist_ok=True)
    predictions.to_csv(args.output / "test_predictions.csv", index=False)
    (args.output / "metrics.json").write_text(json.dumps(report, indent=2, allow_nan=False),
                                               encoding="utf-8")
    joblib.dump({"model": model, "features": FEATURES, "report": report},
                args.output / "random_forest.joblib")
    print(json.dumps(report, indent=2, allow_nan=False))
    print(f"Saved results to {args.output}")


if __name__ == "__main__":
    main()
