'''polling GTFS-RT (TBD) manually polling from designed endpoints.
-> output of API is Json so parse accordingly
-> set up to fetch every 30 to 60 secs'''

import os
import time
from datetime import timezone, datetime
from json import JSONDecodeError

import requests
from dotenv import load_dotenv
from sqlalchemy import text

from models import engine

#GTFS-RT will reject outside of these bounds (2 h late and 30 min early)
MAX_LATE_SECONDS = 7200
MAX_EARLY_SECONDS = -1800

#Helpers
def _fetch_json(url, label):
    #GET + parse, return None if failure
    try:
        response = requests.get(url=url, timeout=15)
        response.raise_for_status()
        data = response.json()
    except requests.exceptions.HTTPError as http_err:
        print(f"{label} API down or mad: {http_err}")
        return None
    except requests.exceptions.Timeout:
        print(f"{label} API timeout")
        return None
    except requests.exceptions.ConnectionError:
        print(f"{label} connection failure")
        return None
    except JSONDecodeError:
        print(f"{label} did not return valid JSON")
        return None

    if not isinstance(data, dict) or "entity" not in data:
        print(f"{label}: no 'entity' key in payload")
        return None
    if not data["entity"]:
        print(f"{label}: entity array is empty")
        return None
    return data

def _ensure_routes(conn, route_ids) -> None:
    #Insert route stubs before anything references them
    ids = sorted({str(r).strip() for r in route_ids if r and str(r).strip()})
    if not ids:
        return
    conn.execute(
        text("""
            INSERT INTO routes (route_id, short_name)
            VALUES (:route_id, :short_name)
            ON CONFLICT (route_id) DO NOTHING
        """),
        [{"route_id": r, "short_name": r} for r in ids],
    )


#Vehicle postions
def poll_vehicle_once(url):
    #Poll VehiclePosition and store one row per vehicle snapshot.
    data = _fetch_json(url, "Transit VehiclePosition")
    if data is None:
        return

    records = []
    for entity in data["entity"]:
        if entity.get("is_deleted") is True:
            continue

        v = entity.get("vehicle")
        if not v:
            continue

        trip = v.get("trip") or {}
        position = v.get("position") or {}

        trip_id = str(trip.get("trip_id", "")).strip()
        route_id = str(trip.get("route_id", "")).strip()
        lat = position.get("latitude")
        lon = position.get("longitude")
        ts = v.get("timestamp")

        if lat is None or lon is None:
            continue
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            continue
        if lat == 0.0 and lon == 0.0:
            continue
        if not trip_id and not route_id:
            continue

        recorded_at = (
            datetime.fromtimestamp(int(ts), tz=timezone.utc) if ts
            else datetime.now(timezone.utc)
        )

        records.append({
            "trip_id": trip_id or f"UNKNOWN-ROUTE-{route_id}",
            "route_id": route_id,
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "delay_seconds": None,
            "recorded_at": recorded_at,
        })

    if not records:
        print("no valid vehicle records from poller")
        return

    with engine.begin() as conn:
        _ensure_routes(conn, (r["route_id"] for r in records))
        conn.execute(
            text("""
                INSERT INTO vehicle_positions
                    (trip_id, route_id, lat, lon, delay_seconds, recorded_at)
                VALUES
                    (:trip_id, :route_id, :lat, :lon, :delay_seconds, :recorded_at)
                ON CONFLICT (trip_id, recorded_at) DO NOTHING
            """),
            records,
        )
    print(f"inserted {len(records)} vehicle positions")

