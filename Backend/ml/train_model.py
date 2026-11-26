'''Trains the GO Transit delay model directly off the tables poller.py fills, 
then writes the lookup into the `predictions` table.'''

from __future__ import annotations

import os
from datetime import datetime, timezone

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.metrics import mean_absolute_error
from sqlalchemy import text

from models import engine

#Config
LOCAL_TZ = "America/Toronto" #time
MODEL_VERSION = "delay_lgbm_v1"

ARTIFACT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models")
ARTIFACT_PATH = os.path.join(ARTIFACT_DIR, f"{MODEL_VERSION}.joblib")

TARGET_COL = "delay_seconds"
TIME_COL = "observed_at"

PRECIP_BUCKETS = ["none", "light", "moderate", "heavy", "snow"]
TEMP_BUCKETS = ["freezing", "cold", "mild", "warm"]

CATEGORICAL_COLS = ["route_id", "precip_bucket", "temp_bucket"]

NUMERIC_COLS = [
    "hour_sin", "hour_cos", "dow_sin", "dow_cos",
    "is_weekend", "is_rush_hour", "is_precipitating", "is_extreme_cold",
    "precip_mm", "snow_mm", "temp_c", "wind_kph", "visibility_km",
]
FEATURE_COLS = CATEGORICAL_COLS + NUMERIC_COLS

PROFILE_COLS = ["precip_mm", "snow_mm", "temp_c", "wind_kph", "visibility_km"]

#establish bounds so lookup row for route we barely saw or a weather combo that barely happened, dont get published
MIN_ROWS_PER_ROUTE = 200
MIN_ROWS_PER_COMBO = 30

#gap between train and validation to end autocorrelation leakage
EMBARGO_HOURS = 3

BASE_PARAMS = {
    "objective": "regression_l1",
    "metric": "mae",
    "num_leaves": 63,
    "min_data_in_leaf": 50,
    "learning_rate": 0.05,
    "feature_fraction": 0.85,
    "bagging_fraction": 0.8,
    "bagging_freq": 5,
    "lambda_l2": 1.0,
    "max_cat_threshold": 32,
    "cat_smooth": 20.0,
    "min_data_per_group": 50,
    "verbose": -1,
    "seed": 42,
    "num_threads": 0,
}

#load from database
LOAD_SQL = """
WITH latest_per_stop AS (
    SELECT DISTINCT ON (trip_id, stop_id)
           trip_id, route_id, stop_id, stop_sequence,
           delay_seconds, observed_at
    FROM delay_observations
    WHERE delay_seconds IS NOT NULL
    ORDER BY trip_id, stop_id, observed_at DESC
)
SELECT
    l.route_id,
    l.stop_id,
    l.stop_sequence,
    l.delay_seconds,
    l.observed_at,
    w.temp_c,
    w.feels_like_c,
    w.precip_1h_mm AS precip_mm,
    w.snow_1h_mm   AS snow_mm,
    w.wind_kph,
    w.visibility_km,
    w.condition,
    w.is_precipitating
FROM latest_per_stop l
LEFT JOIN weather_observations w
       ON w.observed_hour = date_trunc('hour', l.observed_at AT TIME ZONE 'UTC')
                            AT TIME ZONE 'UTC'
ORDER BY l.observed_at
"""

def load_training_frame(engine):
    """Read delay labels joined to the weather row covering the same UTC hour."""
    with engine.connect() as conn:
        df = pd.read_sql(text(LOAD_SQL), conn, parse_dates=[TIME_COL])

    if df.empty:
        raise RuntimeError(
            "No labelled rows in delay_observations. Run poller.py first and let it collect a few days of TripUpdates."
        )

    df = df.dropna(subset=["route_id"])
    df = df[df["route_id"].astype(str).str.len() > 0]

    # Missing weather is filled with the column median below;
    coverage = float(df["temp_c"].notna().mean())
    print(f"Loaded {len(df):,} labelled observations "
          f"({df[TIME_COL].min()} -> {df[TIME_COL].max()})")
    print(f"Weather join coverage: {coverage:.1%}")
    if coverage < 0.5:
        print("WARNING: less than half of the delay rows have weather. "
              "Check poll_weather_once() is running hourly.")

    return df.reset_index(drop=True)

