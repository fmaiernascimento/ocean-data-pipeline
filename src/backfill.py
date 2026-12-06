from datetime import datetime, timezone
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import pandas as pd
import requests

from salinity import collect_salinity


# Find absent timestamps from the first saved sample through the end of yesterday:
def missing_times(path, frequency):
    if not path.exists():
        raise FileNotFoundError(f"Run ingestion first to create {path}.")
    history = pd.read_csv(path)
    saved_times = pd.to_datetime(history["time"], utc=True)
    if saved_times.empty or saved_times.isna().any():
        raise ValueError(f"{path} needs valid saved timestamps to determine the backfill period.")
    today = pd.Timestamp.now(tz="UTC").normalize()
    end_time = today - pd.Timedelta(hours=1)
    expected = pd.date_range(saved_times.min(), end_time, freq=frequency)
    return expected.difference(pd.DatetimeIndex(saved_times))


# Request nearby missing days together, in blocks of at most 31 days:
def date_windows(timestamps):
    days = timestamps.normalize().unique().sort_values()
    if days.empty:
        return
    start = previous = days[0]
    for day in days[1:]:
        if day - previous > pd.Timedelta(days=1) or day - start >= pd.Timedelta(days=31):
            yield start.strftime("%Y-%m-%d"), previous.strftime("%Y-%m-%d")
            start = day
        previous = day
    yield start.strftime("%Y-%m-%d"), previous.strftime("%Y-%m-%d")


# Write a complete CSV before replacing the previous saved file:
def save_csv(frame, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent,
        prefix="backfill_", suffix=".csv", newline="", delete=False,
    ) as temporary_file:
        frame.to_csv(temporary_file, index=False)
        temporary_path = Path(temporary_file.name)
    temporary_path.replace(path)


# Add only absent timestamps, preserving the previously saved values and forecast batches:
def save_missing_rows(frame, path):
    saved = pd.read_csv(path)
    saved["time"] = pd.to_datetime(saved["time"], utc=True)
    frame = frame[~frame["time"].isin(saved["time"])].copy()
    if frame.empty:
        return 0
    combined = pd.concat([saved, frame], ignore_index=True)
    combined = combined.sort_values("time", kind="stable")
    save_csv(combined, path)
    return len(frame)


# Download an archived response and retain its request details alongside the original data:
def download_archive(endpoint, columns, expected_units, start, end, prefix):
    params = {
        "latitude": 54.1, "longitude": 12.1,
        "hourly": ",".join(columns), "wind_speed_unit": "ms", "timezone": "GMT",
        "start_date": start, "end_date": end,
    }
    response = requests.get(endpoint, params=params, timeout=60)
    response.raise_for_status()
    data = response.json()
    downloaded_at = datetime.now(timezone.utc)
    raw_folder = Path("data/raw")
    raw_folder.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=raw_folder,
        prefix=f"backfill_{prefix}_{downloaded_at.strftime('%Y%m%dT%H%M%S%fZ')}_",
        suffix=".json", delete=False,
    ) as raw_file:
        json.dump({"downloaded_at": downloaded_at.isoformat(), "endpoint": endpoint,
                   "request": params, "response": data}, raw_file, indent=2)

    # Verify units before assigning the processed column names:
    for variable, units in expected_units.items():
        if data["hourly_units"][variable] != units:
            raise ValueError(f"Unexpected units for {variable}: {data['hourly_units'][variable]}")
    frame = pd.DataFrame({name: data["hourly"][variable] for variable, name in columns.items()})
    frame["time"] = pd.to_datetime(data["hourly"]["time"], utc=True)
    if frame["time"].isna().any() or frame["time"].duplicated().any():
        raise ValueError("The archived response has missing or repeated timestamps.")
    frame["downloaded_at"] = downloaded_at.isoformat()
    frame["latitude"] = data["latitude"]
    frame["longitude"] = data["longitude"]
    frame["retrieval_type"] = "backfill"
    frame["source"] = endpoint
    frame["raw_file"] = Path(raw_file.name).as_posix()
    return frame


# Recover ocean or weather hours without importing or running the ingestion script:
def backfill_open_meteo(path, endpoint, columns, units, prefix):
    gaps = missing_times(path, "h")
    print(f"{path.name}: {len(gaps)} missing past hours")
    for start, end in date_windows(gaps):
        print(f"Retrieving {prefix}: {start} to {end}")
        frame = download_archive(endpoint, columns, units, start, end, prefix)
        frame = frame[frame["time"].isin(gaps)].copy()

        # Keep unavailable archive hours as gaps so a later run can retry them:
        value_columns = list(columns.values())
        frame = frame[frame[value_columns].notna().all(axis=1)].copy()
        if prefix == "marine":
            angle = np.deg2rad(frame["current_direction_deg"])
            frame["current_east_ms"] = frame["current_speed_ms"] * np.sin(angle)
            frame["current_north_ms"] = frame["current_speed_ms"] * np.cos(angle)
        added = save_missing_rows(frame, path)
        print(f"Added {added} {prefix} hours.")
    remaining = missing_times(path, "h")
    if len(remaining):
        raise ValueError(f"{path.name} still has {len(remaining)} missing hours; the archive did not supply them.")