#Trip updates  
def poll_trips_once(url):
    #Poll TripUpdates and store one row per stop_time_update.
    data = _fetch_json(url, "Transit TripUpdates")
    if data is None:
        return

    records = []
    for entity in data["entity"]:
        if entity.get("is_deleted") is True:
            continue

        tu = entity.get("trip_update")
        if not tu:
            continue

        trip = tu.get("trip") or {}
        trip_id = str(trip.get("trip_id", "")).strip()
        route_id = str(trip.get("route_id", "")).strip()
        if not trip_id:
            continue

        ts = tu.get("timestamp")
        observed_at = (
            datetime.fromtimestamp(int(ts), tz=timezone.utc) if ts
            else datetime.now(timezone.utc)
        )

        for stu in tu.get("stop_time_update") or []:
            stop_id = str(stu.get("stop_id", "")).strip() or None
            if not stop_id:
                continue

            arrival = stu.get("arrival") or {}
            departure = stu.get("departure") or {}
            raw_delay = arrival.get("delay")
            if raw_delay is None:
                raw_delay = departure.get("delay")
            if raw_delay is None:
                continue
            try:
                delay = int(raw_delay)
            except (TypeError, ValueError):
                continue
            if delay > MAX_LATE_SECONDS or delay < MAX_EARLY_SECONDS:
                continue

            stop_sequence = stu.get("stop_sequence")
            try:
                stop_sequence = int(stop_sequence) if stop_sequence is not None else None
            except (TypeError, ValueError):
                stop_sequence = None

            records.append({
                "trip_id": trip_id,
                "route_id": route_id,
                "stop_id": stop_id,
                "stop_sequence": stop_sequence,
                "delay_seconds": delay,
                "precip_mm": 0.0,
                "temp_c": None,
                "observed_at": observed_at,
            })

    if not records:
        print("no valid delay records from poller")
        return

    with engine.begin() as conn:
        _ensure_routes(conn, (r["route_id"] for r in records))
        conn.execute(
            text("""
                INSERT INTO delay_observations
                    (trip_id, route_id, stop_id, stop_sequence,
                     delay_seconds, precip_mm, temp_c, observed_at)
                VALUES
                    (:trip_id, :route_id, :stop_id, :stop_sequence,
                     :delay_seconds, :precip_mm, :temp_c, :observed_at)
                ON CONFLICT (trip_id, stop_id, observed_at) DO NOTHING
            """),
            records,
        )
    print(f"inserted {len(records)} delay observations")


#Weather
def _classify_condition(condition_id, precip_1h_mm, snow_1h_mm):
    '''
    OpenWeather id ranges -> one condition label.
    7xx fog/mist/dust, 6xx snow, 5xx rain, 3xx drizzle, 2xx thunderstorm, 8xx clear/cloud.
    '''
    if 200 <= condition_id <= 232:
        return "thunderstorm"
    if snow_1h_mm > 0.1 or 600 <= condition_id <= 622:
        return "snow"
    if precip_1h_mm > 2.0 or 500 <= condition_id <= 531:
        return "rain"
    if precip_1h_mm > 0 or 300 <= condition_id <= 321:
        return "drizzle"
    if 701 <= condition_id <= 781:
        return "fog"
    return "clear"