#Feature engineering
def precip_bucket_from(mm, snow_mm, condition):
    """Put continuous precipitation values into buckets the table stores."""
    if (snow_mm or 0) > 0 or (condition == "snow"):
        return "snow"
    if mm >= 5:
        return "heavy"
    if mm >= 2:
        return "moderate"
    if mm > 0 or condition in ("drizzle", "rain", "thunderstorm"):
        return "light"
    return "none"

def temp_bucket_from(temp_c):
    """Put continuous temp values into buckets the table stores."""
    if temp_c <= -10:
        return "freezing"
    if temp_c <= 0:
        return "cold"
    if temp_c <= 15:
        return "mild"
    return "warm"

def add_buckets(df):
    """Raw DB rows turn into bucketed keys"""
    df = df.copy()

    #prevent time-series bus where training is on UTC hours and serving is on local hours
    if "hour_of_day" not in df.columns:
        ts = pd.to_datetime(df[TIME_COL], utc=True).dt.tz_convert(LOCAL_TZ)
        df["hour_of_day"] = ts.dt.hour.astype("int16")
        df["day_of_week"] = ts.dt.dayofweek.astype("int16") # Monday=0 to match GTFS/ISO

    if "precip_bucket" not in df.columns:
        df["precip_bucket"] = [
            precip_bucket_from(mm, sn, cond)
            for mm, sn, cond in zip(
                df["precip_mm"].fillna(0.0),
                df["snow_mm"].fillna(0.0),
                df["condition"],
            )
        ]

    if "temp_bucket" not in df.columns:
        median_temp = float(df["temp_c"].median()) if df["temp_c"].notna().any() else 5.0
        df["temp_c"] = df["temp_c"].fillna(median_temp)
        df["temp_bucket"] = [temp_bucket_from(t) for t in df["temp_c"]]

    return df

def build_weather_profile(df):
    """Median weather per (precip_bucket, temp_bucket), computed on training rows only """
    profile = (
        df.groupby(["precip_bucket", "temp_bucket"], observed=True)[PROFILE_COLS]
          .median()
          .reset_index()
    )
    #Back-fill any bucket combo that never appeared
    fallback = df[PROFILE_COLS].median()
    for col in PROFILE_COLS:
        profile[col] = profile[col].fillna(fallback[col])
    return profile

def apply_weather_profile(df, profile):
    """Replace raw weather with the typical bucket values"""

    keys = ["precip_bucket", "temp_bucket"]
    out = df.drop(columns=[c for c in PROFILE_COLS if c in df.columns], errors="ignore")
    merged = out.merge(profile, on=keys, how="left") #how="left" so index survives the merge
    merged.index = out.index

    for col in PROFILE_COLS:
        merged[col] = merged[col].fillna(profile[col].median())
    return merged

def encode(df, categorical_levels, strict):
    """Cyclical time encoding + fixed categorical dtypes. Returns (frame, levels).

    strict=True (serving, final training): an unseen category is an error.
    strict=False (CV folds): rows carrying a category the fold never trained on are dropped, because there is no honest way to score them.
    """

    df = df.copy()

    df["hour_sin"] = np.sin(2 * np.pi * df["hour_of_day"] / 24).astype("float32")
    df["hour_cos"] = np.cos(2 * np.pi * df["hour_of_day"] / 24).astype("float32")
    df["dow_sin"] = np.sin(2 * np.pi * df["day_of_week"] / 7).astype("float32")
    df["dow_cos"] = np.cos(2 * np.pi * df["day_of_week"] / 7).astype("float32")

    df["is_weekend"] = (df["day_of_week"] >= 5).astype("int8")
    df["is_rush_hour"] = df["hour_of_day"].isin([7, 8, 9, 16, 17, 18]).astype("int8")

    df["is_precipitating"] = (
        df["precip_bucket"].astype(str).isin(["light", "moderate", "heavy", "snow"]).astype("int8")
    )
    df["is_extreme_cold"] = (df["temp_c"] <= -15).astype("int8")

    for col in PROFILE_COLS:
        df[col] = df[col].astype("float32")

    # Categorical dtypes with pinned levels, ensuring a fold that never saw a route still produces the same category codes at serving time
    levels = {}
    for col in CATEGORICAL_COLS:
        if categorical_levels is None:
            cats = sorted(df[col].astype(str).unique())
            if col == "precip_bucket":
                cats = PRECIP_BUCKETS
            elif col == "temp_bucket":
                cats = TEMP_BUCKETS
        else:
            cats = categorical_levels[col]
            unknown = set(df[col].astype(str)) - set(cats)
            if unknown:
                if strict:
                    raise ValueError(f"{col} has unseen categories at serving time: {unknown}")
                keep = df[col].astype(str).isin(cats)
                print(f"    dropping {int((~keep).sum())} rows with unseen {col}: {sorted(unknown)}")
                df = df[keep].copy()
        levels[col] = cats
        df[col] = pd.Categorical(df[col].astype(str), categories=cats)

    return df, levels

