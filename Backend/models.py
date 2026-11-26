#Import os, dotenv, and needed sqlalchemy 
import os

from dotenv import load_dotenv
from sqlalchemy import (Integer, String, Float, Boolean, Column, Text, SmallInteger, TIMESTAMP, ForeignKey, UniqueConstraint, text, create_engine)
from sqlalchemy.dialects.postgresql import DOUBLE_PRECISION, UUID
from sqlalchemy.orm import declarative_base, relationship
import sqlalchemy as sa

'''Use SQLAlchemy to do the following:
- enable TimescaleDB
- Create Static Tables
- Create Hyper Tables
'''
#Create Static Tables (stops, routes, trips, predictions, & alert_subscriptions)
Base = declarative_base()

class Stop(Base):
    __tablename__ = "stops"
    stop_id = Column(Text, primary_key=True)
    stop_name = Column(Text, nullable=False)
    lat = Column(DOUBLE_PRECISION)
    lon = Column(DOUBLE_PRECISION)

class Route(Base):
    __tablename__ = "routes"
    route_id = Column(Text, primary_key=True)
    short_name = Column(Text)
    long_name = Column(Text)
    route_type = Column(Integer)

    trip = relationship('Trip', back_populates='route')

class Trip(Base):
    __tablename__ = "trips"
    trip_id = Column(Text, primary_key=True)
    route_id = Column(Text, ForeignKey('routes.route_id'))
    service_id = Column(Text)
    headsign = Column(Text)
    shape_id   = Column(Text)

    route = relationship('Route', back_populates='trip')

class Prediction(Base):
    __tablename__ = "predictions"
    id = Column(Integer, primary_key=True, autoincrement=True)
    route_id = Column(Text, ForeignKey('routes.route_id'), nullable=False)
    hour_of_day = Column(SmallInteger, nullable=False)
    day_of_week = Column(SmallInteger, nullable=False)
    precip_bucket = Column(Text, nullable=False)
    temp_bucket = Column(Text, nullable=False)
    prediction_delay = Column(Integer, nullable=False)
    p10 = Column(Integer, nullable=False)
    p90 = Column(Integer, nullable=False)
    model_version = Column(Text, nullable=False)
    generated_at = Column(TIMESTAMP(timezone=True), server_default=sa.func.now())

    __table_args__ = ( UniqueConstraint("route_id", "hour_of_day", "day_of_week", "precip_bucket", "temp_bucket", "model_version", name="predictions_lookup_key"), )

    route = relationship('Route')

class AlertSubscription(Base):
    __tablename__ = "alert_subscriptions"
    id = Column(UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))
    route_id = Column(Text, ForeignKey('routes.route_id'))
    email = Column(Text, nullable=False)
    threshold_min = Column(Integer, nullable=False, default=5)
    created_at = Column(TIMESTAMP(timezone=True), server_default=sa.func.now())

    route = relationship('Route')

class Shape(Base):
    __tablename__ = "shapes"
    id = Column(Integer, primary_key=True, autoincrement=True)
    shape_id = Column(Text, nullable=False, index=True)
    lat = Column(DOUBLE_PRECISION, nullable=False)
    lon = Column(DOUBLE_PRECISION, nullable=False)
    pt_sequence = Column(Integer, nullable=False)

#Create hypertables
def init_hypertables(engine):
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaledb"))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS vehicle_positions (
                id            BIGSERIAL,
                trip_id       TEXT NOT NULL,
                route_id      TEXT,
                lat           DOUBLE PRECISION,
                lon           DOUBLE PRECISION,
                delay_seconds INT,
                recorded_at   TIMESTAMPTZ NOT NULL,
                UNIQUE (trip_id, recorded_at)
            )
        """))
        conn.execute(text("""
            SELECT create_hypertable('vehicle_positions', 'recorded_at',
                if_not_exists => TRUE)
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS delay_observations (
                id            BIGSERIAL,
                trip_id       TEXT NOT NULL,
                route_id      TEXT,
                stop_id       TEXT,
                delay_seconds INT NOT NULL,
                precip_mm     DOUBLE PRECISION DEFAULT 0,
                temp_c        DOUBLE PRECISION,
                observed_at   TIMESTAMPTZ NOT NULL,
                UNIQUE (trip_id, stop_id, observed_at)
            )
        """))
        conn.execute(text("""
            SELECT create_hypertable('delay_observations', 'observed_at',
                if_not_exists => TRUE)
        """))

        #training query filter
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_delay_obs_route_time
                ON delay_observations (route_id, observed_at DESC)
        """))
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_delay_obs_trip_stop
                ON delay_observations (trip_id, stop_id, observed_at DESC)
        """))

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS weather_observations (
                id               BIGSERIAL,
                observed_hour    TIMESTAMPTZ NOT NULL,
                temp_c           DOUBLE PRECISION,
                feels_like_c     DOUBLE PRECISION,
                precip_1h_mm     DOUBLE PRECISION DEFAULT 0,
                snow_1h_mm       DOUBLE PRECISION DEFAULT 0,
                wind_kph         DOUBLE PRECISION,
                visibility_km    DOUBLE PRECISION,
                condition        TEXT,
                is_precipitating BOOLEAN DEFAULT FALSE,
                UNIQUE (observed_hour)
            )
        """))
        conn.execute(text("""
            SELECT create_hypertable('weather_observations', 'observed_hour',
                if_not_exists => TRUE)
        """))

#set up engine
load_dotenv(dotenv_path=os.path.join(os.path.dirname(__file__), '..', '.env'), override=False)
#test its reading right file
print("DATABASE_URL starts with:", os.getenv("DATABASE_URL", "NOT SET")[:30]) 

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set in .env")

_host = DATABASE_URL.split("@")[-1].split("/")[0] if "@" in DATABASE_URL else "unknown host"
print(f"Connecting to database host: {_host}")

engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=1800, future=True) #allow poller to run for a while without dropping idle connections

#Run
def init_db(engine):
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS timescaleDB;"))
            
    Base.metadata.create_all(engine)
    init_hypertables(engine)    

    print("Database Created!")

if __name__ == "__main__":
    init_db(engine)