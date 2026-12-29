import sys
sys.path.append(".")
import pandas as pd
import numpy as np
from storage.database import get_connection
import logging
from transform.data_quality import mass_ug

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

DISTANCE_THRESHOLD_KM  = 5.0

def haversine_distance(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(np.radians, [lat1, lon1, lat2, lon2])
    a = (np.sin((lat2-lat1)/2)**2
         + np.cos(lat1)*np.cos(lat2)*np.sin((lon2-lon1)/2)**2)
    return 6371 * 2 * np.arcsin(np.sqrt(np.clip(a, 0, 1)))


EXPOSURE_COLUMNS = ["driver_id", "stop_num", "latitude", "longitude",
                    "pollutant", "timestamp", "exposure_value", "method", "unit"]


def score_locations(locations_df, aq_df, max_age_hours=3):
    """Use one latest valid reading per station/pollutant, as of each stop.

    This is estimated concentration, not personal dose or medical advice.
    No result is produced for a pollutant with no recent valid measurements.
    """
    if locations_df.empty or aq_df.empty:
        return pd.DataFrame(columns=EXPOSURE_COLUMNS)
    aq = aq_df.copy()
    aq["timestamp"] = pd.to_datetime(aq["timestamp"], utc=True, errors="coerce")
    def normalize(row):
        try:
            return mass_ug(row["value"], row["unit"])
        except (ValueError, TypeError, OverflowError):
            return np.nan
    aq["value"] = aq.apply(normalize, axis=1)
    aq = aq.dropna(subset=["timestamp", "latitude", "longitude", "value"])
    results = []
    for _, location in locations_df.iterrows():
        at = pd.to_datetime(location["timestamp"], utc=True, errors="coerce")
        if pd.isna(at):
            continue
        recent = aq[(aq["timestamp"] <= at) &
                    (aq["timestamp"] >= at - pd.Timedelta(hours=max_age_hours))]
        recent = recent.sort_values("timestamp").drop_duplicates(
            ["station_id", "pollutant"], keep="last").copy()
        recent["distance_km"] = haversine_distance(
            location["latitude"], location["longitude"],
            recent["latitude"], recent["longitude"])
        for pollutant, readings in recent.groupby("pollutant"):
            nearby = readings[readings["distance_km"] <= DISTANCE_THRESHOLD_KM]
            if not nearby.empty:
                value, method = nearby["value"].mean(), "nearby"
            else:
                value = np.average(readings["value"], weights=1/readings["distance_km"])
                method = "weight"
            results.append({
                "driver_id": location["driver_id"], "stop_num": location["stop_num"],
                "latitude": location["latitude"], "longitude": location["longitude"],
                "timestamp": location["timestamp"], "pollutant": pollutant,
                "exposure_value": round(float(value), 2), "method": method,
                "unit": "µg/m³"
            })
    return pd.DataFrame(results, columns=EXPOSURE_COLUMNS)


def compute_driver_exposure():
    con = get_connection()
    try:
        locations_df = con.execute("SELECT * FROM fact_driver_locations").df()
        aq_df = con.execute("""
            SELECT ds.station_id, ds.latitude, ds.longitude,
                   faq.pollutant, faq.value, faq.unit, faq.timestamp
            FROM fact_air_quality faq
            JOIN dim_stations ds ON ds.station_id = faq.station_id
        """).df()
    finally:
        con.close()
    df = score_locations(locations_df, aq_df)
    logger.info("Computed %s driver-location-pollutant combinations", len(df))
    return df

def save_exposure_scores(df):
    con = get_connection()
    con.execute("CREATE OR REPLACE TABLE mart_driver_exposure AS SELECT * FROM df")
    logger.info(f"Saved {len(df)} exposure records to mart_driver_exposure.")
    con.close()

if __name__== "__main__":
    df = compute_driver_exposure()

    if not df.empty:
        print(f"\nΣυνολικές εγγραφές: {len(df)}")
        print(f"\nΜέθοδοι υπολογισμού:")
        print(df["method"].value_counts())
        print(f"\nΜέσο exposure ανά ρύπο:")
        print(df.groupby("pollutant")["exposure_value"].mean().round(2))

        save_exposure_scores(df)
        print("\Αποθηκεύτηκε στη βάση!")