def build_features(df, profile, categorical_levels: dict[str, list] | None = None, strict: bool = True):
    """Take buckets attach profile weather then encode. Used by train AND serve"""
    keyed = add_buckets(df)
    keyed = apply_weather_profile(keyed, profile)
    return encode(keyed, categorical_levels, strict=strict)

#Validation
def time_folds(df, n_splits, embargo_hours: int = EMBARGO_HOURS):
    """Yield (train_mask, val_mask) for expanding-window time splits.

    Splits are cut on calendar hours and an embargo gap is dropped from the train
    side of every cut
    """
    times = pd.to_datetime(df[TIME_COL], utc=True)
    unique_hours = np.sort(times.unique())
    n = len(unique_hours)
    if n < n_splits + 2:
        raise RuntimeError(
            f"Only {n} distinct hours of data. Need at least {n_splits + 2} "
            "hours for an expanding-window split."
        )

    edges = np.linspace(0, n - 1, n_splits + 2).astype(int)
    for i in range(1, n_splits + 1):
        val_start = pd.Timestamp(unique_hours[edges[i]])
        val_end = pd.Timestamp(unique_hours[edges[i + 1]])
        train_mask = times < (val_start - pd.Timedelta(hours=embargo_hours))
        val_mask = (times >= val_start) & (times <= val_end)
        if train_mask.sum() < 100 or val_mask.sum() < 20:
            continue
        yield train_mask, val_mask

def fit_booster(params, X: pd.DataFrame, y: pd.Series, num_rounds, valid_sets=None, callbacks=None):
    dataset = lgb.Dataset(
        X, label=y,
        categorical_feature=CATEGORICAL_COLS,
        free_raw_data=False,
    )
    return lgb.train(
        params,
        dataset,
        num_boost_round=num_rounds,
        valid_sets=valid_sets or [],
        callbacks=callbacks or [],
    )

