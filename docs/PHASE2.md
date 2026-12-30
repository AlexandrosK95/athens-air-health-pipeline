# Phase 2A — PM2.5 forecasting (πρώτο Machine Learning experiment)

## Εκτέλεση (Windows CMD στο project root)

Με ενεργό venv:

```cmd
pip install -r requirements-ml.txt
python -m unittest discover -s tests -v
python -m ml.train_forecast --sensors 29242 29742 29106 --test-start 2026-11-01
```

Χρησιμοποιούμε τα ιστορικά δεδομένα που συλλέχθηκαν στο Phase 1. Δεν
χρειάζεται νέο API request ούτε εκτέλεση Prefect pipeline. Η βάση διαβάζεται
read-only· κλείσε τυχόν διεργασία που την έχει ανοικτή για εγγραφή.

## Πρόβλημα

Supervised regression: με γνωστή την ωριαία συγκέντρωση PM2.5 στη χρονική
στιγμή t, εκτιμούμε PM2.5 στη χρονική στιγμή t+1h, σε µg/m³. Πρόκειται για
**retrospective one-step-ahead experiment**, όχι production forecasting:
τα timestamps είναι λήξη ώρας και δεν πιστοποιούν την πραγματική ώρα
δημοσίευσης του αισθητήρα. Επιλέγουμε τους τρεις αισθητήρες με μεγαλύτερη
κάλυψη για το πρώτο pilot, όχι νέα γεωγραφική περιοχή.

## Feature engineering

- pm25_now: συγκέντρωση της τρέχουσας ώρας.
- lag_1h, lag_24h: τιμές ακριβώς 1 και 24 ώρες πριν, για τον ίδιο sensor.
- Όπου λείπει lag, χρησιμοποιούμε pm25_now (διαθέσιμη παρούσα τιμή) και
  προσθέτουμε δυαδικό indicator. Δεν γεμίζουμε targets και δεν χρησιμοποιούμε
  backward fill ή μεταγενέστερες τιμές.
- hour_sin/cos και weekday_sin/cos: κυκλική κωδικοποίηση ώρας και ημέρας UTC.
- latitude, longitude: γεωγραφικά features.

Η target τιμή προκύπτει από exact self-join στο sensor_id και t+1h, όχι
απλώς από επόμενη γραμμή. Οι μετεωρολογικές μεταβλητές ERA5 **δεν** μπαίνουν
ακόμη στο μοντέλο: το archive είναι reanalysis, όχι εγγυημένα διαθέσιμο
forecast τη στιγμή t. Θα τις προσθέσουμε με archived operational forecasts
και έλεγχο availability στο επόμενο βήμα.

## Training / evaluation

- Training: target_timestamp πριν από 2026-11-01 00:00 UTC.
- Held-out test: issue timestamp από 2026-11-01 και μετά.
- Αποκλείεται το boundary pair με target ακριβώς στο cutoff.
- Δεν κάνουμε random split, tuning στο test ή αξιολόγηση σε training samples.
- Persistence baseline: PM2.5(t+1h) = PM2.5(t).
- Random Forest: 200 δέντρα, max_depth=10, min_samples_leaf=5, random_state=42.
  Είναι προκαθορισμένες αρχικές τιμές, όχι βελτιστοποιημένες.
- MAE, RMSE (µg/m³), R² και MAE improvement έναντι baseline. Αν το RF έχει
  μεγαλύτερο MAE, η βελτίωση είναι αρνητική και ΔΕΝ ισχυριζόμαστε υπεροχή AI.
- Αξιολόγηση ανά αισθητήρα και συνολικά στα ίδια test pairs.

Δεν επιτρέπεται αξιολόγηση multi-step forecasting ή νέων σταθμών με αυτά
τα αποτελέσματα. Πρόκειται για conditional evaluation όταν είναι διαθέσιμη
η τρέχουσα παρατήρηση και η target ώρα. Δεν έχει γίνει πραγματική
εκπαίδευση στο dataset του χρήστη κατά τη συγγραφή του κώδικα.

## Outputs (τοπικά, αγνοούνται από git)

- data/ml/pm25/metrics.json: μετρικές και πλήθος train/test.
- data/ml/pm25/test_predictions.csv: issue/target timestamps, sensor, actual,
  baseline και Random Forest predictions. Κατάλληλο για Power BI.
- data/ml/pm25/random_forest.joblib: εκπαιδευμένο μοντέλο + feature metadata.
  Φορτώνουμε joblib artifacts μόνο από έμπιστη πηγή.

Η επόμενη εκτέλεση αντικαθιστά αυτά τα outputs στο ίδιο directory.
Ορίζουμε διαφορετικό --output αν θέλουμε να διατηρήσουμε παλιό πείραμα.