# Calculate missing daily SST means from all saved hourly marine data:
def backfill_daily_sst():
    path = Path("data/processed/daily_sst.csv")
    gaps = missing_times(path, "D")
    if gaps.empty:
        print("daily_sst.csv: no missing past days")
        return
    marine = pd.read_csv("data/processed/hourly_marine.csv")
    marine["time"] = pd.to_datetime(marine["time"], utc=True)
    marine["downloaded_at"] = pd.to_datetime(marine["downloaded_at"], utc=True, format="ISO8601")
    marine = marine.sort_values("downloaded_at").drop_duplicates("time", keep="last")
    marine["sst_c"] = marine["sst_c"].where(marine["sst_c"].between(-2.5, 40))
    daily = marine.set_index("time").resample("D").agg(sst=("sst_c", "mean"), valid_hours=("sst_c", "count"))
    daily = daily.loc[daily.index.isin(gaps)].dropna(subset=["sst"]).reset_index()
    daily["retrieval_type"] = "backfill"
    daily["source"] = "Daily mean calculated from saved hourly marine data"

    # Keep the existing daily CSV's YYYY-MM-DD date format:
    saved = pd.read_csv(path)
    daily["time"] = daily["time"].dt.strftime("%Y-%m-%d")
    combined = pd.concat([saved, daily], ignore_index=True).sort_values("time")
    combined["valid_hours"] = combined["valid_hours"].astype("Int64")
    save_csv(combined, path)
    print(f"Added {len(daily)} daily SST means.")
    if len(missing_times(path, "D")):
        raise ValueError("Some daily SST gaps remain because no usable hourly SST was available.")


# Use the existing Copernicus routine to retrieve only the missing salinity dates:
def backfill_salinity():
    path = Path("data/processed/hourly_salinity.csv")
    gaps = missing_times(path, "h")
    print(f"{path.name}: {len(gaps)} missing past hours")
    marine = pd.read_csv("data/processed/hourly_marine.csv")
    latest = marine.sort_values("downloaded_at").iloc[-1]
    for start, end in date_windows(gaps):
        print(f"Retrieving salinity: {start} to {end}")
        collect_salinity(
            latitude=float(latest["latitude"]), longitude=float(latest["longitude"]),
            start_time=f"{start}T00:00:00", end_time=f"{end}T23:00:00",
            missing_only=True,
        )
    if len(missing_times(path, "h")):
        raise ValueError("Some salinity hours remain missing after retrieval.")


# Complete independent sources even if one archive request fails, and report any remaining gaps:
def main():
    os.chdir(Path(__file__).resolve().parents[1])
    jobs = [
        ("Marine", lambda: backfill_open_meteo(
            Path("data/processed/hourly_marine.csv"), "https://marine-api.open-meteo.com/v1/marine",
            {"sea_surface_temperature": "sst_c", "ocean_current_velocity": "current_speed_ms",
             "ocean_current_direction": "current_direction_deg", "sea_level_height_msl": "sea_level_msl_m"},
            {"sea_surface_temperature": "°C", "ocean_current_velocity": "m/s",
             "ocean_current_direction": "°", "sea_level_height_msl": "m"}, "marine")),
        ("Weather", lambda: backfill_open_meteo(
            Path("data/processed/hourly_weather.csv"), "https://historical-forecast-api.open-meteo.com/v1/forecast",
            {"temperature_2m": "air_temperature_c", "wind_speed_10m": "wind_speed_ms",
             "wind_direction_10m": "wind_direction_deg", "shortwave_radiation": "shortwave_radiation_wm2"},
            {"temperature_2m": "°C", "wind_speed_10m": "m/s",
             "wind_direction_10m": "°", "shortwave_radiation": "W/m²"}, "weather")),
        ("Daily SST", backfill_daily_sst),
        ("Salinity", backfill_salinity),
    ]
    failures = []
    for name, job in jobs:
        try:
            job()
        except Exception as error:
            print(f"{name} backfill failed: {error}")
            failures.append(name)
    if failures:
        raise SystemExit(f"Backfill incomplete for {', '.join(failures)}. You can rerun this script to retry the remaining gaps.")
    print("Backfill complete. No missing past timestamps remain within the saved date ranges.")


if __name__ == "__main__":
    main()