#Training
def train_model(engine, n_splits: int = 5, publish: bool = True):
    raw = load_training_frame(engine)

    val_scores: list[float] = []
    best_iters: list[int] = []

    print("\nExpanding-window CV (Mean Absolute Error loss, embargo 3h):")
    for fold, fold_no in zip(time_folds(raw, n_splits=n_splits), range(1, n_splits + 1)):
        train_mask, val_mask = fold
        train_raw, val_raw = raw[train_mask], raw[val_mask]

        # Profile is rebuilt from train rows only, per fold
        profile = build_weather_profile(add_buckets(train_raw))
        X_train, levels = build_features(train_raw, profile)
        X_val, _ = build_features(val_raw, profile, levels, strict=False)

        y_train = train_raw.loc[X_train.index, TARGET_COL].astype("float32").to_numpy()
        y_val = val_raw.loc[X_val.index, TARGET_COL].astype("float32").to_numpy()
        assert len(X_train) == len(y_train) and len(X_val) == len(y_val)

        booster = fit_booster(
            BASE_PARAMS, X_train[FEATURE_COLS], pd.Series(y_train),
            num_rounds=1500,
            valid_sets=[lgb.Dataset(X_val[FEATURE_COLS], label=y_val, reference=None)],
            callbacks=[lgb.early_stopping(75, verbose=False)],
        )

        preds = booster.predict(X_val[FEATURE_COLS], num_iteration=booster.best_iteration)
        mae = mean_absolute_error(y_val, preds)
        val_scores.append(mae)
        best_iters.append(booster.best_iteration or 200)

        print(f"  Fold {fold_no}: n_train={len(X_train):,} n_val={len(X_val):,} "
              f"best_iter={booster.best_iteration}  MAE={mae:,.1f}s ({mae / 60:.1f} min)")

    if not val_scores:
        raise RuntimeError("Every fold was skipped — not enough data to validate.")

    mean_cv = float(np.mean(val_scores))
    print(f"\nMean CV MAE: {mean_cv:,.1f}s ({mean_cv / 60:.1f} min)")


    #Final models are point estimate + p10/p90 quantiles, on all data.
    num_rounds = int(np.clip(np.median(best_iters), 100, 1500))
    print(f"Final models trained for {num_rounds} rounds (median CV best_iteration).")

    full_profile = build_weather_profile(add_buckets(raw))
    X_full, levels = build_features(raw, full_profile)
    y_full = raw[TARGET_COL].astype("float32").to_numpy()
    X_full = X_full[FEATURE_COLS]

    print("  fitting point model (MAE)...")
    point_model = fit_booster(BASE_PARAMS, X_full, pd.Series(y_full), num_rounds)

    quantile_models = {}
    for label, alpha in (("p10", 0.10), ("p90", 0.90)):
        print(f"  fitting {label} model (quantile alpha={alpha})...")
        q_params = {**BASE_PARAMS, "objective": "quantile", "alpha": alpha, "metric": "quantile"}
        quantile_models[label] = fit_booster(q_params, X_full, pd.Series(y_full), num_rounds)

    artifact = {
        "version": MODEL_VERSION,
        "trained_at": datetime.now(timezone.utc).isoformat(),
        "features": FEATURE_COLS,
        "categorical_cols": CATEGORICAL_COLS,
        "categorical_levels": levels,
        "weather_profile": full_profile,
        "point_model": point_model,
        "quantile_models": quantile_models,
        "num_rounds": num_rounds,
        "cv_mae_seconds": mean_cv,
        "n_train_rows": int(len(X_full)),
    }

    os.makedirs(ARTIFACT_DIR, exist_ok=True)
    joblib.dump(artifact, ARTIFACT_PATH)

    # Plain-text copy so the trees are inspectable with lgb dump / txt viewers
    point_model.save_model(os.path.join(ARTIFACT_DIR, f"{MODEL_VERSION}_point.txt"))
    print(f"Saved artifact -> {ARTIFACT_PATH}")

    if publish:
        rows = build_prediction_grid(artifact, raw)
        upsert_predictions(engine, rows, MODEL_VERSION)
        print(f"Published {len(rows):,} lookup rows into predictions "
              f"(model_version='{MODEL_VERSION}').")

    return artifact