def poll_weather_once(url):
    #Poll OpenWeather current conditions, stored one row per UTC hour.
    try:
        response = requests.get(url=url, timeout=15)
        response.raise_for_status()
        data = response.json()
    except requests.exceptions.HTTPError as http_err:
        print(f"OpenWeather API down or mad: {http_err}")
        return
    except requests.exceptions.Timeout:
        print("OpenWeather API timeout")
        return
    except requests.exceptions.ConnectionError:
        print("OpenWeather API connection failure")
        return
    except JSONDecodeError:
        print("OpenWeather API did not return valid JSON")
        return

    main = data.get("main") or {}
    if not main:
        print(f"OpenWeather response has no 'main' block: {data.get('cod')}")
        return

    wind = data.get("wind") or {}
    rain = data.get("rain") or {}
    snow = data.get("snow") or {}
    weather = (data.get("weather") or [{}])[0]

    temp_c = main.get("temp")
    feels_like_c = main.get("feels_like")
    precip_1h_mm = float(rain.get("1h", 0.0) or 0.0)
    snow_1h_mm = float(snow.get("1h", 0.0) or 0.0)
    wind_kph = round(float(wind.get("speed", 0.0) or 0.0) * 3.6, 1)

    visibility_m = data.get("visibility", 10000) or 10000
    visibility_km = round(min(visibility_m / 1000, 10.0), 2)

    condition = _classify_condition(int(weather.get("id", 800)), precip_1h_mm, snow_1h_mm)
    is_precipitating = condition in ("snow", "drizzle", "rain", "thunderstorm")

    observed_hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)

    record = {
        "observed_hour": observed_hour,
        "temp_c": temp_c,
        "feels_like_c": feels_like_c,
        "precip_1h_mm": precip_1h_mm,
        "snow_1h_mm": snow_1h_mm,
        "wind_kph": wind_kph,
        "visibility_km": visibility_km,
        "condition": condition,
        "is_precipitating": is_precipitating,
    }

    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO weather_observations
                    (observed_hour, temp_c, feels_like_c, precip_1h_mm, snow_1h_mm,
                     wind_kph, visibility_km, condition, is_precipitating)
                VALUES
                    (:observed_hour, :temp_c, :feels_like_c, :precip_1h_mm, :snow_1h_mm,
                     :wind_kph, :visibility_km, :condition, :is_precipitating)
                ON CONFLICT (observed_hour) DO UPDATE SET
                    temp_c           = EXCLUDED.temp_c,
                    feels_like_c     = EXCLUDED.feels_like_c,
                    precip_1h_mm     = EXCLUDED.precip_1h_mm,
                    snow_1h_mm       = EXCLUDED.snow_1h_mm,
                    wind_kph         = EXCLUDED.wind_kph,
                    visibility_km    = EXCLUDED.visibility_km,
                    condition        = EXCLUDED.condition,
                    is_precipitating = EXCLUDED.is_precipitating
            """),
            record,
        )
    print(f"weather: {temp_c}C {condition} precip {precip_1h_mm}mm "
          f"snow {snow_1h_mm}mm wind {wind_kph}kph vis {visibility_km}km")
def backfill_weather(days: int= 7):
    '''
    Copy weather onto the delay rows for the matching UTC hour.
    delay_observations.precip_mm/temp_c are placeholders 
    '''
    with engine.begin() as conn:
        result = conn.execute(
            text("""
                UPDATE delay_observations d
                SET precip_mm = w.precip_1h_mm,
                    temp_c    = w.temp_c
                FROM weather_observations w
                WHERE w.observed_hour = date_trunc('hour', d.observed_at AT TIME ZONE 'UTC')
                                        AT TIME ZONE 'UTC'
                  AND d.observed_at > now() - make_interval(days => :days)
                  AND (d.temp_c IS DISTINCT FROM w.temp_c
                       OR d.precip_mm IS DISTINCT FROM w.precip_1h_mm)
            """),
            {"days": days},
        )
    print(f"backfilled weather on {result.rowcount:,} delay rows")



#Load URL's + entrypoint
load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), '..', '.env'), override=False)
GO_VEHICLE_URL = (
    "https://api.openmetrolinx.com/OpenDataAPI/api/V1/Gtfs/Feed/VehiclePosition"
    f"?key={os.getenv('GO_API_KEY')}"
)
GO_TRIP_UPDATE_URL = (
    "https://api.openmetrolinx.com/OpenDataAPI/api/V1/Gtfs/Feed/TripUpdates"
    f"?key={os.getenv('GO_API_KEY')}"
)
OPENWEATHER_URL = (
    "https://api.openweathermap.org/data/2.5/weather?lat="
    f"{os.getenv('WEATHER_LAT')}&lon={os.getenv('WEATHER_LON')}&appid={os.getenv('OPENWEATHER_API_KEY')}&units=metric"
)

def poll_once():
    poll_vehicle_once(GO_VEHICLE_URL)
    poll_trips_once(GO_TRIP_UPDATE_URL)
    poll_weather_once(OPENWEATHER_URL)

def run_forever(vehicle_interval_s: int = 30, weather_interval_s: int = 900, backfill_interval_s: int = 900):
    #poller that runs forever
    last_weather = 0.0
    last_backfill = 0.0
    print("poller started")
    while True:
        started = time.monotonic()
        try:
            poll_vehicle_once(GO_VEHICLE_URL)
            poll_trips_once(GO_TRIP_UPDATE_URL)

            if started - last_weather >= weather_interval_s:
                poll_weather_once(OPENWEATHER_URL)
                last_weather = started

            if started - last_backfill >= backfill_interval_s:
                backfill_weather()
                last_backfill = started
        except Exception as exc:
            print(f"poll cycle failed: {exc!r}")

        time.sleep(max(0.0, vehicle_interval_s - (time.monotonic() - started)))

    

if __name__ == "__main__":
    run_forever()