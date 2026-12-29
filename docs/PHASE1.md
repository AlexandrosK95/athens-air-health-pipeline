# Phase 1 — Data Engineering για AI

## Σκοπός

Προετοιμασία πραγματικών ιστορικών δεδομένων για supervised forecasting και
μελλοντική δρομολόγηση χαμηλότερης εκτιμώμενης έκθεσης. Δεν εκπαιδεύεται
μοντέλο Machine Learning σε αυτή τη φάση.

## Τι υπήρχε και τι αλλάξαμε

| Εύρημα | Διόρθωση |
|---|---|
| OpenAQ latest μετρήσεις, όχι τακτικό ιστορικό | Προαιρετικό historical backfill ανά sensor |
| Απουσία ιστορικής ωριαίας αντιστοίχισης καιρού | Open-Meteo ERA5, UTC, στο ζητούμενο σημείο κάθε σταθμού |
| Λανθασμένη σειρά παραμέτρων Haversine | lat1, lon1, lat2, lon2 |
| Exposure με όλες τις ιστορικές τιμές, ανεξάρτητα από χρόνο | Τελευταία έγκυρη μέτρηση ανά σταθμό/ρύπο πριν από τη στάση, με max age 3h |
| Αν δεν υπάρχει κοντινός σταθμός για συγκεκριμένο ρύπο δεν γινόταν IDW | Επιλογή nearby/IDW χωριστά ανά ρύπο |
| Alert JOIN μόνο στον ρύπο δημιουργούσε πολλαπλές ή εσφαλμένες εγγραφές | Ταξινόμηση της ίδιας της εκτιμώμενης συγκέντρωσης |
| Μονάδες και NaN / αρνητικές συγκεντρώσεις | Κοινή συνάρτηση μετατροπής μάζας σε µg/m³, απορρίπτει unsupported μονάδες |
| Typo DataFramne, radious, εκτύπωση μυστικών | Διορθώσεις και αφαίρεση εκτύπωσης credentials |
| Χάρτης έδειχνε τη χειρότερη κατηγορία όλου του ιστορικού | Τελευταία διαθέσιμη τιμή ανά σταθμό/ρύπο, όχι πιστοποιημένο live AQI |
| Ώρες βαρδιών ως UTC | Βάρδιες ώρα Ελλάδας με μετατροπή σε UTC |

Τα ιστορικά δεδομένα παραμένουν **ξεχωριστά** από τα υπάρχοντα fact tables.
Δεν απαιτείται διαγραφή/μετανάστευση των παλιών δεδομένων. Μην τρέχεις
backfill ταυτόχρονα με το live pipeline ή το dashboard που ανοίγουν το ίδιο DB.

## 1. Pilot στο VS Code (Windows PowerShell)

Από το project root, με ενεργοποιημένο virtual environment:

```powershell
pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m ingestion.historical_backfill --start 2026-10-01 --end 2026-10-08 --pollutant pm25 --max-sensors 3
```

Χρειάζεται υπάρχον OPENAQ_API_KEY στο .env (δεν το γράφουμε ποτέ στο GitHub).
Οι ημερομηνίες είναι UTC: start inclusive, end exclusive. Το παράδειγμα
ζητά 168 ώρες (7×24) ανά sensor. Οι πραγματικές μετρήσεις μπορεί να είναι
πολύ λιγότερες. Το ERA5 έχει καθυστέρηση, άρα το end πρέπει να απέχει
τουλάχιστον έξι ημέρες (συντηρητικό όριο).

Ο κώδικας αναζητά σταθμούς σε ακτίνα 20 km, διατηρεί χωριστά sensors στο ίδιο
σημείο και μαζεύει precomputed hourly readings ανά sensor. Γίνεται pagination
(limit=1000), ανά τμήματα έως 30 ημερών, με συντηρητικό ρυθμό αιτημάτων και
οριοθετημένα retries για 429/5xx. Το max-sensors είναι όριο αισθητήρων **με δεδομένα**
και όχι εγγύηση αριθμού αιτημάτων. Ξεκινάμε με 3 sensors για οικονομία API.

## 2. Data quality

- Κανονικοποίηση µg/m³: 0.02 mg/m³ = 20 µg/m³.
- Άγνωστες μονάδες/ppm, NaN, αρνητικές τιμές και μη ωριαία περίοδος απορρίπτονται.
- Όπου δίνεται percentComplete, απορρίπτονται ώρες κάτω από 75%. Είναι επιλογή
  για το pilot, όχι επίσημος νόμος· null coverage διατηρείται ως άγνωστη.
- Η PK (sensor_id, timestamp_utc) αποτρέπει διπλότυπα σε επαναλήψεις.
  INSERT OR IGNORE κρατά την πρώτη εγγραφή — αναθεωρημένα source values
  χρειάζονται μελλοντική πολιτική ενημέρωσης.
- Κενά δεν γεμίζονται με μηδέν. Ο καιρός που λείπει παραμένει NULL.
- Το report εμφανίζει available_hours, requested_hours, coverage_pct,
  matched_weather_hours και αρχική/τελική παρατήρηση για κάθε sensor.
  Sensors χωρίς έγκυρα δεδομένα δεν εμφανίζονται στο report, αλλά καταγράφονται στο log.

