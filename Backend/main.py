'''APScheduler will run every 30 secs in the backround and FastAPI will be used as the API endpoint'''
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler #AsyncIOScheduler works best for FastAPI (whole architecture need to be async though)
from apscheduler.triggers.interval import IntervalTrigger
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from api.routes import router as routes_router
from api.vehicles import router as vehicle_router
from api.predictions import router as prediction_router

from models import engine
from poller import (
    GO_TRIP_UPDATE_URL,
    GO_VEHICLE_URL,
    OPENWEATHER_URL,
    backfill_weather,
    poll_trips_once,
    poll_vehicle_once,
    poll_weather_once,
)

load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), '..', '.env'), override=False)
#Retention
def clean_data(retention_days: int = 90):
    """Drop whole Timescale chunks older than the retention window"""

    tables = ("vehicle_positions", "delay_observations", "weather_observations")
    with engine.begin() as conn:
        for table in tables:
            try:
                conn.execute(text(
                    f"SELECT drop_chunks('{table}', "
                    f"older_than => INTERVAL '{int(retention_days)} days')"
                ))
            except Exception as exc:
                print(f"drop_chunks unavailable for {table} ({exc}); falling back to DELETE")
                time_col = {
                    "vehicle_positions": "recorded_at",
                    "delay_observations": "observed_at",
                    "weather_observations": "observed_hour",
                }[table]
                conn.execute(text(
                    f"DELETE FROM {table} WHERE {time_col} < now() - "
                    f"INTERVAL '{int(retention_days)} days'"
                ))
    print(f"retention applied: kept the last {retention_days} days")

#Scheduler
scheduler = AsyncIOScheduler(timezone="UTC")

VEHICLE_INTERVAL_S = 30 #secs
TRIP_UPDATE_INTERVAL_S = 60 #secs
WEATHER_INTERVAL_S = 900 #15 mins
BACKFILL_INTERVAL_S = 900

scheduler = AsyncIOScheduler()

@asynccontextmanager
async def lifespan(app: FastAPI):
    common = {"coalesce": True, "max_instances": 1, "replace_existing": True}

    scheduler.add_job(
        poll_vehicle_once,
        trigger=IntervalTrigger(seconds=VEHICLE_INTERVAL_S, jitter=3),
        id="vehicle_poller", name="Poll Vehicle Positions",
        args=[GO_VEHICLE_URL],
        misfire_grace_time=15,
        **common,
    )
    scheduler.add_job(
        poll_trips_once,
        trigger=IntervalTrigger(seconds=TRIP_UPDATE_INTERVAL_S, jitter=5),
        id="trip_poller", name="Poll Trip Updates",
        args=[GO_TRIP_UPDATE_URL],
        misfire_grace_time=30,
        **common,
    )
    scheduler.add_job(
        poll_weather_once,
        trigger=IntervalTrigger(seconds=WEATHER_INTERVAL_S, jitter=10),
        id="weather_poller", name="Poll Weather",
        args=[OPENWEATHER_URL],
        next_run_time=datetime.now(timezone.utc),
        misfire_grace_time=300,
        **common,
    )
    # Runs on its own cadence because the weather poller and the TripUpdates poller are not synchronised
    scheduler.add_job(
        backfill_weather,
        trigger=IntervalTrigger(seconds=BACKFILL_INTERVAL_S, jitter=30),
        id="weather_backfill", name="Backfill weather onto delay rows",
        kwargs={"days": 2},
        misfire_grace_time=300,
        **common,
    )
    scheduler.add_job(
        clean_data,
        trigger=IntervalTrigger(hours=24),
        id="cleanup", name="Apply 90-day retention",
        next_run_time=datetime.now(timezone.utc),
        misfire_grace_time=3600,
        **common,
    )

    scheduler.start()
    print("scheduler started:", ", ".join(j.id for j in scheduler.get_jobs()))

    yield  #app runs

    scheduler.shutdown(wait=True)   # let in-flight polls finish (bounded by the 15s request timeout)
    print("scheduler stopped")


app = FastAPI(title="Transit Dashboard API", version="0.1.0", lifespan=lifespan)

origins = [o for o in (os.getenv("ORIGIN1"), os.getenv("ORIGIN2")) if o]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(routes_router)
app.include_router(vehicle_router)
app.include_router(prediction_router)

@app.get("/health")
def health():
    """Job states + a real DB ping, so this is worth calling from a monitor"""
    jobs = [
        {
            "id": job.id,
            "name": job.name,
            "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
        }
        for job in scheduler.get_jobs()
    ]

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        db = "ok"
    except Exception as exc:
        db = f"error: {exc.__class__.__name__}"

    return {
        "status": "ok" if db == "ok" and scheduler.running else "degraded",
        "database": db,
        "scheduler_running": scheduler.running,
        "scheduled_jobs": jobs,
    }