#Serve: precompute the (route x hour x dow x weather) lookup
def build_prediction_grid(artifact: dict, raw: pd.DataFrame):
    """Score every key combination the predictions table can hold"""
    counts = raw.groupby("route_id", observed=True).size()
    routes = sorted(counts[counts >= MIN_ROWS_PER_ROUTE].index.astype(str))
    skipped = sorted(set(counts.index.astype(str)) - set(routes))
    if skipped:
        print(f"Skipping routes with < {MIN_ROWS_PER_ROUTE} rows: {skipped}")

    grid = pd.DataFrame(
        [
            {"route_id": r, "hour_of_day": h, "day_of_week": d,
             "precip_bucket": p, "temp_bucket": t}
            for r in routes
            for h in range(24)
            for d in range(7)
            for p in PRECIP_BUCKETS
            for t in TEMP_BUCKETS
        ]
    )
    if grid.empty:
        return grid

    # Only publish weather combos that actually occurred
    counts = (
        add_buckets(raw)
        .groupby(["precip_bucket", "temp_bucket"], observed=True)
        .size()
    )
    all_combos = pd.MultiIndex.from_product(
        [PRECIP_BUCKETS, TEMP_BUCKETS], names=["precip_bucket", "temp_bucket"]
    )
    n_by_combo = counts.reindex(all_combos, fill_value=0)
    supported = n_by_combo[n_by_combo >= MIN_ROWS_PER_COMBO].index
    unsupported = n_by_combo[n_by_combo < MIN_ROWS_PER_COMBO]

    if len(supported) == 0:
        print(f"No weather combo has {MIN_ROWS_PER_COMBO}+ rows; skipping publish.")
        return pd.DataFrame()

    if len(unsupported) > 0:
        print("Not publishing combos with < "
              f"{MIN_ROWS_PER_COMBO} training rows: "
              + ", ".join(f"{p}/{t} n={n}" for (p, t), n in unsupported.items()))

    grid = grid.set_index(["precip_bucket", "temp_bucket"]).loc[supported].reset_index()

    X, _ = build_features(
        grid,
        artifact["weather_profile"],
        artifact["categorical_levels"],
    )
    X = X[artifact["features"]]

    point = artifact["point_model"].predict(X)
    p10 = artifact["quantile_models"]["p10"].predict(X)
    p90 = artifact["quantile_models"]["p90"].predict(X)

    #Quantile models are fitted independently to enforce p10 <= point <= p90
    p10 = np.minimum(p10, point)
    p90 = np.maximum(p90, point)
    #trees cannot extrapolate outside the training labels, anything past p99.5 is noise
    lo, hi = float(raw[TARGET_COL].quantile(0.005)), float(raw[TARGET_COL].quantile(0.995))
    point = np.clip(point, max(0.0, lo), hi)
    p10 = np.clip(p10, max(0.0, lo), hi)
    p90 = np.clip(p90, max(0.0, lo), hi)

    grid["prediction_delay"] = np.rint(point).astype(int)
    grid["p10"] = np.rint(np.minimum(p10, point)).astype(int)
    grid["p90"] = np.rint(np.maximum(p90, point)).astype(int)
    return grid


UPSERT_SQL = """
INSERT INTO predictions
    (route_id, hour_of_day, day_of_week, precip_bucket, temp_bucket,
     prediction_delay, p10, p90, model_version)
VALUES
    (:route_id, :hour_of_day, :day_of_week, :precip_bucket, :temp_bucket,
     :prediction_delay, :p10, :p90, :model_version)
ON CONFLICT (route_id, hour_of_day, day_of_week, precip_bucket, temp_bucket, model_version)
DO UPDATE SET
    prediction_delay = EXCLUDED.prediction_delay,
    p10              = EXCLUDED.p10,
    p90              = EXCLUDED.p90,
    generated_at     = now()
"""


def upsert_predictions(engine, grid: pd.DataFrame, model_version) :
    if grid.empty:
        return
    rows = grid.assign(model_version=model_version).to_dict("records")
    with engine.begin() as conn:
        conn.execute(text(UPSERT_SQL), rows)


#Load + Predict
def load_artifact(model_version: str = MODEL_VERSION):
    path = os.path.join(ARTIFACT_DIR, f"{model_version}.joblib")
    if not os.path.exists(path):
        raise FileNotFoundError(f"No artifact at {path}. Run train_model.py first.")
    return joblib.load(path)

def predict_delay(artifact, route_id, hour_of_day, day_of_week, precip_bucket: str = "none", temp_bucket: str = "mild"):
    """Single-shot prediction, no DB round trip"""
    frame = pd.DataFrame([{
        "route_id": route_id,
        "hour_of_day": hour_of_day,
        "day_of_week": day_of_week,
        "precip_bucket": precip_bucket,
        "temp_bucket": temp_bucket,
    }])
    X, _ = build_features(frame, artifact["weather_profile"], artifact["categorical_levels"])
    X = X[artifact["features"]]
    point = float(artifact["point_model"].predict(X)[0])
    return {
        "prediction_delay": int(max(0, round(point))),
        "p10": int(max(0, round(min(point, float(artifact["quantile_models"]["p10"].predict(X)[0]))))),
        "p90": int(max(0, round(max(point, float(artifact["quantile_models"]["p90"].predict(X)[0]))))),
        "model_version": artifact["version"],
    }

if __name__ == "__main__":
    train_model(engine)