## 3. Data model και temporal alignment

```text
hist_air_quality (PK: sensor_id, timestamp_utc)
        |
        | LEFT JOIN station_id + timestamp_utc
        |
hist_weather (PK: station_id, timestamp_utc)
        |
        v
ml_hourly_observations (SQL VIEW)
```

Το timestamp_utc του ρύπου είναι **τέλος του ωριαίου διαστήματος**.
Ο καιρός είναι ERA5 hourly reanalysis για το ίδιο UTC timestamp και
το ζητούμενο σημείο· η επιστρεφόμενη θέση πλέγματος διατηρείται στο hist_weather.
Δεν είναι επιτόπια μέτρηση καιρού ούτε live forecast.
Το LEFT JOIN διατηρεί τις μετρήσεις ρύπων ακόμα και όταν δεν ταιριάζει ο καιρός.
Οι παλιές fact_weather εγγραφές έχουν local timestamps, ενώ fact_air_quality
UTC· γι' αυτό **δεν** χρησιμοποιούμε τα παλιά tables για ML χρονικό JOIN.

Παράδειγμα SQL (DuckDB):

```sql
SELECT sensor_id, COUNT(*) AS hours,
       COUNT(*) FILTER (WHERE NOT weather_missing) AS matched_hours,
       MIN(timestamp_utc) AS first_hour, MAX(timestamp_utc) AS last_hour
FROM ml_hourly_observations
WHERE pollutant = 'pm25'
GROUP BY sensor_id
ORDER BY hours DESC;
```

Για Phase 2 θα δημιουργήσουμε features ανά sensor και ώρα (lags 1/3/24h,
rolling windows του παρελθόντος, ημερολογιακά features). Θα κάνουμε chronological
train/validation/test split, όχι random split, και θα συγκρίνουμε forecast με
persistence baseline. Τα historical reanalysis δεδομένα δεν ήταν απαραίτητα
διαθέσιμα τη στιγμή της πρόβλεψης· για online forecast θα χρησιμοποιήσουμε
μόνο information available at forecast time, π.χ. archived forecast runs.
Η απλή SQL αντιστοίχιση δεν εγγυάται από μόνη της απουσία data leakage.

## 4. Περιορισμοί και επόμενα βήματα

- Απαιτείται πραγματικό API key και live pilot για να δούμε station/sensor
  coverage στην Αθήνα. Τα offline tests χρησιμοποιούν fixtures, όχι πραγματικά δεδομένα.
- Οι κατηγορίες του υπάρχοντος dashboard είναι legacy project thresholds,
  όχι επίσημος τρέχων EEA AQI. Το επίσημο EEA index έχει PM2.5, PM10, NO2, O3,
  SO2 (όχι CO). Επίσημη μεθοδολογία και αναθεωρημένα όρια χρειάζονται ξεχωριστή
  επαλήθευση πριν από χρήση για αποφάσεις υγείας.
- Live exposure είναι εκτίμηση συγκέντρωσης σε µg/m³, όχι εισπνεόμενη δόση.
  Το όριο 3h και 5km και ο τύπος IDW 1/d είναι επιλογές του prototype.
  Αν δεν υπάρχουν πρόσφατες μετρήσεις, δεν δίνεται αποτέλεσμα για αυτόν τον ρύπο.
- Οι διαδρομές παραμένουν συνθετικές· ακόμη δεν χρησιμοποιούν πραγματικό οδικό δίκτυο.
- Τα υπάρχοντα reports παραμένουν snapshot της προσομοίωσης, όχι γνήσια
  ημερήσια/μηνιαία ιστορικά reports. Mailtrap sandbox, όχι παραγωγικές ειδοποιήσεις.
- Οι Prefect retries αποτυγχάνουν να ενεργοποιηθούν όταν τα παλιά ingestion tasks
  επιστρέφουν 0 αντί να υψώνουν exception. Χρειάζεται ξεχωριστή πολιτική
  failure/retry για live pipeline. Το historical backfill είναι χειροκίνητο
  ώστε να μην πολλαπλασιάζει API calls από κάθε pipeline run.
- Το live fact table δεν έχει sensor_id/PK και το anti-join δεν αποκλείει κάθε
  ενδο-batch διπλότυπο· δεν μεταναστεύουμε το παλιό schema στο παρόν patch.
- Power BI: η νέα view είναι κατάλληλη για export/ODBC στο επόμενο phase.

## Επίσημα API references

- [OpenAQ hourly measurements](https://docs.openaq.org/api/operations/sensor_hourly_measurements_get_v3_sensors__sensors_id__hours_get)
- [OpenAQ pagination](https://docs.openaq.org/using-the-api/pagination)
- [OpenAQ rate limits](https://docs.openaq.org/using-the-api/rate-limits)
- [Open-Meteo Historical Weather API](https://open-meteo.com/en/docs/historical-weather-api)
- [EEA air quality index description](https://www.eea.europa.eu/en/about/contact-us/faqs/how-clean-is-the-air-i-am-breathing)
