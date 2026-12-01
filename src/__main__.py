"""OASI-Weather Dashboard Application.

This module implements the main web dashboard for the Observatório Astronômico
do Sertão de Itaparica (OASI) weather monitoring system. It provides real-time
visualization of meteorological data from a weather station via Modbus TCP,
along with all-sky camera imagery and external weather service integrations.

The dashboard displays:
    - Current weather conditions (temperature, humidity, pressure, wind, rain)
    - Historical weather plots (configurable time ranges)
    - Wind rose visualization
    - All-sky camera live view
    - Sun/moon information (sunrise, sunset, moon phase)
    - Embedded external services (INPE satellite and forecast)

Modbus Communication:
    Weather station data is read via Modbus TCP protocol using register mappings
    defined in sigma.yaml.

Architecture:
    - Dash web framework for UI rendering and callbacks
    - Plotly for interactive charts
    - 10-second update interval for live data
    - 4-day rolling data buffer
    - Graceful degradation to offline mode on connection failure

Usage:
    Run dashboard:
        $ python -m src

Configuration:
    - config.yaml: Dashboard settings (location, time options)
    - sigma.yaml: Weather station Modbus register map (optional)
    - oculus.yaml: All-sky camera settings (optional)

Author: OASI Team
Date: 2025
"""

import dash
from dash import html, dcc, Input, Output, State
import plotly.graph_objs as go
import pandas as pd
import numpy as np
import datetime
import math
import time
import json
import re
import sqlite3
from collections import deque
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import yaml
from flask import send_file, abort, request, jsonify
from urllib import request as urlrequest, parse as urlparse
import xml.etree.ElementTree as ET
from .util import get_moon_phase, get_sun_times, get_moon_times
from .weatherstation import read_weather_station, _build_offline_row, _format_metric
from .allsky import read_allsky, get_camera_status
from .allsky_contours import CONTOUR_COLORS, CONTOUR_PERCENTILES, render_allsky_contours
from .database import WeatherDatabase, get_yearly_db_path
from .observation_conditions import (
    danger_days, evaluate_observation_conditions, in_new_moon_window, merge_observation_records,
)
import os


DEFAULT_BLACK_FRAME_URL = 'data:image/svg+xml,%3Csvg xmlns="http://www.w3.org/2000/svg" width="1" height="1"%3E%3Crect width="1" height="1" fill="%23000000"/%3E%3C/svg%3E'

HISTORY_PARAMETER_CONFIG = {
    'temperature': {'label': 'Temperatura (°C)', 'color': '#ef5c42'},
    'humidity': {'label': 'Umidade (%)', 'color': '#47b0d3'},
    'dew_point': {'label': 'Ponto de Orvalho (°C)', 'color': '#aa96e3'},
    'pressure': {'label': 'Pressão (hPa)', 'color': '#7eb8ff'},
    'wind_speed': {'label': 'Vento (m/s)', 'color': '#76d465'},
    'wind_dir': {'label': 'Direção do Vento (°)', 'color': '#7fd1b9'},
    'rain_hour': {'label': 'Chuva por Hora (mm/h)', 'color': '#4cc9f0'},
    'rain_day': {'label': 'Chuva no Dia (mm)', 'color': '#2ea8d5'},
    'rain_total': {'label': 'Chuva Total (mm)', 'color': '#1f6f8b'},
}

HISTORY_STATS_PARAMETER_LABELS = {
    'temperature': 'Temperatura (°C)',
    'humidity': 'Umidade (%)',
    'dew_point': 'Ponto de Orvalho (°C)',
    'wind_speed': 'Velocidade do Vento (m/s)',
    'wind_dir': 'Direção do Vento (°)',
    'pressure': 'Pressão (hPa)',
    'rain_min': 'Chuva por Minuto (mm)',
    'rain_hour': 'Chuva por Hora (mm/h)',
    'rain_day': 'Chuva no Dia (mm)',
    'rain_total': 'Chuva Total (mm)',
}

HISTORY_STATS_ICON_BY_PARAM = {
    'temperature': 'fa-solid fa-thermometer-half',
    'humidity': 'fa-solid fa-droplet',
    'dew_point': 'fa-solid fa-temperature-low',
    'wind_speed': 'fa-solid fa-wind',
    'wind_dir': 'fa-solid fa-compass',
    'pressure': 'fa-solid fa-gauge-high',
    'rain_min': 'fa-solid fa-cloud-rain',
    'rain_hour': 'fa-solid fa-cloud-rain',
    'rain_day': 'fa-solid fa-cloud-rain',
    'rain_total': 'fa-solid fa-cloud-rain',
}

HISTORY_STATS_COLOR_CLASS_BY_PARAM = {
    'temperature': 'color-temp',
    'humidity': 'color-humidity',
    'dew_point': 'color-dew',
    'wind_speed': 'color-wind-speed',
    'wind_dir': 'color-wind-dir',
    'pressure': 'color-location',
    'rain_min': 'color-location',
    'rain_hour': 'color-location',
    'rain_day': 'color-location',
    'rain_total': 'color-location',
}

HISTORY_NEW_MOON_WINDOW_DAYS = 15
HISTORY_HIGH_WIND_LIMIT_MS = 12.0

# ============================================================================
# Global State Variables
# ============================================================================

#: list: Rolling buffer of weather data records (max 4 days)
weather_data = []

#: list: High-frequency in-memory buffer used only for wind direction visuals
live_wind_data = []

# Actual station acquisitions, independent of dashboard callback frequency.
observation_live_data = deque()

#: WeatherDatabase: Persistent storage for weather readings
db = None

#: datetime: Timestamp of last database save
last_db_save = None

# Monotonic deadline for fixed-cadence DB saves (prevents cumulative drift).
next_db_save_monotonic = None

# Rolling delay samples (seconds) between expected and actual DB save time.
db_save_delay_samples = deque(maxlen=600)
db_save_count = 0

#: datetime: Timestamp of the last point successfully stored in the database
last_db_point_time = None

# Cached astronomical data to avoid external API call on every 1 Hz refresh
sun_times_cache_date = None
sunrise_cached = "N/D"
sunset_cached = "N/D"
sun_times_last_attempt_at = None

# Async weather acquisition state (prevents 1 Hz UI callback from blocking).
station_executor = ThreadPoolExecutor(max_workers=1)
station_future = None
latest_station_row = None
latest_station_status = "Desconectado"
latest_station_online = False
latest_station_error = None
last_station_poll = None
station_future_started_at = None
station_fail_streak = 0
station_backoff_seconds = 1.0

# Async all-sky acquisition state (prevents camera I/O from blocking callback).
allsky_executor = ThreadPoolExecutor(max_workers=1)
allsky_future = None
allsky_future_started_at = None
last_allsky_poll = None
latest_allsky_url = DEFAULT_BLACK_FRAME_URL
latest_allsky_updated_at = None
latest_allsky_error = None
allsky_fail_streak = 0
allsky_backoff_seconds = 30.0

# INPE forecast cache (used by the forecast card in the left grid)
inpe_forecast_cache = None
inpe_forecast_last_fetch = None

# Dashboard callback guard/cache to prevent interval request pileups.
dashboard_busy_until = None
dashboard_last_started_at = None
dashboard_last_completed_at = None
dashboard_last_error_at = None
dashboard_last_error = None
dashboard_cached_outputs = None
dashboard_last_duration_seconds = None
dashboard_duration_samples = deque(maxlen=180)

# Cache for long-range windows (e.g. 7d) so interval ticks do not fall back
# to the shorter in-memory retention and visually reset the selected scale.
range_cache_minutes = None
range_cache_records = []
range_cache_loaded_at = None
last_selected_minutes = 30


def _estimate_optimal_refresh_seconds():
    """Estimate a safe dashboard refresh from p95 callback duration.

    Uses a 60% target callback utilization to avoid overlap/pileups:
    interval >= p95 / 0.60
    """
    if len(dashboard_duration_samples) < 8:
        return None, None
    p95_seconds = float(np.percentile(np.array(dashboard_duration_samples), 95))
    recommended_seconds = max(3, int(np.ceil(p95_seconds / 0.60)))
    return p95_seconds, recommended_seconds

# ============================================================================
# Server and Observatory Configuration Loading
# ============================================================================

# Load dashboard configuration from YAML
config_path = os.path.join(os.path.dirname(__file__), 'config.yaml')
with open(config_path, 'r') as f:
    config = yaml.safe_load(f)

MEMORY_RETENTION_DAYS = int(config.get('IN_MEMORY_RETENTION_DAYS', 2))
MAX_PLOT_POINTS = int(config.get('MAX_PLOT_POINTS', 4000))
WEATHER_FETCH_INTERVAL_SECONDS = float(config.get('WEATHER_FETCH_INTERVAL_SECONDS', 1))
MEMORY_MAX_ROWS = int(config.get('MEMORY_MAX_ROWS', 50000))
STARTUP_PRELOAD_LATEST_ONLY = bool(config.get('STARTUP_PRELOAD_LATEST_ONLY', False))
STARTUP_LOAD_MINUTES = int(config.get('STARTUP_LOAD_MINUTES', 1440))
STARTUP_MAX_ROWS = int(config.get('STARTUP_MAX_ROWS', 20000))
DROPDOWN_QUERY_MAX_ROWS = int(config.get('DROPDOWN_QUERY_MAX_ROWS', 80000))
PLOT_TARGET_POINTS = int(config.get('PLOT_TARGET_POINTS', 1200))
INPE_UPDATE_INTERVAL_SECONDS = int(config.get('INPE_UPDATE_INTERVAL_SECONDS', 2))
INPE_FETCH_MIN_INTERVAL_SECONDS = int(config.get('INPE_FETCH_MIN_INTERVAL_SECONDS', 300))
STATION_FUTURE_TIMEOUT_SECONDS = float(config.get('STATION_FUTURE_TIMEOUT_SECONDS', 8.0))
STATION_MAX_BACKOFF_SECONDS = float(config.get('STATION_MAX_BACKOFF_SECONDS', 60.0))
ALLSKY_MIN_FETCH_INTERVAL_SECONDS = float(
    config.get(
        'ALLSKY_MIN_FETCH_INTERVAL_SECONDS',
        config.get('ALLSKY_UPDATE_INTERVAL_SECONDS', config.get('UPDATE_INTERVAL_SECONDS', 30)),
    )
)
ALLSKY_FETCH_TIMEOUT_SECONDS = float(config.get('ALLSKY_FETCH_TIMEOUT_SECONDS', 240.0))
ALLSKY_MAX_BACKOFF_SECONDS = float(config.get('ALLSKY_MAX_BACKOFF_SECONDS', 600.0))
DASHBOARD_BUSY_GUARD_SECONDS = float(config.get('DASHBOARD_BUSY_GUARD_SECONDS', 8.0))
LONG_RANGE_CACHE_REFRESH_SECONDS = int(config.get('LONG_RANGE_CACHE_REFRESH_SECONDS', 30))
OBSERVATION_MAX_GAP_SECONDS = float(config.get('OBSERVATION_MAX_GAP_SECONDS', 90))

station_backoff_seconds = WEATHER_FETCH_INTERVAL_SECONDS
allsky_backoff_seconds = ALLSKY_MIN_FETCH_INTERVAL_SECONDS

# Initialize database with yearly file pattern
db_pattern = config.get('DATABASE_PATH_PATTERN', 'weather_data_{year}.db')
db_dir = os.path.dirname(__file__)
db_path = get_yearly_db_path(db_pattern, db_dir)
db = WeatherDatabase(str(db_path))

# Load data on startup.
# Default behavior preloads recent history from DB to avoid empty startup plots.
if STARTUP_PRELOAD_LATEST_ONLY:
    latest_reading = db.get_latest_reading()
    startup_data = pd.DataFrame([latest_reading]) if latest_reading is not None else pd.DataFrame()
else:
    startup_data = db.get_readings_since(
        minutes=STARTUP_LOAD_MINUTES,
        max_rows=STARTUP_MAX_ROWS,
    )
    if startup_data.empty:
        latest_reading = db.get_latest_reading()
        if latest_reading is not None:
            startup_data = pd.DataFrame([latest_reading])

if not startup_data.empty:
    weather_data = startup_data.to_dict('records')
    if 'date' in startup_data.columns:
        last_db_point_time = pd.to_datetime(startup_data['date']).max()
#    print(f"Loaded {len(weather_data)} readings from database at {db_path}")
else:
    print(f"Starting with empty database at {db_path}")

# ============================================================================
# Dash Application Setup
# ============================================================================

# Initialize Dash
app = dash.Dash(__name__, prevent_initial_callbacks=False, update_title=None)
app.title = "OASI-Weather"


def _build_recent_month_options(month_count=24):
    """Build month dropdown options from current month backwards."""
    month_names_pt = [
        'Janeiro', 'Fevereiro', 'Marco', 'Abril', 'Maio', 'Junho',
        'Julho', 'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro'
    ]
    today = datetime.date.today().replace(day=1)
    options = []
    for offset in range(max(1, int(month_count))):
        year = today.year
        month = today.month - offset
        while month <= 0:
            month += 12
            year -= 1
        month_date = datetime.date(year, month, 1)
        options.append(
            {
                'label': f"{month_names_pt[month_date.month - 1]} / {month_date.year}",
                'value': month_date.strftime('%Y-%m'),
            }
        )
    return options


def _month_label_pt(year, month):
    month_names_pt = [
        'Janeiro', 'Fevereiro', 'Marco', 'Abril', 'Maio', 'Junho',
        'Julho', 'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro'
    ]
    return f"{month_names_pt[month - 1]} / {year}"


def _build_month_options_between(start_date, end_date):
    """Build month options between two dates (inclusive), newest first."""
    start_anchor = start_date.replace(day=1)
    end_anchor = end_date.replace(day=1)
    if end_anchor < start_anchor:
        start_anchor, end_anchor = end_anchor, start_anchor

    options = []
    current = end_anchor
    while current >= start_anchor:
        options.append(
            {
                'label': _month_label_pt(current.year, current.month),
                'value': current.strftime('%Y-%m'),
            }
        )
        if current.month == 1:
            current = datetime.date(current.year - 1, 12, 1)
        else:
            current = datetime.date(current.year, current.month - 1, 1)
    return options


def _get_db_date_bounds(db_path):
    """Return min/max dates present in weather_readings table."""
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        cursor = conn.cursor()
        cursor.execute("SELECT MIN(timestamp), MAX(timestamp) FROM weather_readings")
        row = cursor.fetchone()
        conn.close()
        if not row or row[0] is None or row[1] is None:
            return None, None
        min_date = pd.to_datetime(row[0]).date()
        max_date = pd.to_datetime(row[1]).date()
        return min_date, max_date
    except Exception:
        return None, None


def _shift_month_value(month_value, delta):
    """Shift a YYYY-MM month string by delta months."""
    base = datetime.datetime.strptime(month_value, '%Y-%m').date().replace(day=1)
    month = base.month + int(delta)
    year = base.year
    while month > 12:
        month -= 12
        year += 1
    while month < 1:
        month += 12
        year -= 1
    return f"{year:04d}-{month:02d}"


def _nearest_cardinal_8(angle_degrees):
    """Return nearest 8-point cardinal for an angle in degrees."""
    try:
        angle = float(angle_degrees) % 360.0
    except (TypeError, ValueError):
        return 'N/D'

    cardinals = ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW']
    idx = int((angle + 22.5) // 45) % len(cardinals)
    return cardinals[idx]


def _moon_phase_angle_degrees(date_value):
    """Return moon phase angle in degrees for a given date (0=new moon)."""
    day_dt = datetime.datetime.combine(date_value, datetime.time(12, 0, 0))
    j2000 = datetime.datetime(2000, 1, 1, 12, 0, 0)
    delta = (day_dt - j2000).total_seconds() / 86400.0

    solar_long = 280.466 + 0.9856474 * delta
    solar_anomaly = math.radians((357.528 + 0.9856003 * delta) % 360)
    lambda_sun = solar_long + 1.915 * math.sin(solar_anomaly) + 0.020 * math.sin(2 * solar_anomaly)

    lunar_long = 218.316 + 13.176396 * delta
    lunar_anomaly = math.radians((134.963 + 13.064993 * delta) % 360)
    lambda_moon = lunar_long + 6.289 * math.sin(lunar_anomaly)

    return (lambda_moon - lambda_sun) % 360


def _is_within_new_moon_window(date_value, total_window_days=HISTORY_NEW_MOON_WINDOW_DAYS):
    """Return True when date is inside a centered new-moon window.

    A 15-day window means +-7 days around new moon (inclusive).
    """
    synodic_month_days = 29.530588853
    half_window_days = max(0, int(total_window_days) // 2)
    phase_angle = _moon_phase_angle_degrees(date_value)
    phase_days = (phase_angle / 360.0) * synodic_month_days
    distance_to_new_moon = min(phase_days, synodic_month_days - phase_days)
    return distance_to_new_moon <= half_window_days


history_db_min_date, history_db_max_date = _get_db_date_bounds(db_path)
if history_db_min_date is None or history_db_max_date is None:
    history_default_end = datetime.date.today()
    history_default_start = history_default_end.replace(day=1)
else:
    history_default_end = history_db_max_date
    history_default_start = history_db_min_date

HISTORY_MONTH_OPTIONS = _build_month_options_between(history_default_start, history_default_end)
history_default_month_value = HISTORY_MONTH_OPTIONS[0]['value'] if HISTORY_MONTH_OPTIONS else history_default_start.strftime('%Y-%m')


@app.server.after_request
def disable_dash_bundle_cache(response):
    """Prevent stale frontend bundles that can cause ChunkLoadError after restarts."""
    path = request.path or ""
    if path.startswith('/_dash-component-suites/') or path in {
        '/_dash-layout',
        '/_dash-dependencies',
        '/_dash-update-component',
    }:
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response


@app.server.route('/allsky/latest.jpg')
def serve_allsky_latest():
    """Serve latest all-sky image from data directory (outside assets)."""
    latest_path = os.path.join(os.path.dirname(__file__), 'data', 'allsky', 'latest.jpg')
    if not os.path.exists(latest_path):
        abort(404)
    return send_file(latest_path, mimetype='image/jpeg', max_age=0, conditional=True)


@app.server.route('/allsky/<path:filename>')
def serve_allsky_asset(filename):
    """Serve all-sky static assets from src/data/allsky safely."""
    allsky_dir = os.path.join(os.path.dirname(__file__), 'data', 'allsky')
    asset_path = os.path.normpath(os.path.join(allsky_dir, filename))
    allsky_dir_norm = os.path.normpath(allsky_dir)
    if not asset_path.startswith(allsky_dir_norm):
        abort(404)
    if not os.path.exists(asset_path):
        abort(404)
    return send_file(asset_path, mimetype='image/jpeg', max_age=0, conditional=True)


@app.server.route('/_favicon.ico')
@app.server.route('/favicon.ico')
def serve_custom_favicon():
    """Serve the project logo as favicon, overriding Dash default icon."""
    favicon_path = os.path.join(os.path.dirname(__file__), 'assets', 'logo_impacton_round.png')
    if not os.path.exists(favicon_path):
        abort(404)
    response = send_file(favicon_path, mimetype='image/png', max_age=0, conditional=True)
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@app.server.route('/healthz')
def healthz():
    """Lightweight runtime health snapshot for monitoring and watchdogs."""
    now = datetime.datetime.now()

    def _age_seconds(value):
        if value is None:
            return None
        try:
            return int((now - value).total_seconds())
        except Exception:
            return None

    payload = {
        'time': now.isoformat(),
        'station_online': bool(latest_station_online),
        'station_fail_streak': int(station_fail_streak),
        'station_backoff_seconds': float(station_backoff_seconds),
        'station_last_poll_age_seconds': _age_seconds(last_station_poll),
        'allsky_fail_streak': int(allsky_fail_streak),
        'allsky_backoff_seconds': float(allsky_backoff_seconds),
        'allsky_last_update_age_seconds': _age_seconds(latest_allsky_updated_at),
        'dashboard_busy': bool(dashboard_busy_until is not None and now < dashboard_busy_until),
        'dashboard_last_started_age_seconds': _age_seconds(dashboard_last_started_at),
        'dashboard_last_completed_age_seconds': _age_seconds(dashboard_last_completed_at),
        'dashboard_last_error': dashboard_last_error,
        'dashboard_last_error_age_seconds': _age_seconds(dashboard_last_error_at),
        'dashboard_last_duration_seconds': (
            round(float(dashboard_last_duration_seconds), 3)
            if dashboard_last_duration_seconds is not None
            else None
        ),
        'dashboard_samples_count': int(len(dashboard_duration_samples)),
    }

    p95_seconds, recommended_seconds = _estimate_optimal_refresh_seconds()
    payload['dashboard_p95_duration_seconds'] = (
        round(float(p95_seconds), 3) if p95_seconds is not None else None
    )
    payload['dashboard_recommended_refresh_seconds'] = recommended_seconds
    return jsonify(payload)

# 
app.index_string = '''
<!DOCTYPE html>
<html>
    <head>
        {%metas%}
        <title>OASI-Weather</title>
        <link rel="icon" type="image/png" href="assets/logo_impacton_round.png?v=20260313">
        <link rel="shortcut icon" type="image/png" href="assets/logo_impacton_round.png?v=20260313">
        {%css%}
        <link href="https://fonts.googleapis.com/css2?family=DM+Sans:ital,opsz,wght@0,9..40,300;0,9..40,400;0,9..40,500;0,9..40,600;0,9..40,700;1,9..40,300&display=swap" rel="stylesheet">
        <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.0/css/all.min.css">
        <style>
            body {
                background-color: #000000 !important;
            }
        </style>
    </head>
    <body>
        {%app_entry%}
        <footer>
            {%config%}
            {%scripts%}
            {%renderer%}
        </footer>
    </body>
</html>
'''

# ----------- Layout ----------- #
app.layout = html.Div(
    className="main-container",
    children=[
        dcc.Location(id='url', refresh=False),
        dcc.Store(id='observation-status'),
        html.Div([
            dcc.Link('Tempo Real', href='/', id='nav-link-live', className='page-nav-link'),
            dcc.Link('Histórico', href='/history', id='nav-link-history', className='page-nav-link'),
        ], className='page-nav-bar'),

        html.Div(id='dashboard-page', children=[
        # ----------- Header: Logo, Title, Status ----------- #
        html.Div([
            html.Div([
                # Logo on the left
                html.A(
                    html.Img(
                        src='/assets/logo-impacton_round.png',
                        className="logo-img"
                    ),
                    href='https://www.gov.br/observatorio/pt-br/assuntos/areas-de-atuacao/astronomia-e-astrofisica/oasi/impacton',
                    target='_blank',
                    rel='noopener noreferrer'
                ),
                # Title and subtitle in the center
                html.Div([
                    html.H1(
                        "Observatório Astronômico do Sertão de Itaparica",
                        className="header-title"
                    ),
                    html.H3(
                        "Estação Meteorológica e Câmera de Todo o Céu",
                        className="header-title"
                    ),
                    html.Div([
                        html.I(className="fa-solid fa-location-dot location-icon"),
                        html.Span("8° 47' 32,1\" S, 38° 41' 18,7\" O, 390 m", className="location-text")
                    ], className="header-location")
                ], className="header-title"),
                # Logo ON on the right
                html.A(
                    html.Img(
                        src='/assets/logo-on_round.png',
                        className="logo-on-img"
                    ),
                    href='https://on.br',
                    target='_blank',
                    rel='noopener noreferrer'
                )
            ], className="header")
        ], className="header-bar"),

        # ----------- Status Row ----------- #
        html.Div([
            html.Div(
                id='loop-status',
                className="loop-status-box",
                children=[
                    html.Div('Estação Meteorológica: carregando...', id='loop-active-indicator'),
                    html.Div('Câmera de todo céu: carregando...', id='camera-status-indicator')
                ]
            )
        ], className="status-row"),

        # ----------- Main Row: 50/50 Split ----------- #
        html.Div([
            # Left half: 3-row grid
            html.Div([
                # Row 1: Weather conditions and wind rose
                html.Div([
                    html.Div(id='info-box', className="info-box"),
                    html.Div([
                        html.I(className='fa-solid fa-volume-high info-icon', **{'aria-hidden': 'true'}),
                        html.Button('Off', id='observation-buzzer-toggle', n_clicks=0,
                                    className='observation-buzzer-button',
                                    **{'aria-pressed': 'false', 'aria-label': 'Alerta sonoro'}),
                        html.Span('', id='observation-buzzer-feedback', role='status'),
                    ], className='observation-buzzer-controls'),
                ], className="grid-card info-box-container"),
                html.Div([
                    dcc.Graph(
                        id='wind-rose-plot',
                        className='wind-plot-graph',
                        config={'displayModeBar': False, 'responsive': True}
                    )
                ], className="grid-card wind-card"),
                # Row 2: Astronomical information (spans both columns)
                html.Div([
                    html.Div(id='astro-info-box', className="astro-info-box")
                ], className="grid-card astro-card"),
                # Row 3: INPE forecast and INPE satellite
                html.Div([
                    html.Div(
                        id='inpe-forecast-box',
                        className='inpe-forecast-wrapper',
                        children=html.Span('Carregando previsao CPTEC/INPE...')
                    )
                ], className="grid-card iframe-card"),
                html.Div([
                    html.Iframe(
                        id='inpe-iframe',
                        src="https://www.cptec.inpe.br/dsat/?product=true_color_ch13_dsa&product_opacity=1&date=now&zoom=6&x=4501.7596&y=3177.0654&animate=true&t=350.00",
                        className="inpe-iframe"
                    )
                ], className="grid-card iframe-card")
            ], className="left-half left-grid"),
            # Right half: all-sky image
            html.Div([
                html.Div([
                    html.Div(
                        id='last-update-time',
                        className='allsky-timestamp'
                    ),
                    dcc.Store(id='allsky-source', data=DEFAULT_BLACK_FRAME_URL),
                    html.Img(
                        id='all-sky-img',
                        src='data:image/svg+xml,%3Csvg xmlns="http://www.w3.org/2000/svg" width="1" height="1"%3E%3Crect width="1" height="1" fill="%23000000"/%3E%3C/svg%3E',
                        className='all-sky-img',
                        style={'filter': 'brightness(100%)'}
                    ),
                    html.Div([
                        html.Div([
                            html.Div([
                                html.Label('Brilho:', className='brightness-label'),
                                dcc.Slider(
                                    id='brightness-slider',
                                    min=5,
                                    max=1000,
                                    step=25,
                                    value=500,
                                    marks={
                                        # 50: {'label': '50%', 'style': {'color': '#eef4fa'}},
                                        100: {'label': '100%', 'style': {'color': '#eef4fa'}},
                                        # 150: {'label': '150%', 'style': {'color': '#eef4fa'}},
                                        # 200: {'label': '200%', 'style': {'color': '#eef4fa'}},
                                        # 250: {'label': '250%', 'style': {'color': '#eef4fa'}},
                                        300: {'label': '300%', 'style': {'color': '#eef4fa'}},
                                        # 350: {'label': '350%', 'style': {'color': '#eef4fa'}},
                                        # 400: {'label': '400%', 'style': {'color': '#eef4fa'}},
                                        # 450: {'label': '450%', 'style': {'color': '#eef4fa'}},
                                        500: {'label': '500%', 'style': {'color': '#eef4fa'}},
                                        # 600: {'label': '600%', 'style': {'color': '#eef4fa'}},
                                        700: {'label': '700%', 'style': {'color': '#eef4fa'}},
                                        # 800: {'label': '800%', 'style': {'color': '#eef4fa'}},
                                        900: {'label': '900%', 'style': {'color': '#eef4fa'}},
                                        # 1000: {'label': '1000%', 'style': {'color': '#eef4fa'}},
                                    },
                                )
                            ], className='allsky-brightness-slider'),
                            html.Div([
                                html.Span('Contornos:', className='brightness-label'),
                                html.Button('Off', id='allsky-contours-toggle',
                                            n_clicks=0, disabled=True,
                                            className='allsky-contours-button',
                                            **{'aria-pressed': 'false', 'aria-label': 'Contornos'}),
                            ], className='allsky-contours-switch'),
                        ], className='allsky-controls-row'),
                        html.Div(id='allsky-contours-legend', className='allsky-contours-legend',
                                 role='status'),
                    ], className='brightness-control')
                ], className='all-sky-container')
            ], className='right-half'),
        ], className="main-row"),

        # ----------- Divider Line ----------- #
        html.Hr(className="hr-divider"),

        # ----------- Bottom Container: Time Selector + Plots ----------- #
        html.Div([
            # ----------- Time Selector (above plots) ----------- #
            html.Div([
                html.Div([
                    html.Label("Escala de tempo:", className="time-selector-label"),
                    dcc.Dropdown(
                        id='time-range-dropdown',
                        options=[
                            {'label': k, 'value': v} for k, v in config['TIME_OPTIONS'].items()
                        ],
                        value=30,
                        searchable=False,
                        clearable=False,
                        persistence=True,
                        persistence_type='local',
                        className="time-selector-dropdown"
                    )
                ], className="time-selector-box"),
            ], className="time-selector-container"),

            # ----------- Plots Row ----------- #
            html.Div([
                # Left column: temperature and pressure
                html.Div([
                    dcc.Graph(id='temperature-plot', className='plot-graph'),
                    dcc.Graph(id='pressure-plot', className='plot-graph'),
                ], className="plot-col"),
                # Center column: humidity and rain
                html.Div([
                    dcc.Graph(id='humidity-plot', className='plot-graph'),
                    dcc.Graph(id='dew-point-plot', className='plot-graph'),
                ], className="plot-col"),
                # Right column: wind speed and wind direction
                html.Div([
                    dcc.Graph(id='wind-speed-plot', className='plot-graph'),
                    dcc.Graph(id='wind-dir-plot', className='plot-graph'),
                ], className="plot-col"),
            ], className="plots-row"),
            html.Div(
                id='plot-last-update',
                className='plot-last-update',
                children='Ultima atualizacao: --/--/---- --:--:--'
            ),
            html.Div(
                className='plot-update-frequency',
                children=f"Frequencia de atualizacao dos plots: a cada {int(config.get('DATABASE_SAVE_INTERVAL_SECONDS', 600))} s"
            ),
        ], className="bottom-container"),

        # ----------- Observation Condition Rules (Above Footer) ----------- #
        html.Div([
            html.H4("Condições de Observação", className='obs-criteria-title'),
            html.Div([
                html.Div([
                    html.Span('', className='obs-chip obs-chip-good'),
                    html.Div([
                        html.Span("Boas:"),
                        html.Ul([
                            html.Li([
                                html.I(className='fa-solid fa-wind obs-criteria-icon obs-criteria-icon-good'),
                                "Menos de três medições de vento ≥ 12 m/s (30 min)"
                            ]),
                            html.Li([
                                html.I(className='fa-solid fa-cloud-rain obs-criteria-icon obs-criteria-icon-good'),
                                "Soma das leituras de chuva horária (3 h) = 0"
                            ]),
                            html.Li([
                                html.I(className='fa-solid fa-temperature-low obs-criteria-icon obs-criteria-icon-good'),
                                "Todas as temperaturas (30 min) > ponto de orvalho + 3°C"
                            ]),
                        ])
                    ])
                ], className='obs-criteria-item'),
                html.Div([
                    html.Span('', className='obs-chip obs-chip-bad'),
                    html.Div([
                        html.Span("Ruins:"),
                        html.Ul([
                            html.Li([
                                html.I(className='fa-solid fa-wind obs-criteria-icon obs-criteria-icon-bad'),
                                "Três ou mais medições de vento ≥ 12 m/s (30 min)"
                            ]),
                            html.Li([
                                html.I(className='fa-solid fa-cloud-rain obs-criteria-icon obs-criteria-icon-bad'),
                                "Soma das leituras de chuva horária (3 h) > 0"
                            ]),
                            html.Li([
                                html.I(className='fa-solid fa-temperature-low obs-criteria-icon obs-criteria-icon-bad'),
                                "Qualquer temperatura (30 min) ≤ ponto de orvalho + 3°C"
                            ]),
                        ])
                    ])
                ], className='obs-criteria-item'),
                html.Div([
                    html.I(className='fa-solid fa-triangle-exclamation obs-criteria-icon obs-criteria-icon-bad'),
                    html.Div([
                        html.Span("Perigo (qualquer condição):"),
                        html.Ul([
                            html.Li([
                                html.I(className='fa-solid fa-cloud-rain obs-criteria-icon obs-criteria-icon-bad'),
                                "Qualquer leitura de chuva horária (1 h) > 7,6 mm"
                            ]),
                            html.Li([
                                html.I(className='fa-solid fa-temperature-low obs-criteria-icon obs-criteria-icon-bad'),
                                "Qualquer temperatura (1 h) = ponto de orvalho"
                            ]),
                        ])
                    ])
                ], className='obs-criteria-item'),
                html.Div([
                    html.Div([
                        html.Span('', className='obs-chip obs-chip-medium'),
                        html.Div([
                            html.Span("Sem dados:"),
                            html.Ul([
                                html.Li([
                                    html.I(className='fa-solid fa-eye obs-criteria-icon obs-criteria-icon-na'),
                                    "Dados indisponíveis ou cobertura insuficiente"
                                ]),
                            ])
                        ])
                    ], className='obs-criteria-item'),
                    html.Div([
                        html.Span('', className='obs-chip obs-chip-na'),
                        html.Div([
                            html.Span("Fora da janela:"),
                            html.Ul([
                                html.Li([
                                    html.I(className='fa-solid fa-eye obs-criteria-icon obs-criteria-icon-na'),
                                    "Dia ou noite fora da janela de lua nova"
                                ]),
                            ])
                        ])
                    ], className='obs-criteria-item'),
                ], className='obs-criteria-status-group'),
            ], className='obs-criteria-grid')
        ], className='obs-criteria-container'),

        # ----------- Interval for Updates ----------- #
        dcc.Interval(
            id='clock-interval',
            interval=max(1, int(config.get('UPDATE_INTERVAL_SECONDS', 2))) * 1000,
            n_intervals=0
        ),
        dcc.Interval(
            id='allsky-interval',
            interval=config.get('ALLSKY_UPDATE_INTERVAL_SECONDS', config['UPDATE_INTERVAL_SECONDS']) * 1000,
            n_intervals=0
        ),
        dcc.Interval(
            id='inpe-interval',
            interval=max(1, INPE_UPDATE_INTERVAL_SECONDS) * 1000,
            n_intervals=0
        ),

        # ----------- Footer ----------- #
        html.Footer([
            html.Div("OASI-Weather | Observatório Nacional", className='footer-main'),
            html.Div([
                html.A("GitHub", href='https://github.com', target='_blank', rel='noopener noreferrer', className='footer-link'),
                html.Span(" • ", className='footer-sep'),
                html.A("Projeto IMPACTON", href='https://www.gov.br/observatorio/pt-br/assuntos/areas-de-atuacao/astronomia-e-astrofisica/oasi/impacton', target='_blank', rel='noopener noreferrer', className='footer-link'),
                html.Span(" • ", className='footer-sep'),
                html.A("on.br", href='https://on.br', target='_blank', rel='noopener noreferrer', className='footer-link'),
                html.Span(" • ", className='footer-sep'),
                html.A("MCTI", href='https://www.gov.br/mcti/pt-br', target='_blank', rel='noopener noreferrer', className='footer-link'),
            ], className='footer-links')
        ], className="footer")

        ]),

        html.Div(
            id='history-page',
            className='history-page',
            style={'display': 'none'},
            children=[
                html.Div([
                    html.Div([
                        html.A(
                            html.Img(
                                src='/assets/logo-impacton_round.png',
                                className="logo-img"
                            ),
                            href='https://www.gov.br/observatorio/pt-br/assuntos/areas-de-atuacao/astronomia-e-astrofisica/oasi/impacton',
                            target='_blank',
                            rel='noopener noreferrer'
                        ),
                        html.Div([
                            html.H1(
                                "Observatório Astronômico do Sertão de Itaparica",
                                className="header-title"
                            ),
                            html.H3(
                                "Estação Meteorológica e Câmera de Todo o Céu",
                                className="header-title"
                            ),
                            html.Div([
                                html.I(className="fa-solid fa-location-dot location-icon"),
                                html.Span("8° 47' 32,1\" S, 38° 41' 18,7\" O, 390 m", className="location-text")
                            ], className="header-location")
                        ], className="header-title"),
                        html.A(
                            html.Img(
                                src='/assets/logo-on_round.png',
                                className="logo-on-img"
                            ),
                            href='https://on.br',
                            target='_blank',
                            rel='noopener noreferrer'
                        )
                    ], className="header")
                ], className="header-bar"),

                html.Div([
                    html.H3('Histórico Meteorológico', className='history-title'),
                    html.P(
                        'Explore séries temporais, calendário mensal de aquisição e estatísticas dos dados.',
                        className='history-subtitle'
                    ),
                ], className='history-header'),

                html.Div([
                    html.Div([
                        html.Div([
                            html.Label('Início:', className='history-label'),
                            dcc.DatePickerSingle(
                                id='history-start-date',
                                date=history_default_start,
                                min_date_allowed=history_db_min_date,
                                max_date_allowed=history_db_max_date,
                                display_format='DD/MM/YYYY',
                                className='history-date-picker history-start-date-picker'
                            ),
                        ], className='history-overview-control-group'),
                        html.Div([
                            dcc.Checklist(
                                id='history-end-enabled',
                                options=[
                                    {'label': 'Fim', 'value': 'enabled'},
                                ],
                                value=['enabled'],
                                className='history-end-mode-toggle',
                                inline=True,
                            ),
                            dcc.DatePickerSingle(
                                id='history-end-date',
                                date=history_default_end,
                                min_date_allowed=history_db_min_date,
                                max_date_allowed=history_db_max_date,
                                display_format='DD/MM/YYYY',
                                className='history-date-picker history-end-date-picker'
                            ),
                        ], className='history-overview-control-group'),
                        html.Div([
                            html.Label('Parâmetros para visualização e exportação:', className='history-label'),
                            dcc.Dropdown(
                                id='history-parameters-dropdown',
                                options=[
                                    {'label': item['label'], 'value': key}
                                    for key, item in HISTORY_PARAMETER_CONFIG.items()
                                ],
                                value=list(HISTORY_PARAMETER_CONFIG.keys()),
                                multi=True,
                                clearable=False,
                                className='history-parameters-dropdown history-export-params-dropdown'
                            ),
                            html.Button('Exportar CSV', id='history-export-button', n_clicks=0, className='history-export-button history-export-button-inline'),
                        ], className='history-overview-control-group history-overview-export-group'),
                    ], className='history-card history-overview-controls-card'),

                    html.Div([
                        html.Div([
                            html.H4('Estatísticas do Período', id='history-stats-heading', className='history-stats-title'),
                        ], className='history-stats-head'),
                        html.Div(id='history-stats-table-content'),
                        html.Div([
                            dcc.Dropdown(
                                id='history-stats-mode',
                                options=[
                                    {'label': 'Mín / Máx', 'value': 'minmax'},
                                    {'label': 'Média +-', 'value': 'meanstd'},
                                    {'label': 'Mediana + MAD', 'value': 'medianmad'},
                                ],
                                value='meanstd',
                                clearable=False,
                                searchable=False,
                                className='history-stats-mode-dropdown history-stats-mode-dropdown-compact'
                            ),
                        ], className='history-stats-mode-footer')
                    ], className='history-card history-stats-card'),
                    html.Div([
                        html.Div([
                            html.Div([
                                html.Button('◀', id='history-month-prev', n_clicks=0, className='history-month-nav-btn'),
                                dcc.Dropdown(
                                    id='history-month-selector',
                                    options=HISTORY_MONTH_OPTIONS,
                                    value=history_default_month_value,
                                    clearable=False,
                                    searchable=False,
                                    className='history-month-dropdown'
                                ),
                                html.Button('▶', id='history-month-next', n_clicks=0, className='history-month-nav-btn'),
                            ], className='history-month-nav-row'),
                        ], className='history-calendar-month-controls'),
                        dcc.Graph(
                            id='history-calendar-plot',
                            className='history-calendar-graph',
                            config={'responsive': False},
                            style={'height': '386px', 'minHeight': '386px', 'maxHeight': '386px'}
                        ),
                        html.Div([
                            html.Span([
                                html.Span('\uf753', className='history-calendar-legend-icon history-calendar-legend-icon-moon'),
                                ' Janela Observacional'
                            ], className='history-calendar-legend-item'),
                            html.Span([
                                html.Span('\uf73d', className='history-calendar-legend-icon history-calendar-legend-icon-rain'),
                                ' Chuva'
                            ], className='history-calendar-legend-item'),
                            html.Span([
                                html.Span('\uf72e', className='history-calendar-legend-icon history-calendar-legend-icon-wind'),
                                ' Vento Alto'
                            ], className='history-calendar-legend-item'),
                            html.Span([
                                html.Span('\uf043', className='history-calendar-legend-icon history-calendar-legend-icon-dew'),
                                ' Orvalho'
                            ], className='history-calendar-legend-item'),
                            html.Span([
                                html.Span('\uf071', className='history-calendar-legend-icon history-calendar-legend-icon-danger'),
                                ' Perigo'
                            ], className='history-calendar-legend-item',
                               title='Chuva horária > 7,6 mm ou temperatura igual ao ponto de orvalho'),
                        ], className='history-calendar-legend-row')
                    ], className='history-card history-calendar-card'),
                ], className='history-overview-row'),

                html.Div([
                    html.Div([
                        html.Div([
                            html.Label('Estratégia de amostragem:', className='history-label'),
                            dcc.Dropdown(
                                id='history-sampling-strategy',
                                options=[
                                    {'label': 'Aleatório', 'value': 'random'},
                                    {'label': 'Min/Max locais', 'value': 'local_minmax'},
                                    {'label': 'Mediana local', 'value': 'local_median'},
                                    {'label': 'Uniforme', 'value': 'uniform'},
                                ],
                                value='uniform',
                                clearable=False,
                                searchable=False,
                                className='history-sampling-dropdown'
                            ),
                        ], className='history-sampling-item'),
                        html.Div([
                            html.Label('Número de pontos:', className='history-label'),
                            dcc.Input(
                                id='history-sampling-points',
                                type='number',
                                min=50,
                                max=MAX_PLOT_POINTS,
                                step=50,
                                value=min(MAX_PLOT_POINTS, PLOT_TARGET_POINTS),
                                className='history-sampling-points-input'
                            ),
                        ], className='history-sampling-item history-sampling-item-small'),
                    ], className='history-sampling-controls'),

                    html.Div([
                        html.Div([
                            dcc.Graph(id='history-temperature-plot', className='plot-graph'),
                            dcc.Graph(id='history-pressure-plot', className='plot-graph'),
                        ], className='plot-col'),
                        html.Div([
                            dcc.Graph(id='history-humidity-plot', className='plot-graph'),
                            dcc.Graph(id='history-dew-point-plot', className='plot-graph'),
                        ], className='plot-col'),
                        html.Div([
                            dcc.Graph(id='history-wind-speed-plot', className='plot-graph'),
                            dcc.Graph(id='history-wind-dir-plot', className='plot-graph'),
                        ], className='plot-col'),
                    ], className='plots-row'),

                    html.Div(id='history-sampling-info', className='plot-update-frequency')
                ], className='history-card'),

                html.Footer([
                    html.Div("OASI-Weather | Observatório Nacional", className='footer-main'),
                    html.Div([
                        html.A("GitHub", href='https://github.com', target='_blank', rel='noopener noreferrer', className='footer-link'),
                        html.Span(" • ", className='footer-sep'),
                        html.A("Projeto IMPACTON", href='https://www.gov.br/observatorio/pt-br/assuntos/areas-de-atuacao/astronomia-e-astrofisica/oasi/impacton', target='_blank', rel='noopener noreferrer', className='footer-link'),
                        html.Span(" • ", className='footer-sep'),
                        html.A("on.br", href='https://on.br', target='_blank', rel='noopener noreferrer', className='footer-link'),
                        html.Span(" • ", className='footer-sep'),
                        html.A("MCTI", href='https://www.gov.br/mcti/pt-br', target='_blank', rel='noopener noreferrer', className='footer-link'),
                    ], className='footer-links')
                ], className="footer"),

                dcc.Download(id='history-export-download'),
            ]
        )
    ]
)

# ============================================================================
# Dashboard Callbacks
# ============================================================================


def _get_cached_sun_times():
    """Return sunrise/sunset with lightweight daily cache.

    At 1 Hz UI updates, querying the sunrise API every callback can block
    dashboard rendering. This cache refreshes once per day.
    """
    global sun_times_cache_date, sunrise_cached, sunset_cached, sun_times_last_attempt_at
    now_local = datetime.datetime.now()
    today = now_local.date()
    retry_seconds = int(config.get('SUN_TIMES_RETRY_SECONDS', 300))

    needs_daily_refresh = (sun_times_cache_date != today)
    cache_invalid = (sunrise_cached in (None, 'N/D')) or (sunset_cached in (None, 'N/D'))
    retry_due = (
        sun_times_last_attempt_at is None
        or (now_local - sun_times_last_attempt_at).total_seconds() >= retry_seconds
    )

    if needs_daily_refresh or (cache_invalid and retry_due):
        sun_times_last_attempt_at = now_local
        sunrise_new, sunset_new = get_sun_times(config['LATITUDE'], config['LONGITUDE'])
        # Keep last valid values when API call fails temporarily.
        if sunrise_new != 'N/D' and sunset_new != 'N/D':
            sunrise_cached, sunset_cached = sunrise_new, sunset_new
        elif sunrise_cached in (None, 'N/D') or sunset_cached in (None, 'N/D'):
            sunrise_cached, sunset_cached = 'N/D', 'N/D'
        sun_times_cache_date = today
    return sunrise_cached or 'N/D', sunset_cached or 'N/D'


def _compute_daytime_state(sunrise, sunset):
    """Return True (day), False (night), or None (unknown)."""
    if sunrise == 'N/D' or sunset == 'N/D':
        return None

    def _parse_local_time(value):
        for fmt in ('%H:%M:%S', '%H:%M'):
            try:
                return datetime.datetime.strptime(value, fmt).time()
            except ValueError:
                continue
        return None

    sunrise_time = _parse_local_time(sunrise)
    sunset_time = _parse_local_time(sunset)
    if sunrise_time is None or sunset_time is None:
        return None

    tz_local = datetime.timezone(datetime.timedelta(hours=-3))
    now_local = datetime.datetime.now(tz_local)
    sunrise_dt = datetime.datetime.combine(now_local.date(), sunrise_time, tzinfo=tz_local)
    sunset_dt = datetime.datetime.combine(now_local.date(), sunset_time, tzinfo=tz_local)

    if sunset_dt <= sunrise_dt:
        sunset_dt += datetime.timedelta(days=1)

    if now_local < sunrise_dt:
        sunrise_dt -= datetime.timedelta(days=1)
        sunset_dt -= datetime.timedelta(days=1)

    return sunrise_dt <= now_local <= sunset_dt


def _start_station_fetch(station_config_path):
    """Submit a non-blocking weather station read if worker is idle."""
    global station_future, last_station_poll, station_future_started_at
    if station_future is None:
        station_future = station_executor.submit(read_weather_station, station_config_path)
        last_station_poll = datetime.datetime.now()
        station_future_started_at = last_station_poll


def _reset_station_executor():
    """Replace the station worker when an in-flight poll gets stuck."""
    global station_executor, station_future, station_future_started_at

    old_executor = station_executor
    station_executor = ThreadPoolExecutor(max_workers=1)
    station_future = None
    station_future_started_at = None

    try:
        old_executor.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        # Older Python may not support cancel_futures.
        old_executor.shutdown(wait=False)


def _persist_reading(row, now):
    """Insert a reading in the DB and mirror it into the in-memory cache."""
    global weather_data, last_db_save, last_db_point_time
    try:
        inserted_id = db.insert_reading(row)
    except Exception as e:
        print(f"Warning: Failed to save to database: {e}")
        return
    if inserted_id is None:
        return
    last_db_save = now
    last_db_point_time = pd.to_datetime(row['date'])
    cutoff = now - datetime.timedelta(days=MEMORY_RETENTION_DAYS)
    # Build a new list and rebind so concurrent readers never see a partial list.
    updated = [r for r in weather_data if r['date'] >= cutoff]
    updated.append(row)
    weather_data = updated[-MEMORY_MAX_ROWS:]


def _acquisition_loop():
    """Poll the station every WEATHER_FETCH_INTERVAL_SECONDS and persist a
    reading every DATABASE_SAVE_INTERVAL_SECONDS, regardless of any client."""
    global latest_station_row, latest_station_status, latest_station_online
    global latest_station_error, station_fail_streak, station_backoff_seconds
    global station_future, station_future_started_at
    global next_db_save_monotonic, db_save_delay_samples, db_save_count
    global observation_live_data

    station_config = config.get('WEATHER_STATION_CONFIG', 'sigma.yaml')
    if not os.path.isabs(station_config):
        station_config = os.path.join(os.path.dirname(__file__), station_config)

    while True:
        loop_started = time.monotonic()
        try:
            save_interval = max(1, int(config.get('DATABASE_SAVE_INTERVAL_SECONDS', 30)))
            if next_db_save_monotonic is None:
                next_db_save_monotonic = loop_started + save_interval

            _start_station_fetch(station_config)
            future = station_future
            try:
                row = future.result(timeout=STATION_FUTURE_TIMEOUT_SECONDS)
                latest_station_row = row
                latest_station_online = bool(row.get('station_online', True))
                latest_station_status = "Conectado" if latest_station_online else "Desconectado"
                latest_station_error = None
                station_fail_streak = 0
                station_backoff_seconds = WEATHER_FETCH_INTERVAL_SECONDS
                station_future = None
                station_future_started_at = None
            except Exception as e:
                timed_out = isinstance(e, FuturesTimeoutError)
                latest_station_row = None
                latest_station_online = False
                latest_station_status = "Desconectado"
                latest_station_error = (
                    f"Leitura da estacao excedeu {STATION_FUTURE_TIMEOUT_SECONDS:.1f}s; reiniciando polling"
                    if timed_out else str(e)
                )
                station_fail_streak += 1
                station_backoff_seconds = min(
                    STATION_MAX_BACKOFF_SECONDS,
                    WEATHER_FETCH_INTERVAL_SECONDS * (2 ** min(station_fail_streak, 6)),
                )
                if timed_out:
                    _reset_station_executor()
                else:
                    station_future = None
                    station_future_started_at = None

            now = datetime.datetime.now()
            observation_row = dict(latest_station_row) if latest_station_row is not None else _build_offline_row(now)
            observation_live_data.append(observation_row)
            while observation_live_data and observation_live_data[0]['date'] < now - datetime.timedelta(hours=1):
                observation_live_data.popleft()
            now_mono = time.monotonic()
            if now_mono >= next_db_save_monotonic:
                delay_seconds = max(0.0, now_mono - next_db_save_monotonic)
                if latest_station_row is not None:
                    row_to_save = dict(latest_station_row)
                    row_to_save['date'] = now
                else:
                    row_to_save = _build_offline_row(now)
                _persist_reading(row_to_save, now)

                if last_db_save == now:
                    db_save_count += 1
                    db_save_delay_samples.append(delay_seconds)
                    while next_db_save_monotonic <= now_mono:
                        next_db_save_monotonic += save_interval

                    if db_save_count % 120 == 0 and db_save_delay_samples:
                        p95_delay = float(np.percentile(np.array(db_save_delay_samples), 95))
                        avg_delay = float(np.mean(np.array(db_save_delay_samples)))
                        print(
                            "Acquisition timing: "
                            f"saves={db_save_count}, "
                            f"avg_delay={avg_delay:.3f}s, "
                            f"p95_delay={p95_delay:.3f}s"
                        )
        except Exception as e:
            print(f"Warning: acquisition loop error: {e}")

        interval = max(WEATHER_FETCH_INTERVAL_SECONDS, station_backoff_seconds)
        time.sleep(max(0.1, interval - (time.monotonic() - loop_started)))


_acquisition_thread = None


def start_acquisition_thread():
    """Start the background acquisition thread once per process."""
    global _acquisition_thread
    if _acquisition_thread is None or not _acquisition_thread.is_alive():
        _acquisition_thread = threading.Thread(
            target=_acquisition_loop, name='station-acquisition', daemon=True
        )
        _acquisition_thread.start()


def _start_allsky_fetch(allsky_config_path):
    """Submit a non-blocking all-sky read when worker is idle."""
    global allsky_future, allsky_future_started_at, last_allsky_poll
    if allsky_future is None:
        allsky_future = allsky_executor.submit(read_allsky, allsky_config_path)
        last_allsky_poll = datetime.datetime.now()
        allsky_future_started_at = last_allsky_poll


def _reset_allsky_executor():
    """Replace the all-sky worker when a capture cycle gets stuck."""
    global allsky_executor, allsky_future, allsky_future_started_at

    old_executor = allsky_executor
    allsky_executor = ThreadPoolExecutor(max_workers=1)
    allsky_future = None
    allsky_future_started_at = None

    try:
        old_executor.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        old_executor.shutdown(wait=False)


def _downsample_dataframe(df, target_points):
    """Downsample to a near-constant point count for stable plot performance."""
    if df.empty:
        return df
    target = max(1, int(target_points))
    if len(df) <= target:
        return df
    idx = np.linspace(0, len(df) - 1, target, dtype=int)
    return df.iloc[idx].copy()


def _sample_history_dataframe(df, target_points, strategy='uniform', key_columns=None):
    """Sample historical data according to a selected strategy.

    Strategies:
        - uniform: evenly spaced rows across the full range
        - random: random rows while preserving first/last points
        - local_minmax: keep local extrema for selected numeric columns
        - local_median: keep rows closest to local medians
    """
    if df.empty:
        return df

    target = max(1, int(target_points))
    if len(df) <= target:
        return df.copy()

    strategy = strategy or 'uniform'
    valid_columns = [c for c in (key_columns or []) if c in df.columns]

    if strategy == 'uniform':
        return _downsample_dataframe(df, target)

    if strategy == 'random':
        if target <= 2:
            return df.iloc[[0, -1]].copy()
        rng = np.random.default_rng(seed=42)
        population = np.arange(1, len(df) - 1)
        if len(population) <= (target - 2):
            chosen = population
        else:
            chosen = rng.choice(population, size=(target - 2), replace=False)
        idx = np.concatenate(([0], np.sort(chosen), [len(df) - 1]))
        return df.iloc[idx].copy()

    if strategy in ('local_minmax', 'local_median'):
        if not valid_columns:
            return _downsample_dataframe(df, target)

        if strategy == 'local_minmax':
            bucket_count = max(1, target // 2)
        else:
            bucket_count = max(1, target)

        bucket_size = int(np.ceil(len(df) / bucket_count))
        selected_idx = {int(df.index[0]), int(df.index[-1])}

        for start in range(0, len(df), bucket_size):
            chunk = df.iloc[start:start + bucket_size]
            if chunk.empty:
                continue

            if strategy == 'local_minmax':
                added_any = False
                for col in valid_columns:
                    series = pd.to_numeric(chunk[col], errors='coerce').dropna()
                    if series.empty:
                        continue
                    selected_idx.add(int(series.idxmin()))
                    selected_idx.add(int(series.idxmax()))
                    added_any = True
                if not added_any:
                    selected_idx.add(int(chunk.index[len(chunk) // 2]))
            else:
                numeric_block = chunk[valid_columns].apply(pd.to_numeric, errors='coerce')
                numeric_block = numeric_block.dropna(how='all')
                if numeric_block.empty:
                    selected_idx.add(int(chunk.index[len(chunk) // 2]))
                    continue
                medians = numeric_block.median(axis=0)
                distances = (numeric_block - medians).abs().sum(axis=1)
                selected_idx.add(int(distances.idxmin()))

        sampled = df.loc[sorted(selected_idx)].sort_values('date')
        if len(sampled) > target:
            sampled = _downsample_dataframe(sampled, target)
        return sampled.copy()

    return _downsample_dataframe(df, target)


def _build_inpe_url(now=None):
    """Build INPE URL with UTC date rounded down to 10-minute boundary."""
    if now is None:
        now = datetime.datetime.utcnow()
    rounded = now.replace(second=0, microsecond=0, minute=(now.minute // 10) * 10)
    date_param = rounded.strftime('%Y%m%d%H%M')
    return (
        "https://www.cptec.inpe.br/dsat/?product=true_color_ch13_dsa"
        f"&product_opacity=1&date={date_param}&zoom=6&x=4501.7596&y=3177.0654"
        "&animate=true&t=350.00"
    )


def _safe_float(value):
    """Parse a numeric value into float, returning NaN for invalid values."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return float('nan')


def _fetch_json(url, timeout_seconds=8):
    """Fetch a JSON payload from a URL using a small timeout."""
    req = urlrequest.Request(url, headers={'User-Agent': 'OASI-Weather/1.0'})
    with urlrequest.urlopen(req, timeout=timeout_seconds) as response:
        charset = response.headers.get_content_charset() or 'utf-8'
        payload = response.read().decode(charset, errors='replace')
    return json.loads(payload)


def _fetch_xml(url, timeout_seconds=8):
    """Fetch XML and return the parsed root element."""
    req = urlrequest.Request(url, headers={'User-Agent': 'OASI-Weather/1.0'})
    with urlrequest.urlopen(req, timeout=timeout_seconds) as response:
        payload = response.read()
    return ET.fromstring(payload)


def _fetch_weather_channel_cloud_cover_pct(latitude, longitude, timeout_seconds=8):
    """Fetch cloud cover percentage from Weather Channel hourly page."""
    base_url = f"https://weather.com/weather/hourbyhour/l/{latitude},{longitude}"
    req = urlrequest.Request(
        base_url,
        headers={
            'User-Agent': 'OASI-Weather/1.0',
            'Accept-Language': 'en-US,en;q=0.9,pt-BR;q=0.8',
        },
    )
    with urlrequest.urlopen(req, timeout=timeout_seconds) as response:
        charset = response.headers.get_content_charset() or 'utf-8'
        payload = response.read().decode(charset, errors='replace')

    patterns = [
        r'Cloud\s*Cover\s*(\d{1,3})\s*%',
        r'Cobertura\s*de\s*nuvens\s*(\d{1,3})\s*%',
        r'"cloudCover"\s*:\s*(\d{1,3})',
    ]
    for pattern in patterns:
        match = re.search(pattern, payload, flags=re.IGNORECASE)
        if not match:
            continue
        try:
            value = float(match.group(1))
        except (TypeError, ValueError):
            continue
        if 0.0 <= value <= 100.0:
            return value, base_url

    raise ValueError("Cloud cover not found in Weather Channel payload")


def _resolve_cptec_xml_city_id(city_name, uf):
    """Resolve CPTEC XML city id from city name + UF via listaCidades."""
    if not city_name:
        return None

    query = urlparse.urlencode({'city': city_name})
    list_url = f"https://servicos.cptec.inpe.br/XML/listaCidades?{query}"
    root = _fetch_xml(list_url)

    uf_norm = (uf or '').strip().upper()
    for cidade in root.findall('cidade'):
        nome = (cidade.findtext('nome') or '').strip().lower()
        uf_node = (cidade.findtext('uf') or '').strip().upper()
        city_id = (cidade.findtext('id') or '').strip()
        if nome == city_name.strip().lower() and (not uf_norm or uf_node == uf_norm):
            if city_id.isdigit():
                return int(city_id)

    first = root.find('cidade')
    if first is not None:
        city_id = (first.findtext('id') or '').strip()
        if city_id.isdigit():
            return int(city_id)
    return None


def _estimate_cloud_cover_pct(tempo_code, humidity_pct, rain_risk_pct):
    """Estimate cloud cover from CPTEC sky code plus humidity/rain signals."""
    code_map = {
        # Typical CPTEC weather codes (clear to overcast/storm).
        'ec': 5, 'ci': 18, 'c': 28, 'in': 45, 'pp': 56,
        'cm': 68, 'n': 78, 'pn': 88, 'cn': 95, 'pt': 72,
        'pm': 72, 'np': 92, 'pc': 60, 'ch': 82, 't': 88,
        'ps': 76, 'e': 52,
    }
    base = code_map.get((tempo_code or '').lower())
    humidity = 0.0 if pd.isna(humidity_pct) else float(humidity_pct)
    rain_risk = 0.0 if pd.isna(rain_risk_pct) else float(rain_risk_pct)

    if base is None:
        estimate = max(rain_risk * 0.80, humidity * 0.65)
    else:
        estimate = (0.70 * base) + (0.20 * rain_risk) + (0.10 * humidity)
    return max(0.0, min(100.0, estimate))


def _classify_transparency(cloud_cover_pct, rain_risk_pct, humidity_pct):
    """Return transparency label/score from T=(1-C)*exp(-aR)*exp(-bH)."""
    a = 0.04
    b = 1.0
    cloud_cover = 0.0 if pd.isna(cloud_cover_pct) else float(cloud_cover_pct)
    rain_risk = 0.0 if pd.isna(rain_risk_pct) else float(rain_risk_pct)
    humidity = 0.0 if pd.isna(humidity_pct) else float(humidity_pct)

    # C and H are percentages converted to [0, 1]. R uses rain-risk percentage.
    c = max(0.0, min(1.0, cloud_cover / 100.0))
    h = max(0.0, min(1.0, humidity / 100.0))
    r = max(0.0, min(100.0, rain_risk))

    t_value = (1.0 - c) * np.exp(-a * r) * np.exp(-b * h)
    score = max(0.0, min(100.0, t_value * 100.0))
    if score >= 75:
        return 'Alta', score
    if score >= 45:
        return 'Média', score
    return 'Baixa', score


def _fetch_inpe_forecast_summary():
    """Fetch near-term forecast summary from CPTEC/INPE endpoints."""
    latitude = config['LATITUDE']
    longitude = config['LONGITUDE']

    base_query = urlparse.urlencode({'latitude': latitude, 'longitude': longitude})
    api_url = f"https://www.cptec.inpe.br/api/default-geo-forecast?{base_query}"
    base_data = _fetch_json(api_url)

    city_name = base_data.get('cidade', '')
    uf = base_data.get('uf', '')
    city_id = _resolve_cptec_xml_city_id(city_name, uf)
    tempo_code = None
    sky_code_url = None
    if city_id is not None:
        sky_code_url = f"https://servicos.cptec.inpe.br/XML/cidade/7dias/{int(city_id)}/previsao.xml"
        xml_root = _fetch_xml(sky_code_url)
        previsao_node = xml_root.find('previsao')
        if previsao_node is not None:
            tempo_node = previsao_node.find('tempo')
            if tempo_node is not None and tempo_node.text:
                tempo_code = tempo_node.text.strip().lower()

    rain_risk = _safe_float(base_data.get('probabilidade_chuva'))
    humidity = _safe_float(base_data.get('umidade'))
    wind_speed = _safe_float(base_data.get('vento'))
    weather_channel_url = None
    cloud_cover_source = 'Weather Channel'
    try:
        cloud_cover, weather_channel_url = _fetch_weather_channel_cloud_cover_pct(latitude, longitude)
    except Exception:
        cloud_cover = _estimate_cloud_cover_pct(tempo_code, humidity, rain_risk)
        cloud_cover_source = 'Estimativa INPE (tempo+umidade+chuva)'
    transparency_label, transparency_score = _classify_transparency(cloud_cover, rain_risk, humidity)

    return {
        'cidade': city_name or 'N/D',
        'uf': uf or 'N/D',
        'hora_atual': base_data.get('hora_atual', 'N/D'),
        'cloud_cover_pct': cloud_cover,
        'wind_speed_ms': wind_speed,
        'rain_risk_pct': rain_risk,
        'cloud_cover_source': cloud_cover_source,
        'transparency_label': transparency_label,
        'transparency_score': transparency_score,
        'tempo_code': tempo_code or 'N/D',
        'verify_api_url': api_url,
        'verify_sky_url': sky_code_url,
        'verify_weather_channel_url': weather_channel_url,
        'verify_portal_url': 'https://www.cptec.inpe.br/',
    }


def _get_cached_inpe_forecast_summary():
    """Return cached INPE forecast summary and refresh periodically."""
    global inpe_forecast_cache, inpe_forecast_last_fetch
    now = datetime.datetime.now()
    cache_seconds = max(10, int(INPE_FETCH_MIN_INTERVAL_SECONDS))

    if (
        inpe_forecast_cache is not None
        and inpe_forecast_last_fetch is not None
        and (now - inpe_forecast_last_fetch).total_seconds() < cache_seconds
    ):
        return inpe_forecast_cache

    try:
        inpe_forecast_cache = _fetch_inpe_forecast_summary()
        inpe_forecast_last_fetch = now
    except Exception:
        if inpe_forecast_cache is None:
            inpe_forecast_cache = {
                'cidade': 'N/D',
                'uf': 'N/D',
                'hora_atual': 'N/D',
                'cloud_cover_pct': float('nan'),
                'wind_speed_ms': float('nan'),
                'rain_risk_pct': float('nan'),
                'cloud_cover_source': 'N/D',
                'transparency_label': 'N/D',
                'transparency_score': float('nan'),
                'tempo_code': 'N/D',
                'verify_api_url': None,
                'verify_sky_url': None,
                'verify_weather_channel_url': None,
                'verify_portal_url': 'https://www.cptec.inpe.br/',
            }
            inpe_forecast_last_fetch = now
    return inpe_forecast_cache


def _build_inpe_forecast_card(summary):
    """Create UI component with CPTEC/INPE forecast indicators."""
    refreshed_at = datetime.datetime.now().strftime('%d/%m/%Y %H:%M:%S')

    cloud_card_body = html.Div([
        html.Span('Cobertura de nuvens', className='inpe-forecast-label'),
        html.Span(_format_metric(summary.get('cloud_cover_pct'), '.0f', '%'), className='inpe-forecast-value'),
        html.Span(summary.get('cloud_cover_source', 'N/D'), className='inpe-forecast-subvalue'),
    ], className='inpe-forecast-item')

    rain_card_body = html.Div([
        html.Span('Risco de chuva', className='inpe-forecast-label'),
        html.Span(_format_metric(summary.get('rain_risk_pct'), '.0f', '%'), className='inpe-forecast-value'),
        html.Span('Fonte: CPTEC/INPE', className='inpe-forecast-subvalue'),
    ], className='inpe-forecast-item')

    cloud_card = cloud_card_body
    if summary.get('verify_weather_channel_url'):
        cloud_card = html.A(
            cloud_card_body,
            href=summary.get('verify_weather_channel_url'),
            target='_blank',
            rel='noopener noreferrer',
            className='inpe-forecast-item-link',
            title='Abrir cobertura de nuvens no Weather Channel',
        )

    rain_card = rain_card_body
    if summary.get('verify_portal_url'):
        rain_card = html.A(
            rain_card_body,
            href=summary.get('verify_portal_url'),
            target='_blank',
            rel='noopener noreferrer',
            className='inpe-forecast-item-link',
            title='Abrir portal CPTEC/INPE',
        )

    return html.Div([
        html.Div([
            html.Div([
                html.H4('Previsão CPTEC/INPE', className='inpe-forecast-title'),
                html.P(
                    f"{summary.get('cidade', 'N/D')}/{summary.get('uf', 'N/D')}",
                    className='inpe-forecast-location'
                ),
            ], className='inpe-forecast-head-main'),
            html.Div([
                html.Span('Atualizado', className='inpe-forecast-updated-label'),
                html.Span(refreshed_at, className='inpe-forecast-updated-value'),
            ], className='inpe-forecast-updated-box'),
        ], className='inpe-forecast-head'),
        html.Div([
            cloud_card,
            rain_card,
        ], className='inpe-forecast-grid'),
    ], className='inpe-forecast-card')


def _is_daytime_now():
    """Return True when local time is between cached sunrise and sunset."""
    sunrise, sunset = _get_cached_sun_times()
    state = _compute_daytime_state(sunrise, sunset)
    return bool(state) if state is not None else False


def _format_wind_dir_with_cardinal(value):
    """Format wind direction as angle plus nearest cardinal point."""
    try:
        angle = float(value)
    except (TypeError, ValueError):
        return 'N/D'

    if pd.isna(angle):
        return 'N/D'

    angle = angle % 360.0
    cardinals = ['N', 'NE', 'L', 'SE', 'S', 'SO', 'O', 'NO']
    idx = int((angle + 22.5) // 45) % len(cardinals)
    return f"{angle:.2f}° ({cardinals[idx]})"

@app.callback(
    [
        Output('info-box', 'children'),
        Output('astro-info-box', 'children'),
        Output('temperature-plot', 'figure'),
        Output('humidity-plot', 'figure'),
        Output('dew-point-plot', 'figure'),
        Output('pressure-plot', 'figure'),
        Output('wind-speed-plot', 'figure'),
        Output('wind-dir-plot', 'figure'),
        Output('wind-rose-plot', 'figure'),
        Output('plot-last-update', 'children'),
        Output('loop-active-indicator', 'children'),
        Output('camera-status-indicator', 'children'),
        Output('observation-status', 'data'),
    ],
    [
        Input('time-range-dropdown', 'value'),
        Input('clock-interval', 'n_intervals'),
    ]
)
def update_dashboard(minutes, n_intervals):
    """Main callback function to update all dashboard components.
    
    This callback is triggered by the DB-aligned clock interval or when the
    time range dropdown is changed. It fetches new weather data, updates the
    rolling data buffer, filters data for the selected time range, and
    regenerates all UI components with the latest information.
    
    Data Flow:
        1. Fetch new data from weather station
        2. Append to rolling buffer (keeps last 4 days)
        3. Filter data for selected time range
        4. Build info box with current conditions
        5. Generate 6 weather plots
        6. Update status indicators
    
    Args:
        minutes (int): Time range in minutes selected by user (from dropdown).
        n_intervals (int): Number of interval ticks elapsed (triggers updates).
    
    Returns:
        tuple: Contains 8 elements in order:
            - info_box (html.Div): Current conditions and location info panel
            - temp_fig (go.Figure): Temperature timeseries plot
            - hum_fig (go.Figure): Humidity timeseries plot
            - rain_fig (go.Figure): Rain accumulation (hour) timeseries plot
            - pressure_fig (go.Figure): Pressure timeseries plot
            - wind_fig (go.Figure): Wind speed timeseries plot
            - dir_fig (go.Figure): Wind direction timeseries plot
            - status_indicator (html.Span): Status label with color
    
    Raises:
        Exception: Caught internally. Connection failures result in offline mode.
    
    Note:
        Uses global variables `weather_data`, `db`, and `last_db_save`.
    """
    global weather_data, live_wind_data, db, last_db_save, last_db_point_time
    global station_future, latest_station_row, latest_station_status
    global latest_station_online, latest_station_error, last_station_poll
    global station_future_started_at, station_fail_streak, station_backoff_seconds
    global dashboard_busy_until, dashboard_last_started_at, dashboard_last_completed_at
    global dashboard_last_error_at, dashboard_last_error, dashboard_cached_outputs
    global dashboard_last_duration_seconds, dashboard_duration_samples
    global range_cache_minutes, range_cache_records, range_cache_loaded_at
    global last_selected_minutes
    
    # Current timestamp
    now = datetime.datetime.now()

    # Resolve which input triggered before applying busy-guard short-circuit.
    # This prevents dropping explicit time-range changes when an interval tick
    # is already being processed.
    triggered_id = None
    if hasattr(dash, 'ctx'):
        triggered_id = dash.ctx.triggered_id
    if triggered_id is None:
        # Compatibility fallback for older Dash versions.
        callback_ctx = dash.callback_context
        if callback_ctx.triggered:
            triggered_id = callback_ctx.triggered[0]['prop_id'].split('.')[0]
    is_time_range_change = triggered_id == 'time-range-dropdown'

    # Guard against transient invalid values during reconnects/front-end refresh.
    try:
        selected_minutes = int(minutes)
        if selected_minutes <= 0:
            raise ValueError("non-positive time range")
    except Exception:
        # Only fall back if dropdown value is truly invalid (not int or negative)
        selected_minutes = 30  # Use default, not last_selected_minutes

    # If a previous callback run is still in progress, serve last completed payload.
    # Never short-circuit explicit time-range changes.
    if (
        dashboard_busy_until is not None
        and now < dashboard_busy_until
        and dashboard_cached_outputs is not None
        and (not is_time_range_change)
        and triggered_id != 'time-range-dropdown'
    ):
        # Only return cached outputs for interval ticks, never for dropdown changes.
        return dashboard_cached_outputs
    # If triggered by time-range-dropdown, always proceed with fresh update (do not return cached outputs).
    # This ensures dropdown changes are never short-circuited.
    # No additional code needed here, as the above condition already excludes dropdown changes.

    dashboard_last_started_at = now
    callback_started_perf = time.perf_counter()
    dashboard_busy_until = now + datetime.timedelta(seconds=max(2.0, DASHBOARD_BUSY_GUARD_SECONDS))

    # Resolve station config path relative to the package when not absolute.
    station_config = config.get('WEATHER_STATION_CONFIG', 'sigma.yaml')
    if not os.path.isabs(station_config):
        station_config = os.path.join(os.path.dirname(__file__), station_config)

    # Station polling and DB persistence run in _acquisition_loop (background
    # thread), independent of browser sessions. This callback only renders.
    if latest_station_row is not None:
        new_row = dict(latest_station_row)
        new_row['date'] = now
        loop_status = "Conectado" if latest_station_online else "Desconectado"
        loop_hint = None
        loop_color = "#5eb9d2" if latest_station_online else "#ff4d4d"
    else:
        loop_status = "Desconectado"
        loop_hint = latest_station_error
        loop_color = "#ff4d4d"
        new_row = _build_offline_row(now)

    # Keep a high-frequency buffer for wind direction/rose visuals (2s cadence).
    live_wind_data.append(new_row)
    live_cutoff = now - datetime.timedelta(minutes=30)
    live_wind_data = [row for row in live_wind_data if row['date'] >= live_cutoff]
    if len(live_wind_data) > 2000:
        live_wind_data = live_wind_data[-2000:]

    # Keep callback responsive while preserving long selected windows.
    # For windows larger than in-memory retention, maintain a throttled DB cache.
    memory_window_minutes = int(MEMORY_RETENTION_DAYS * 24 * 60)
    # Startup preload may hold less history than retention (e.g. 24h preload,
    # 7d retention). Use DB-backed cache for ranges above preload to avoid
    # falling back to a shorter in-memory window after dropdown changes.
    db_backed_window_threshold_minutes = max(1, int(STARTUP_LOAD_MINUTES))
    filtered = []

    if selected_minutes > db_backed_window_threshold_minutes:
        should_reload_range_cache = (
            range_cache_minutes != selected_minutes
            or range_cache_loaded_at is None
            or (now - range_cache_loaded_at).total_seconds() >= max(5, LONG_RANGE_CACHE_REFRESH_SECONDS)
        )
        if should_reload_range_cache:
            db_range = db.get_readings_since(minutes=selected_minutes, max_rows=DROPDOWN_QUERY_MAX_ROWS)
            range_cache_records = db_range.to_dict('records') if not db_range.empty else []
            range_cache_minutes = selected_minutes
            range_cache_loaded_at = now

        filtered = list(range_cache_records)

        # Keep latest station point visible even before the next DB persistence cycle.
        if new_row is not None:
            if not filtered:
                filtered = [new_row]
            else:
                try:
                    latest_filtered_ts = pd.to_datetime(filtered[-1].get('date'))
                    new_row_ts = pd.to_datetime(new_row.get('date'))
                    if pd.notna(new_row_ts) and new_row_ts > latest_filtered_ts:
                        filtered.append(new_row)
                except Exception:
                    pass
    else:
        # Query DB only on explicit time-range changes or when in-memory cache is empty.
        if is_time_range_change or not weather_data:
            db_range = db.get_readings_since(minutes=selected_minutes, max_rows=DROPDOWN_QUERY_MAX_ROWS)
            if not db_range.empty:
                filtered = db_range.to_dict('records')

        if not filtered:
            cutoff = now - datetime.timedelta(minutes=selected_minutes)
            filtered = [row for row in weather_data if row['date'] >= cutoff]

    # Fallback: use latest available data if no data in range
    if not filtered and weather_data:
        filtered = weather_data[-1:]
    
    # Fallback: use offline row if no data at all
    if not filtered:
        filtered = [_build_offline_row(now)]

    # Current conditions remain responsive even between DB save cycles.
    latest = new_row if new_row is not None else filtered[-1]

    # Convert persisted dataset to DataFrame for plotting
    df = pd.DataFrame(filtered)
    if not df.empty:
        df['date'] = pd.to_datetime(df['date'])
        df = df.sort_values('date')

    # Get astronomical information from cache (refresh once/day)
    sunrise, sunset = _get_cached_sun_times()
    moonrise, moonset = get_moon_times(
        config['LATITUDE'],
        config['LONGITUDE'],
        sunrise_str=sunrise,
    )

    # Keep plots at a near-constant density across time scales.
    # This prevents very heavy traces when users select long time windows.
    plot_points_target = min(MAX_PLOT_POINTS, PLOT_TARGET_POINTS)
    df = _downsample_dataframe(df, plot_points_target)

    daytime_state = _compute_daytime_state(sunrise, sunset)
    cutoff_30min = now - datetime.timedelta(minutes=30)
    recent_memory = [row for row in weather_data if row['date'] >= cutoff_30min]
    if recent_memory:
        last_30min = list(recent_memory)
    else:
        db_last_30 = db.get_readings_since(minutes=30, max_rows=5000)
        if not db_last_30.empty:
            last_30min = db_last_30.to_dict('records')
        else:
            last_30min = [row for row in live_wind_data if row['date'] >= cutoff_30min]
    if new_row.get('date') is not None and new_row['date'] >= cutoff_30min:
        has_wind = not pd.isna(new_row.get('wind_dir', np.nan)) and not pd.isna(new_row.get('wind_speed', np.nan))
        if has_wind and (not last_30min or pd.to_datetime(last_30min[-1].get('date')) != pd.to_datetime(new_row['date'])):
            last_30min.append(new_row)
    if daytime_state is None:
        observation_window = None
    elif daytime_state:
        observation_window = False
    else:
        sunrise_time = datetime.time.fromisoformat(sunrise)
        local_now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-3)))
        night_date = local_now.date() - datetime.timedelta(days=1) if local_now.time() < sunrise_time else local_now.date()
        observation_window = in_new_moon_window(night_date)

    live_observations = list(observation_live_data.copy())
    obs_records = merge_observation_records(weather_data, live_observations)
    obs_status = evaluate_observation_conditions(
        obs_records, now, observation_window, OBSERVATION_MAX_GAP_SECONDS
    )
    obs_color = {
        'Boas': '#2ecc71', 'Ruins': '#e74c3c',
        'Sem dados': '#f1c40f', 'Fora da janela': '#808080',
        'Perigo': '#e74c3c',
    }[obs_status]

    # Wind rose data is rebuilt every callback tick (2s) from the full
    # 30-minute DB window plus the live 2-second buffer overlay. This keeps
    # random sampling/top-5/latest responsive without losing recent history.
    rose_rows_db = list(recent_memory)
    rose_rows_live = [row for row in live_wind_data if row['date'] >= cutoff_30min]
    rose_rows_by_ts = {}

    for row in rose_rows_db:
        ts = pd.to_datetime(row.get('date'), errors='coerce')
        if pd.isna(ts):
            continue
        rose_rows_by_ts[ts] = row

    for row in rose_rows_live:
        ts = pd.to_datetime(row.get('date'), errors='coerce')
        if pd.isna(ts):
            continue
        # Live rows overwrite same-timestamp DB rows.
        rose_rows_by_ts[ts] = row

    rose_rows = [rose_rows_by_ts[k] for k in sorted(rose_rows_by_ts.keys())]
    if not rose_rows and last_30min:
        rose_rows = list(last_30min)

    # Build 30-minute wind points for the wind rose.
    # Every refresh (2s), randomly resample the downsampled pool while always
    # keeping top-5 wind speeds and latest reading as dedicated overlay layers.
    wind_candidates = []
    for row in rose_rows:
        raw_dir = row.get('wind_dir', np.nan)
        raw_speed = row.get('wind_speed', np.nan)
        if pd.isna(raw_dir) or pd.isna(raw_speed):
            continue
        date_value = pd.to_datetime(row.get('date'), errors='coerce')
        if pd.isna(date_value):
            continue
        wind_candidates.append({
            'date': date_value,
            'dir': float(raw_dir) % 360.0,
            'speed': float(raw_speed),
        })

    wind_candidates = sorted(wind_candidates, key=lambda p: p['date'])
    sampled_points = []
    top5_points = []
    latest_point = None
    avg_dir_30min = None
    if wind_candidates:
        # Circular mean avoids invalid arithmetic around 0/360 boundary.
        dirs_rad = np.deg2rad(np.array([p['dir'] for p in wind_candidates], dtype=float))
        mean_sin = float(np.mean(np.sin(dirs_rad)))
        mean_cos = float(np.mean(np.cos(dirs_rad)))
        if (abs(mean_sin) > 1e-9) or (abs(mean_cos) > 1e-9):
            avg_dir_30min = (np.degrees(np.arctan2(mean_sin, mean_cos)) + 360.0) % 360.0

        # Keep a fixed-size random base cloud so points visibly reshuffle
        # every callback tick instead of often selecting almost all points.
        base_random_target = 80
        latest_index = len(wind_candidates) - 1
        speed_values = np.array([p['speed'] for p in wind_candidates], dtype=float)
        top_n = min(5, len(wind_candidates))
        top5_indices = np.argsort(speed_values)[-top_n:]

        preserve_indices = set(int(i) for i in top5_indices)
        preserve_indices.add(latest_index)

        all_indices = np.arange(len(wind_candidates), dtype=int)
        remaining_indices = [int(i) for i in all_indices if int(i) not in preserve_indices]
        sampled_slots = min(len(remaining_indices), max(0, base_random_target))

        sampled_indices = []
        if sampled_slots > 0 and remaining_indices:
            rng = np.random.default_rng(seed=int(n_intervals))
            sampled_indices = [
                int(i) for i in rng.choice(remaining_indices, size=sampled_slots, replace=False)
            ]

        sampled_points = [wind_candidates[i] for i in sorted(sampled_indices)]
        top5_points = [wind_candidates[i] for i in sorted(int(i) for i in top5_indices)]
        latest_point = wind_candidates[latest_index]

    info_box = html.Div([
        html.P([
            html.I(className="fa-solid fa-thermometer-half info-icon"),
            "Temperatura:  ",
            html.Span(_format_metric(latest.get('temperature'), '.2f', '°C'), className="color-temp")
        ]),
        html.P([
            html.I(className="fa-solid fa-droplet info-icon"),
            "Umidade: ",
            html.Span(_format_metric(latest.get('humidity'), '.2f', '%'), className="color-humidity")
        ]),
        html.P([
            html.I(className="fa-solid fa-temperature-low info-icon"),
            "Ponto de orvalho: ",
            html.Span(_format_metric(latest.get('dew_point'), '.2f', '°C'), className="color-dew")
        ]),
        html.P([
            html.I(className="fa-solid fa-wind info-icon"),
            "Velocidade do vento: ",
            html.Span(_format_metric(latest.get('wind_speed'), '.2f', 'm/s'), className="color-wind-speed")
        ]),
        html.P([
            html.I(className="fa-solid fa-compass info-icon"),
            "Direção do vento: ",
            html.Span(_format_wind_dir_with_cardinal(latest.get('wind_dir')), className="color-wind-dir")
        ]),
        html.P([
            html.I(className="fa-solid fa-gauge-high info-icon"),
            "Pressão: ",
            html.Span(_format_metric(latest.get('pressure'), '.2f', 'hPa'), className="color-location")
        ]),
        # html.P([
        #     "Tensão bateria: ",
        #     html.Span(_format_metric(latest.get('battery_voltage'), '.2f', 'V'), className="color-location")
        # ]),
        html.P([
            html.I(className="fa-solid fa-cloud-rain info-icon"),
            "Chuva (hora): ",
            html.Span(_format_metric(latest.get('rain_hour'), '.2f', 'mm/h'), className="color-location")
        ]),
        html.P([
            html.I(className="fa-solid fa-eye info-icon"),
            "Condições de Observação: ",
            html.I(
                className='fa-solid fa-triangle-exclamation obs-danger-indicator',
                title='Condição: Perigo',
                **{'aria-label': 'Condição: Perigo'},
            ) if obs_status == 'Perigo' else html.Span(
                '',
                title=f'Condição: {obs_status}',
                style={
                    'display': 'inline-block',
                    'width': '28px',
                    'height': '28px',
                    'margin-left': '12px',
                    'border-radius': '6px',
                    'border': '2px solid #c0c0c0',
                    'backgroundColor': obs_color,
                    'verticalAlign': 'middle',
                }
            )
        ], style={
            'display': 'flex',
            'justifyContent': 'center',
            'alignItems': 'center',
            'fontWeight': 'bold',
            'textAlign': 'center',
        })
    ])
    
    # Astronomical information box
    astro_info_box = html.Div([
        html.Div([
            html.Div([
                html.P([
                    html.I(className="fa-solid fa-sun info-icon"),
                    "Nascer do Sol: ",
                    html.Span(f"{sunrise}", className="color-sun")
                ]),
                html.P([
                    html.I(className="fa-solid fa-sun info-icon"),
                    "Ocaso do Sol: ",
                    html.Span(f"{sunset}", className="color-sun")
                ])
            ], className="astro-col-left"),
            html.Div([
                html.P([
                    html.I(className="fa-solid fa-moon info-icon"),
                    "Nascer da Lua: ",
                    html.Span(f"{moonrise}", className="color-moon-time")
                ]),
                html.P([
                    html.I(className="fa-solid fa-moon info-icon"),
                    "Ocaso da Lua: ",
                    html.Span(f"{moonset}", className="color-moon-time")
                ])
            ], className="astro-col-right")
        ], className="astro-grid-top"),
        html.Div([
            html.P([
                "Fase da Lua: ",
                html.Span(get_moon_phase(), className="color-moon")
            ])
        ], className="astro-phase-bottom")
    ])
    
    sampled_dirs = np.array([p['dir'] for p in sampled_points], dtype=float)
    sampled_speeds = np.array([p['speed'] for p in sampled_points], dtype=float)
    top5_dirs = np.array([p['dir'] for p in top5_points], dtype=float)
    top5_speeds = np.array([p['speed'] for p in top5_points], dtype=float)
    wind_colorscale = [
        [0.0, '#1f3b73'],
        [0.25, '#2f78c4'],
        [0.5, '#44c4e0'],
        [0.75, '#f2c94c'],
        [1.0, '#e76f51'],
    ]

    wind_rose_data = [
        go.Barpolar(
            # Base random downsample from the last 30 minutes.
            r=np.ones_like(sampled_dirs),
            theta=sampled_dirs,
            width=np.full_like(sampled_dirs, 3.0),
            marker=dict(
                color=sampled_speeds,
                colorscale=wind_colorscale,
                cmin=0,
                cmax=15,
                showscale=True,
                colorbar=dict(
                    title=dict(
                        text='Velocidade (m/s)',
                        font=dict(color='#d4e1ee', size=14),
                    ),
                    orientation='h',
                    x=0.5,
                    xanchor='center',
                    y=-0.16,
                    yanchor='top',
                    len=0.82,
                    thickness=16,
                    bgcolor='rgba(0, 0, 0, 0)',
                    tickcolor='#9db3ca',
                    tickfont=dict(color='#c8d7e7', size=13),
                    outlinecolor='rgba(118, 147, 173, 0.38)',
                    outlinewidth=1,
                ),
                line=dict(color='rgba(177, 203, 224, 0.18)', width=0.4),
            ),
            opacity=0.78,
            name='Amostra aleatória (30 min)',
            hovertemplate='Direção: %{theta:.0f}°<br>Velocidade: %{marker.color:.1f} m/s<extra></extra>',
        )
    ]

    if len(top5_dirs) > 0:
        wind_rose_data.append(
            go.Scatterpolar(
                # Top-5 wind speeds overlay markers at ray endpoints.
                r=np.ones_like(top5_dirs),
                theta=top5_dirs,
                mode='markers',
                marker=dict(
                    size=11,
                    color='rgba(0, 0, 0, 0)',
                    symbol='circle',
                    line=dict(color='#d0a079', width=2.2),
                ),
                name='Top 5 velocidade',
                hovertemplate='Top 5<br>Direção: %{theta:.0f}°<br>Velocidade: %{customdata:.1f} m/s<extra></extra>',
                customdata=top5_speeds,
                showlegend=False,
            )
        )
        wind_rose_data.append(
            go.Barpolar(
                # Rays for top-5 speeds (same length as base rays).
                r=np.ones_like(top5_dirs),
                theta=top5_dirs,
                width=np.full_like(top5_dirs, 2.2),
                marker=dict(
                    color=top5_speeds,
                    colorscale=wind_colorscale,
                    cmin=0,
                    cmax=15,
                    showscale=False,
                    line=dict(color='rgba(224, 236, 247, 0.25)', width=0.8),
                ),
                opacity=0.94,
                hoverinfo='skip',
                showlegend=False,
            )
        )

    if avg_dir_30min is not None:
        wind_rose_data.append(
            go.Scatterpolar(
                # Average direction indicator, same length as rays, no endpoint marker.
                r=[0.0, 1.0],
                theta=[avg_dir_30min, avg_dir_30min],
                mode='lines',
                line=dict(color='#a9c8e4', width=2.5, dash='dot'),
                hoverinfo='skip',
                showlegend=False,
            )
        )

    if latest_point is not None:
        wind_rose_data.append(
            go.Scatterpolar(
                # Latest reading overlay marker at ray endpoint.
                r=[1.0],
                theta=[latest_point['dir']],
                mode='markers',
                marker=dict(
                    size=14,
                    color='#54d6c8',
                    symbol='circle',
                    line=dict(color='#315574', width=2.2),
                ),
                name='Leitura mais recente',
                hovertemplate='Mais recente<br>Direção: %{theta:.0f}°<br>Velocidade: %{customdata:.1f} m/s<extra></extra>',
                customdata=[latest_point['speed']],
                showlegend=False,
            )
        )
        wind_rose_data.append(
            go.Barpolar(
                # Ray for latest reading (same length as others).
                r=[1.0],
                theta=[latest_point['dir']],
                width=[2.5],
                marker=dict(
                    color=[latest_point['speed']],
                    colorscale=wind_colorscale,
                    cmin=0,
                    cmax=15,
                    showscale=False,
                    line=dict(color='rgba(232, 240, 247, 0.35)', width=1.0),
                ),
                opacity=0.98,
                hoverinfo='skip',
                showlegend=False,
            )
        )

    wind_rose_fig = go.Figure(
        data=wind_rose_data,
        layout=go.Layout(
            template='plotly_dark',
            title=dict(
                text="<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf72e</span>&nbsp;&nbsp;Direção dos Ventos · Últimos 30 min",
                font=dict(size=17, color='#dbe8f5'),
                x=0.5,
                xanchor='center'
            ),
            polar=dict(
                angularaxis=dict(
                    direction='clockwise',
                    rotation=90,
                    tickmode='array',
                    tickvals=[0, 45, 90, 135, 180, 225, 270, 315],
                    ticktext=['N', 'NE', 'L', 'SE', 'S', 'SO', 'O', 'NO'],
                    tickfont=dict(color='#c5d8ea', size=13),
                    gridcolor='rgba(133, 161, 185, 0.22)',
                    linecolor='rgba(126, 98, 77, 0.42)',
                    color='#d8e4f0'
                ),
                radialaxis=dict(
                    range=[0, 1.05],
                    showticklabels=False,
                    ticks='',
                    showline=True,
                    gridcolor='rgba(133, 161, 185, 0.16)',
                    linecolor='rgba(126, 98, 77, 0.3)',
                    color='#d8e4f0'
                )
            ),
            showlegend=False,
            margin=dict(l=36, r=28, t=58, b=86),
            paper_bgcolor='rgba(0,0,0,0)',
            plot_bgcolor='rgba(0,0,0,0)',
            height=None
        )
    )

    plot_theme = dict(
        font=dict(family='DM Sans, Inter, Segoe UI, sans-serif', size=12, color='#d8e4f0'),
        paper_bgcolor='rgba(0,0,0,0)',
        plot_bgcolor='rgba(0,0,0,0)',
        margin=dict(l=56, r=20, t=72, b=44),
        hoverlabel=dict(bgcolor='rgba(14, 23, 34, 0.96)', bordercolor='#4a6078', font=dict(color='#ebf2f9')),
    )
    axis_theme = dict(
        showgrid=True,
        gridcolor='rgba(120, 146, 170, 0.2)',
        zeroline=False,
        color='#c8d7e7',
        showline=True,
        linecolor='rgba(166, 126, 92, 0.45)',
        ticks='outside',
        tickcolor='rgba(154, 180, 204, 0.55)',
    )

    # Build all weather plots with consistent styling
    temp_fig = go.Figure(
        data=[
            go.Scatter(
                x=df['date'],
                y=df['temperature'],
                mode='lines',
                name='Temperatura',
                line={'color': '#ef5c42'}
            ),
            go.Scatter(
                x=df['date'],
                y=df['dew_point'],
                mode='lines',
                name='Ponto de Orvalho',
                line={'color': '#aa96e3'}
            )
        ],
        layout={
            'template': 'plotly_dark',
            'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf2c9</span>&nbsp;&nbsp;Temperatura e Ponto de Orvalho (°C)",
            # Preserve legend visibility toggles across interval refreshes.
            # Reset only when the selected time range changes.
            'uirevision': f'temp-dew-{int(minutes)}',
            'xaxis': {'title': 'Hora'},
            'yaxis': {'title': '°C'},
            'showlegend': True,
            'legend': {
                'x': 0.5,
                'y': 1.005,
                'xanchor': 'center',
                'yanchor': 'bottom',
                'font': {'size': 13, 'color': '#d8e4f0'},
                'bgcolor': 'rgba(0,0,0,0)',
                'borderwidth': 0,
                'orientation': 'h',
                'itemsizing': 'constant',
                'itemwidth': 30
            },
            'paper_bgcolor': 'rgba(0,0,0,0)',
            'plot_bgcolor': 'rgba(0,0,0,0)'
        }
    )
    rain_fig = go.Figure(
        data=[go.Scatter(x=df['date'], 
                         y=df['rain_hour'], 
                         mode='lines', 
                         name='Chuva (hora)',
                         line={'color': '#4cc9f0'})],
        layout={
            'template': 'plotly_dark',
            'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf73d</span>&nbsp;&nbsp;Chuva por Hora (mm/h)",
            'uirevision': f'rain-{int(minutes)}',
            'xaxis': {'title': 'Hora'},
            'yaxis': {'title': 'mm/h'},
            'paper_bgcolor': 'rgba(0,0,0,0)',
            'plot_bgcolor': 'rgba(0,0,0,0)'
        }
    )
    hum_fig = go.Figure(
        data=[go.Scatter(x=df['date'], 
                         y=df['humidity'], 
                         mode='lines', 
                         name='Umidade',
                         line={'color': '#47b0d3'})],
        layout={
            'template': 'plotly_dark',
            'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf043</span>&nbsp;&nbsp;Umidade (%)",
            'uirevision': f'humidity-{int(minutes)}',
            'xaxis': {'title': 'Hora'},
            'yaxis': {'title': '%'},
            'paper_bgcolor': 'rgba(0,0,0,0)',
            'plot_bgcolor': 'rgba(0,0,0,0)'
        }
    )
    pressure_fig = go.Figure(
        data=[go.Scatter(x=df['date'], 
                         y=df['pressure'], 
                         mode='lines', 
                         name='Pressão Atmosférica')],
        layout={
            'template': 'plotly_dark',
            'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf625</span>&nbsp;&nbsp;Pressão Atmosférica (hPa)",
            'uirevision': f'pressure-{int(minutes)}',
            'xaxis': {'title': 'Hora'},
            'yaxis': {'title': 'hPa'},
            'paper_bgcolor': 'rgba(0,0,0,0)',
            'plot_bgcolor': 'rgba(0,0,0,0)'
        }
    )
    wind_fig = go.Figure(
        data=[
            go.Scatter(
                x=df['date'],
                y=df['wind_speed'],
                mode='lines',
                name='Velocidade do Vento',
                line={'color': '#76d465'},
                showlegend=False
            ),
            go.Scatter(
                x=df['date'],
                y=np.full(len(df), 10.0),
                mode='lines',
                name='10 m/s',
                line={'color': '#e74c3c', 'width': 2, 'dash': 'dash'}
            )
        ],
        layout={
            'template': 'plotly_dark',
            'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf72e</span>&nbsp;&nbsp;Velocidade do Vento (m/s)",
            # Preserve legend visibility toggles across interval refreshes.
            # Reset only when the selected time range changes.
            'uirevision': f'wind-speed-{int(minutes)}',
            'xaxis': {'title': 'Hora'},
            'yaxis': {'title': 'm/s'},
            'showlegend': True,
            'legend': {
                'x': 0.5,
                'y': 1.005,
                'xanchor': 'center',
                'yanchor': 'bottom',
                'font': {'size': 13, 'color': '#d8e4f0'},
                'bgcolor': 'rgba(0,0,0,0)',
                'borderwidth': 0,
                'orientation': 'h',
                'itemsizing': 'constant',
                'itemwidth': 30
            },
            'paper_bgcolor': 'rgba(0,0,0,0)',
            'plot_bgcolor': 'rgba(0,0,0,0)'
        }
    )
    # Time-series wind direction plot remains a simple line chart,
    # consistent with the other bottom-container plots.
    df_dir_plot = df[['date', 'wind_dir']].copy()
    df_dir_plot['wind_dir'] = pd.to_numeric(df_dir_plot['wind_dir'], errors='coerce')

    # Synchronize x-axis range with other plots
    x_range = None
    if not df.empty:
        x_range = [df['date'].min(), df['date'].max()]
    dir_fig = go.Figure(
        data=[go.Scatter(
            x=df_dir_plot['date'],
            y=df_dir_plot['wind_dir'],
            mode='markers',
            name='Direção do Vento',
            marker={'color': '#7fd1b9', 'size': 6}
        )],
        layout={
            'template': 'plotly_dark',
            'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf14e</span>&nbsp;&nbsp;Direção do Vento (°)",
            'uirevision': f'wind-dir-{int(minutes)}',
            'xaxis': {'title': 'Hora', 'range': x_range, 'tickangle': 0},
            'yaxis': {
                'title': 'Direção (°)',
                'range': [0, 360],
                'fixedrange': True,
                'tickmode': 'array',
                'tickvals': [0, 90, 180, 270, 360],
                'ticktext': ['N (0°)', 'L (90°)', 'S (180°)', 'O (270°)', '']
            },
            'paper_bgcolor': 'rgba(0,0,0,0)',
            'plot_bgcolor': 'rgba(0,0,0,0)'
        }
    )

    for figure in (temp_fig, hum_fig, rain_fig, pressure_fig, wind_fig, dir_fig):
        figure.update_layout(**plot_theme)
        figure.update_layout(title=dict(pad=dict(b=14)))
        figure.update_xaxes(**axis_theme, title_font=dict(color='#a9bdd3'))
        figure.update_yaxes(**axis_theme, title_font=dict(color='#a9bdd3'))

    wind_rose_fig.update_layout(**plot_theme)
    wind_rose_fig.update_layout(
        margin=dict(l=40, r=36, t=76, b=96),
        title=dict(font=dict(size=17, color='#dbe8f5'), pad=dict(b=14)),
    )
    wind_rose_fig.update_polars(
        bgcolor='#1e1c1b',
        angularaxis=dict(
            showgrid=True,
            gridcolor='rgba(133, 161, 185, 0.22)',
            linecolor='rgba(126, 98, 77, 0.42)',
            color='#d2dfee',
            tickfont=dict(color='#c7d8ea', size=13),
        ),
        radialaxis=dict(
            showgrid=True,
            gridcolor='rgba(133, 161, 185, 0.16)',
            linecolor='rgba(126, 98, 77, 0.3)',
            color='#c7d8ea',
        ),
    )

    camera_connected = get_camera_status()
    if not camera_connected and (not _is_daytime_now()):
        latest_allsky_path = os.path.join(os.path.dirname(__file__), 'data', 'allsky', 'latest.jpg')
        if os.path.exists(latest_allsky_path):
            try:
                image_age_seconds = (now - datetime.datetime.fromtimestamp(os.path.getmtime(latest_allsky_path))).total_seconds()
                fresh_window = max(180, int(config.get('ALLSKY_UPDATE_INTERVAL_SECONDS', 30)) * 4)
                if image_age_seconds <= fresh_window:
                    camera_connected = True
            except Exception:
                pass
    if last_db_point_time is not None:
        ts = pd.to_datetime(last_db_point_time).to_pydatetime()
        plot_update_text = f"Ultima atualizacao: {ts.strftime('%d/%m/%Y %H:%M:%S')}"
    else:
        plot_update_text = "Ultima atualizacao: N/D"

    outputs = (
        info_box,
        astro_info_box,
        temp_fig,
        hum_fig,
        rain_fig,
        pressure_fig,
        wind_fig,
        dir_fig,
        wind_rose_fig,
        plot_update_text,
        html.Span(
            f"Estação Meteorológica: {loop_status}",
            title=loop_hint,
            className='status-indicator',
            style={'color': loop_color}
        ),
        html.Span(
            f"Câmera de todo céu: {'Conectado' if camera_connected else 'Desconectado'}",
            className='status-indicator',
            style={'color': '#5eb9d2' if camera_connected else '#d95252'}
        ),
        obs_status,
    )

    dashboard_cached_outputs = outputs
    dashboard_last_completed_at = datetime.datetime.now()
    dashboard_last_duration_seconds = max(0.0, time.perf_counter() - callback_started_perf)
    dashboard_duration_samples.append(dashboard_last_duration_seconds)
    dashboard_last_error = None
    dashboard_last_error_at = None
    dashboard_busy_until = None
    return outputs


app.clientside_callback(
    dash.ClientsideFunction(namespace='observationBuzzer', function_name='update'),
    Output('observation-buzzer-toggle', 'children'),
    Output('observation-buzzer-toggle', 'aria-pressed'),
    Output('observation-buzzer-feedback', 'children'),
    Input('observation-status', 'data'),
    Input('observation-buzzer-toggle', 'n_clicks'),
)


@app.callback(
    [
        Output('allsky-source', 'data'),
        Output('last-update-time', 'children'),
    ],
    [
        Input('allsky-interval', 'n_intervals'),
    ]
)
def update_allsky_image(_n_intervals):
    """Update all-sky image without blocking callback execution."""
    global allsky_future, latest_allsky_url, latest_allsky_updated_at
    global allsky_future_started_at, latest_allsky_error, last_allsky_poll
    global allsky_fail_streak, allsky_backoff_seconds

    now = datetime.datetime.now()

    allsky_config = config.get('ALLSKY_CAMERA_CONFIG', 'oculus.yaml')
    if not os.path.isabs(allsky_config):
        allsky_config = os.path.join(os.path.dirname(__file__), allsky_config)

    allsky_interval = max(ALLSKY_MIN_FETCH_INTERVAL_SECONDS, allsky_backoff_seconds)
    if allsky_future is None and (
        last_allsky_poll is None
        or (now - last_allsky_poll).total_seconds() >= allsky_interval
    ):
        _start_allsky_fetch(allsky_config)

    if allsky_future is not None and allsky_future.done():
        try:
            allsky_url = allsky_future.result()
            latest_allsky_url = allsky_url or latest_allsky_url or DEFAULT_BLACK_FRAME_URL
            latest_allsky_updated_at = now
            latest_allsky_error = None
            allsky_fail_streak = 0
            allsky_backoff_seconds = ALLSKY_MIN_FETCH_INTERVAL_SECONDS
        except Exception as e:
            latest_allsky_error = str(e)
            allsky_fail_streak += 1
            allsky_backoff_seconds = min(
                ALLSKY_MAX_BACKOFF_SECONDS,
                ALLSKY_MIN_FETCH_INTERVAL_SECONDS * (2 ** min(allsky_fail_streak, 6)),
            )
        finally:
            allsky_future = None
            allsky_future_started_at = None

    if (
        allsky_future is not None
        and allsky_future_started_at is not None
        and (now - allsky_future_started_at).total_seconds() > ALLSKY_FETCH_TIMEOUT_SECONDS
    ):
        latest_allsky_error = (
            f"Leitura da camera excedeu {ALLSKY_FETCH_TIMEOUT_SECONDS:.1f}s; reiniciando captura"
        )
        allsky_fail_streak += 1
        allsky_backoff_seconds = min(
            ALLSKY_MAX_BACKOFF_SECONDS,
            ALLSKY_MIN_FETCH_INTERVAL_SECONDS * (2 ** min(allsky_fail_streak, 6)),
        )
        _reset_allsky_executor()

    if latest_allsky_updated_at is not None:
        return (
            latest_allsky_url or DEFAULT_BLACK_FRAME_URL,
            html.Span(f"Última atualização: {latest_allsky_updated_at.strftime('%d/%m/%Y %H:%M:%S')}")
        )

    return latest_allsky_url or DEFAULT_BLACK_FRAME_URL, html.Span("Última atualização: N/D")


@app.callback(
    Output('all-sky-img', 'src'),
    Output('allsky-contours-legend', 'children'),
    Output('allsky-contours-toggle', 'children'),
    Output('allsky-contours-toggle', 'aria-pressed'),
    Output('allsky-contours-toggle', 'disabled'),
    Input('allsky-source', 'data'),
    Input('allsky-contours-toggle', 'n_clicks'),
)
def update_allsky_contours(source, clicks):
    """Toggle per-viewer contours without changing the saved camera image."""
    source = source or DEFAULT_BLACK_FRAME_URL
    enabled = bool((clicks or 0) % 2)
    image_path = os.path.join(os.path.dirname(__file__), 'data', 'allsky', 'latest.jpg')
    if urlparse.urlparse(source).path != '/allsky/latest.jpg' or not os.path.isfile(image_path):
        return source, '', 'Off', 'false', True
    if not enabled:
        return source, '', 'Off', 'false', False
    try:
        with open(image_path, 'rb') as image_file:
            rendered, levels = render_allsky_contours(image_file.read())
    except (OSError, ValueError) as exc:
        app.logger.warning("Não foi possível gerar contornos all-sky: %s", exc)
        return source, f'Contornos indisponíveis: {exc}', 'On', 'true', False
    legend = [html.Span('Brilho relativo:')]
    legend.extend(
        html.Span(f'P{percentile} — {level:.2f}', style={'color': color})
        for percentile, level, color in zip(CONTOUR_PERCENTILES, levels, CONTOUR_COLORS)
    )
    return rendered, legend, 'On', 'true', False


@app.callback(
    [
        Output('inpe-iframe', 'src'),
        Output('inpe-forecast-box', 'children'),
    ],
    [Input('inpe-interval', 'n_intervals')]
)
def update_inpe_iframe(_n_intervals):
    """Refresh INPE resources (satellite iframe and forecast card)."""
    inpe_summary = _get_cached_inpe_forecast_summary()
    return [_build_inpe_url(), _build_inpe_forecast_card(inpe_summary)]


@app.callback(
    [Output('all-sky-img', 'style')],
    [Input('brightness-slider', 'value')]
)
def update_brightness(brightness_value):
    """Update all-sky image brightness based on slider value."""
    return [{'filter': f'brightness({brightness_value}%)'}]


@app.callback(
    [
        Output('dashboard-page', 'style'),
        Output('history-page', 'style'),
        Output('nav-link-live', 'className'),
        Output('nav-link-history', 'className'),
    ],
    [Input('url', 'pathname')]
)
def toggle_pages(pathname):
    if pathname == '/history':
        return {'display': 'none'}, {'display': 'block'}, 'page-nav-link', 'page-nav-link page-nav-link-active'
    return {'display': 'block'}, {'display': 'none'}, 'page-nav-link page-nav-link-active', 'page-nav-link'


@app.callback(
    Output('history-end-date', 'disabled'),
    [Input('history-end-enabled', 'value')]
)
def toggle_history_end_date(end_enabled):
    return 'enabled' not in (end_enabled or [])


@app.callback(
    [
        Output('history-month-selector', 'options'),
        Output('history-month-selector', 'value'),
    ],
    [
        Input('history-month-prev', 'n_clicks'),
        Input('history-month-next', 'n_clicks'),
        Input('history-start-date', 'date'),
        Input('history-end-date', 'date'),
        Input('history-end-enabled', 'value'),
    ],
    [
        State('history-month-selector', 'value'),
        State('history-month-selector', 'options'),
    ]
)
def update_history_month_selector(prev_clicks, next_clicks, start_date, end_date, end_enabled, current_month, current_options):
    del prev_clicks, next_clicks
    selected = current_month or history_default_month_value
    triggered = dash.callback_context.triggered[0]['prop_id'].split('.')[0] if dash.callback_context.triggered else None

    if start_date:
        start_anchor = pd.to_datetime(start_date).date().replace(day=1)
    else:
        start_anchor = history_default_start.replace(day=1)

    end_enabled_flag = 'enabled' in (end_enabled or [])
    if end_enabled_flag and end_date:
        end_anchor = pd.to_datetime(end_date).date().replace(day=1)
    else:
        end_anchor = start_anchor

    month_options = _build_month_options_between(start_anchor, end_anchor)
    option_values = [opt['value'] for opt in month_options]
    if not option_values:
        fallback = [{'label': _month_label_pt(start_anchor.year, start_anchor.month), 'value': start_anchor.strftime('%Y-%m')}]
        month_options = fallback
        option_values = [fallback[0]['value']]

    del current_options

    if triggered == 'history-month-prev':
        candidate = _shift_month_value(selected, -1)
    elif triggered == 'history-month-next':
        candidate = _shift_month_value(selected, 1)
    elif triggered == 'history-start-date' and start_date:
        candidate = pd.to_datetime(start_date).strftime('%Y-%m')
    else:
        candidate = selected

    if candidate in option_values:
        return month_options, candidate
    if candidate > option_values[0]:
        return month_options, option_values[0]
    if candidate < option_values[-1]:
        return month_options, option_values[-1]
    return month_options, option_values[0]


@app.callback(
    [
        Output('history-calendar-plot', 'figure'),
        Output('history-temperature-plot', 'figure'),
        Output('history-pressure-plot', 'figure'),
        Output('history-humidity-plot', 'figure'),
        Output('history-dew-point-plot', 'figure'),
        Output('history-wind-speed-plot', 'figure'),
        Output('history-wind-dir-plot', 'figure'),
        Output('history-stats-heading', 'children'),
        Output('history-stats-table-content', 'children'),
        Output('history-sampling-info', 'children'),
    ],
    [
        Input('history-start-date', 'date'),
        Input('history-end-date', 'date'),
        Input('history-end-enabled', 'value'),
        Input('history-month-selector', 'value'),
        Input('history-parameters-dropdown', 'value'),
        Input('history-stats-mode', 'value'),
        Input('history-calendar-plot', 'clickData'),
        Input('history-sampling-strategy', 'value'),
        Input('history-sampling-points', 'value'),
    ]
)
def update_history_page(start_date, end_date, end_enabled, selected_month, selected_params, stats_mode, click_data, sampling_strategy, sampling_points):
    def _empty_ts_figure(title_text, yaxis_title):
        fig = go.Figure()
        fig.update_layout(
            template='plotly_dark',
            title=title_text,
            xaxis_title='Hora',
            yaxis_title=yaxis_title,
            paper_bgcolor='rgba(0,0,0,0)',
            plot_bgcolor='rgba(0,0,0,0)',
            margin=dict(l=56, r=20, t=64, b=42),
            font=dict(family='DM Sans, Inter, Segoe UI, sans-serif', color='#d8e4f0'),
        )
        fig.update_xaxes(showgrid=True, gridcolor='rgba(120, 146, 170, 0.2)', color='#c8d7e7')
        fig.update_yaxes(showgrid=True, gridcolor='rgba(120, 146, 170, 0.2)', color='#c8d7e7')
        return fig

    if not start_date:
        empty = go.Figure()
        empty.update_layout(template='plotly_dark', title='Sem período selecionado')
        empty_temp = _empty_ts_figure('Temperatura (°C)', '°C')
        empty_pressure = _empty_ts_figure('Pressão Atmosférica (hPa)', 'hPa')
        empty_humidity = _empty_ts_figure('Umidade (%)', '%')
        empty_dew = _empty_ts_figure('Chuva Diária Total (mm)', 'mm')
        empty_wind = _empty_ts_figure('Velocidade do Vento (m/s)', 'm/s')
        empty_dir = _empty_ts_figure('Direção do Vento (°)', 'Direção (°)')
        return (
            empty,
            empty_temp,
            empty_pressure,
            empty_humidity,
            empty_dew,
            empty_wind,
            empty_dir,
            'Estatísticas do Período',
            html.Div('Selecione um período válido.'),
            'Amostragem: N/D',
        )

    params = [p for p in (selected_params or []) if p in HISTORY_PARAMETER_CONFIG]
    if not params:
        params = ['temperature']

    start_ts = pd.to_datetime(start_date)

    try:
        month_anchor = datetime.datetime.strptime(selected_month, '%Y-%m').date().replace(day=1)
    except (TypeError, ValueError):
        month_anchor = start_ts.date().replace(day=1)

    if month_anchor.month == 12:
        month_next = datetime.date(month_anchor.year + 1, 1, 1)
    else:
        month_next = datetime.date(month_anchor.year, month_anchor.month + 1, 1)
    month_last = month_next - datetime.timedelta(days=1)

    month_start_dt = datetime.datetime.combine(month_anchor, datetime.time.min)
    month_end_dt = datetime.datetime.combine(month_last, datetime.time.max)

    end_enabled_flag = 'enabled' in (end_enabled or [])
    if end_enabled_flag and end_date:
        end_ts = pd.to_datetime(end_date) + datetime.timedelta(days=1) - datetime.timedelta(seconds=1)
        if end_ts < start_ts:
            start_ts, end_ts = end_ts, start_ts
        start_dt = start_ts.to_pydatetime()
        end_dt = end_ts.to_pydatetime()
        using_month_scope = False
    else:
        start_dt = month_start_dt
        end_dt = month_end_dt
        using_month_scope = True

    df = db.get_readings_between(start_dt, end_dt)
    if not df.empty:
        df = df.sort_values('date')

    month_df = db.get_readings_between(month_start_dt, month_end_dt)
    month_day_counts = pd.Series(dtype=int)
    rainy_days_set = set()
    high_wind_days_set = set()
    dew_ge_temp_days_set = set()
    danger_days_set = set()
    if not month_df.empty:
        month_df = month_df.sort_values('date')
        month_day_counts = month_df.groupby(month_df['date'].dt.floor('D')).size()
        danger_columns = ('date', 'wind_speed', 'rain_hour', 'temperature', 'dew_point')
        danger_days_set = danger_days(
            dict(zip(danger_columns, values))
            for values in month_df.loc[:, danger_columns].itertuples(index=False, name=None)
        )

        rain_mask = pd.Series(False, index=month_df.index)
        for rain_col in ('rain_min', 'rain_hour', 'rain_day'):
            if rain_col in month_df.columns:
                rain_values = pd.to_numeric(month_df[rain_col], errors='coerce').fillna(0.0)
                rain_mask = rain_mask | (rain_values > 0.0)
        if rain_mask.any():
            rainy_days_set = {
                ts.date() for ts in month_df.loc[rain_mask, 'date'].dt.floor('D').unique()
            }

        if 'wind_speed' in month_df.columns:
            wind_values = pd.to_numeric(month_df['wind_speed'], errors='coerce')
            day_max_wind = wind_values.groupby(month_df['date'].dt.floor('D')).max()
            high_wind_days_set = {
                ts.date() for ts, value in day_max_wind.items()
                if pd.notna(value) and float(value) > HISTORY_HIGH_WIND_LIMIT_MS
            }

        if 'dew_point' in month_df.columns and 'temperature' in month_df.columns:
            dew_values = pd.to_numeric(month_df['dew_point'], errors='coerce')
            temp_values = pd.to_numeric(month_df['temperature'], errors='coerce')
            dew_ge_temp_mask = dew_values.notna() & temp_values.notna() & (dew_values >= temp_values)
            if dew_ge_temp_mask.any():
                dew_ge_temp_days_set = {
                    ts.date() for ts in month_df.loc[dew_ge_temp_mask, 'date'].dt.floor('D').unique()
                }

    # Coverage ratio per day: actual records / expected records.
    # Expected is based on configured persistence cadence.
    save_interval_seconds = max(1, int(config.get('DATABASE_SAVE_INTERVAL_SECONDS', 30)))
    expected_full_day = int(round((24 * 60 * 60) / save_interval_seconds))
    calendar_start = month_anchor - datetime.timedelta(days=month_anchor.weekday())
    now_local = datetime.datetime.now()

    z = np.full((6, 7), np.nan)
    custom = np.empty((6, 7), dtype=object)
    custom[:, :] = None
    annotations = []

    selected_day = None
    try:
        point = (click_data or {}).get('points', [None])[0]
        custom_point = point.get('customdata') if isinstance(point, dict) else None
        if custom_point and len(custom_point) >= 5 and bool(custom_point[4]):
            selected_day = pd.to_datetime(custom_point[0]).date()
    except Exception:
        selected_day = None

    coverage_values = []
    for idx in range(42):
        day = calendar_start + datetime.timedelta(days=idx)
        row = idx // 7
        col = idx % 7
        in_month = (day.month == month_anchor.month)

        if in_month:
            day_ts = pd.Timestamp(day)
            actual_count = int(month_day_counts.get(day_ts, 0)) if not month_day_counts.empty else 0

            day_start_dt = datetime.datetime.combine(day, datetime.time.min)
            day_end_dt = day_start_dt + datetime.timedelta(days=1)
            if day > now_local.date():
                expected_count = 0
            elif day == now_local.date():
                covered_seconds = max(0.0, (min(now_local, day_end_dt) - day_start_dt).total_seconds())
                expected_count = int(round(covered_seconds / save_interval_seconds))
            else:
                expected_count = expected_full_day

            coverage = (actual_count / expected_count) if expected_count > 0 else np.nan
            coverage = float(np.clip(coverage, 0.0, 1.0)) if not np.isnan(coverage) else np.nan

            z[row, col] = coverage
            coverage_values.append(coverage)
            custom[row, col] = [
                day.strftime('%d/%m/%Y'),
                actual_count,
                expected_count,
                (coverage * 100.0) if not np.isnan(coverage) else np.nan,
                True,
            ]
        else:
            custom[row, col] = ['', 0, 0, np.nan, False]

        icon_style_base = (
            "display:inline-block;min-width:14px;text-align:center;padding:0 2px;"
            "border-radius:3px;background:rgba(7,13,20,0.58);"
            "text-shadow:0 0 2px rgba(2,6,12,0.95),0 0 6px rgba(2,6,12,0.75);"
            "font-family:\"Font Awesome 6 Free\";font-weight:900;"
        )

        day_icons = []
        if in_month:
            if _is_within_new_moon_window(day):
                day_icons.append(f"<span style='{icon_style_base}color:#32cd32;'>\uf753</span>")
            if day in rainy_days_set:
                day_icons.append(f"<span style='{icon_style_base}color:#39d3ff;'>\uf73d</span>")
            if day in high_wind_days_set:
                day_icons.append(f"<span style='{icon_style_base}color:#ff5b74;'>\uf72e</span>")
            if day in dew_ge_temp_days_set:
                day_icons.append(f"<span style='{icon_style_base}color:#7bd7ff;'>\uf043</span>")

        day_text = f"<b>{day.day}</b>"
        if in_month and day in danger_days_set:
            day_text += f"&nbsp;<span style='{icon_style_base}color:#e74c3c;'>\uf071</span>"
        if day_icons:
            day_text += f"<br>{'&nbsp;'.join(day_icons)}"

        annotations.append(dict(
            x=col,
            y=row,
            text=day_text,
            showarrow=False,
            font=dict(
                size=11,
                color='#dbe8f5' if in_month else 'rgba(173, 190, 206, 0.35)',
            ),
        ))

    selected_day_shape = []
    if selected_day is not None and selected_day.month == month_anchor.month and selected_day.year == month_anchor.year:
        selected_idx = (selected_day - calendar_start).days
        if 0 <= selected_idx < 42:
            selected_row = selected_idx // 7
            selected_col = selected_idx % 7
            selected_day_shape = [dict(
                type='rect',
                x0=selected_col - 0.5,
                x1=selected_col + 0.5,
                y0=selected_row - 0.5,
                y1=selected_row + 0.5,
                line=dict(color='#f3f8fd', width=2),
                fillcolor='rgba(0,0,0,0)',
            )]

    calendar_fig = go.Figure(
        data=[
            go.Heatmap(
                z=z,
                x=list(range(7)),
                y=list(range(6)),
                customdata=custom,
                zmin=0,
                zmax=1,
                colorscale=[
                    [0.0, '#3d2228'],
                    [0.5, '#5a4d2a'],
                    [1.0, '#1f4a3a'],
                ],
                xgap=2,
                ygap=2,
                colorbar={
                    'title': {'text': 'Dados adquiridos (%)', 'side': 'right'},
                    'tickvals': [0.0, 0.25, 0.5, 0.75, 1.0],
                    'ticktext': ['0', '25', '50', '75', '100'],
                    'lenmode': 'pixels',
                    'len': 250,
                    'y': 0.5,
                    'yanchor': 'middle',
                    'thicknessmode': 'pixels',
                    'thickness': 12,
                },
                hovertemplate=(
                    'Data: %{customdata[0]}<br>'
                    'Registros: %{customdata[1]} / %{customdata[2]}<br>'
                    'Cobertura: %{customdata[3]:.1f}%<extra></extra>'
                ),
            )
        ]
    )
    calendar_fig.update_layout(
        template='plotly_dark',
        title='',
        xaxis_title='',
        yaxis_title='',
        autosize=False,
        paper_bgcolor='rgba(0,0,0,0)',
        plot_bgcolor='rgba(0,0,0,0)',
        margin=dict(l=44, r=20, t=28, b=40),
        height=386,
        font=dict(family='DM Sans, Inter, Segoe UI, sans-serif', color='#d8e4f0'),
        annotations=annotations,
        shapes=selected_day_shape,
    )
    calendar_fig.update_xaxes(
        tickmode='array',
        tickvals=list(range(7)),
        ticktext=['Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb', 'Dom'],
        showgrid=True,
        gridcolor='rgba(120, 146, 170, 0.18)',
        color='#c8d7e7',
        zeroline=False,
        constrain='domain',
    )
    calendar_fig.update_yaxes(
        tickmode='array',
        tickvals=list(range(6)),
        ticktext=[''] * 6,
        showgrid=True,
        gridcolor='rgba(120, 146, 170, 0.12)',
        autorange='reversed',
        zeroline=False,
        constrain='domain',
    )

    stats_df = df
    stats_scope_start = start_dt
    stats_scope_end = end_dt
    if selected_day is not None:
        selected_start = datetime.datetime.combine(selected_day, datetime.time.min)
        selected_end = datetime.datetime.combine(selected_day, datetime.time.max)
        selected_df = db.get_readings_between(selected_start, selected_end)
        if not selected_df.empty:
            stats_df = selected_df.sort_values('date')
            stats_scope_start = selected_start
            stats_scope_end = selected_end

    if stats_df.empty:
        empty_temp = _empty_ts_figure('Temperatura (°C)', '°C')
        empty_pressure = _empty_ts_figure('Pressão Atmosférica (hPa)', 'hPa')
        empty_humidity = _empty_ts_figure('Umidade (%)', '%')
        empty_dew = _empty_ts_figure('Chuva Diária Total (mm)', 'mm')
        empty_wind = _empty_ts_figure('Velocidade do Vento (m/s)', 'm/s')
        empty_dir = _empty_ts_figure('Direção do Vento (°)', 'Direção (°)')
        stats_content = html.Div('Nenhum dado encontrado para o período selecionado.', className='history-empty-text')
        stats_heading = 'Estatísticas do Período' if not using_month_scope else 'Estatísticas do Mês'
        return (
            calendar_fig,
            empty_temp,
            empty_pressure,
            empty_humidity,
            empty_dew,
            empty_wind,
            empty_dir,
            stats_heading,
            stats_content,
            'Amostragem: 0/0 (0.0%)',
        )

    try:
        requested_points = int(sampling_points) if sampling_points is not None else PLOT_TARGET_POINTS
    except (TypeError, ValueError):
        requested_points = PLOT_TARGET_POINTS
    requested_points = max(50, min(MAX_PLOT_POINTS, requested_points))

    sample_columns = ['temperature', 'pressure', 'humidity', 'dew_point', 'wind_speed', 'wind_dir', 'rain_day']
    plot_df = _sample_history_dataframe(
        stats_df,
        requested_points,
        strategy=sampling_strategy,
        key_columns=sample_columns,
    )

    raw_points = int(len(stats_df))
    sampled_points = int(len(plot_df))
    sample_ratio = (100.0 * sampled_points / raw_points) if raw_points > 0 else 0.0
    sampling_labels = {
        'uniform': 'Uniforme',
        'random': 'Aleatório',
        'local_minmax': 'Min/Max locais',
        'local_median': 'Mediana local',
    }
    sampling_info = (
        f"Amostragem: {sampling_labels.get(sampling_strategy or 'uniform', 'Uniforme')}"
        f" | Pontos: {sampled_points}/{raw_points} ({sample_ratio:.1f}%)"
    )

    temp_series = pd.to_numeric(plot_df.get('temperature', pd.Series(dtype=float)), errors='coerce')
    pressure_series = pd.to_numeric(plot_df.get('pressure', pd.Series(dtype=float)), errors='coerce')
    humidity_series = pd.to_numeric(plot_df.get('humidity', pd.Series(dtype=float)), errors='coerce')
    dew_series = pd.to_numeric(plot_df.get('dew_point', pd.Series(dtype=float)), errors='coerce')
    rain_day_series = pd.to_numeric(plot_df.get('rain_day', pd.Series(dtype=float)), errors='coerce')
    wind_series = pd.to_numeric(plot_df.get('wind_speed', pd.Series(dtype=float)), errors='coerce')
    dir_series = pd.to_numeric(plot_df.get('wind_dir', pd.Series(dtype=float)), errors='coerce')

    dew_ge_temp_mask = temp_series.notna() & dew_series.notna() & (dew_series >= temp_series)
    temp_highlight_x = plot_df.loc[dew_ge_temp_mask, 'date']
    temp_highlight_y = temp_series[dew_ge_temp_mask]

    temp_fig = go.Figure(
        data=[
            go.Scatter(
                x=plot_df['date'],
                y=temp_series,
                mode='lines',
                line={'color': '#ef5c42'},
                name='Temperatura'
            ),
            go.Scatter(
                x=temp_highlight_x,
                y=temp_highlight_y,
                mode='markers',
                marker={'color': '#b05cf6', 'size': 6},
                name='Orvalho >= Temperatura'
            ),
        ],
        layout={
            'template': 'plotly_dark',
            'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf2c8</span>&nbsp;&nbsp;Temperatura (°C)",
            'xaxis': {'title': 'Hora'},
            'yaxis': {'title': '°C'},
            'showlegend': True,
            'legend': {
                'x': 0.5,
                'y': 1.005,
                'xanchor': 'center',
                'yanchor': 'bottom',
                'font': {'size': 13, 'color': '#d8e4f0'},
                'bgcolor': 'rgba(0,0,0,0)',
                'borderwidth': 0,
                'orientation': 'h',
                'itemsizing': 'constant',
                'itemwidth': 30
            },
        }
    )
    pressure_fig = go.Figure(
        data=[go.Scatter(x=plot_df['date'], y=pressure_series, mode='lines', line={'color': '#7eb8ff'}, name='Pressão')],
        layout={'template': 'plotly_dark', 'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf625</span>&nbsp;&nbsp;Pressão Atmosférica (hPa)", 'xaxis': {'title': 'Hora'}, 'yaxis': {'title': 'hPa'}}
    )
    humidity_fig = go.Figure(
        data=[go.Scatter(x=plot_df['date'], y=humidity_series, mode='lines', line={'color': '#47b0d3'}, name='Umidade')],
        layout={'template': 'plotly_dark', 'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf043</span>&nbsp;&nbsp;Umidade (%)", 'xaxis': {'title': 'Hora'}, 'yaxis': {'title': '%'}}
    )
    dew_fig = go.Figure(
        data=[go.Scatter(x=plot_df['date'], y=rain_day_series, mode='lines', line={'color': '#2ea8d5'}, name='Chuva Diária Total')],
        layout={'template': 'plotly_dark', 'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf73d</span>&nbsp;&nbsp;Chuva Diária Total (mm)", 'xaxis': {'title': 'Hora'}, 'yaxis': {'title': 'mm'}}
    )
    wind_fig = go.Figure(
        data=[
            go.Scatter(x=plot_df['date'], y=wind_series, mode='lines', line={'color': '#76d465'}, name='Velocidade do Vento', showlegend=False),
            go.Scatter(x=plot_df['date'], y=np.full(len(plot_df), 10.0), mode='lines', name='10 m/s', line={'color': '#e74c3c', 'width': 2, 'dash': 'dash'})
        ],
        layout={
            'template': 'plotly_dark',
            'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf72e</span>&nbsp;&nbsp;Velocidade do Vento (m/s)",
            'xaxis': {'title': 'Hora'},
            'yaxis': {'title': 'm/s'},
            'showlegend': True,
            'legend': {
                'x': 0.5,
                'y': 1.005,
                'xanchor': 'center',
                'yanchor': 'bottom',
                'font': {'size': 13, 'color': '#d8e4f0'},
                'bgcolor': 'rgba(0,0,0,0)',
                'borderwidth': 0,
                'orientation': 'h',
                'itemsizing': 'constant',
                'itemwidth': 30
            },
        }
    )

    x_range = [plot_df['date'].min(), plot_df['date'].max()] if not plot_df.empty else None
    dir_fig = go.Figure(
        data=[go.Scatter(x=plot_df['date'], y=dir_series, mode='markers', marker={'color': '#7fd1b9', 'size': 6}, name='Direção do Vento')],
        layout={
            'template': 'plotly_dark',
            'title': "<span style='font-family:\"Font Awesome 6 Free\";font-weight:900;'>\uf14e</span>&nbsp;&nbsp;Direção do Vento (°)",
            'xaxis': {'title': 'Hora', 'range': x_range, 'tickangle': 0},
            'yaxis': {
                'title': 'Direção (°)',
                'range': [0, 360],
                'fixedrange': True,
                'tickmode': 'array',
                'tickvals': [0, 90, 180, 270, 360],
                'ticktext': ['N (0°)', 'L (90°)', 'S (180°)', 'O (270°)', '']
            },
        }
    )

    history_figures = [temp_fig, pressure_fig, humidity_fig, dew_fig, wind_fig, dir_fig]
    for figure in history_figures:
        figure.update_layout(
            paper_bgcolor='rgba(0,0,0,0)',
            plot_bgcolor='rgba(0,0,0,0)',
            margin=dict(l=56, r=20, t=64, b=42),
            font=dict(family='DM Sans, Inter, Segoe UI, sans-serif', color='#d8e4f0'),
            hoverlabel=dict(bgcolor='rgba(14, 23, 34, 0.96)', bordercolor='#4a6078', font=dict(color='#ebf2f9')),
        )
        figure.update_xaxes(showgrid=True, gridcolor='rgba(120, 146, 170, 0.2)', color='#c8d7e7')
        figure.update_yaxes(showgrid=True, gridcolor='rgba(120, 146, 170, 0.2)', color='#c8d7e7')

    total_days_scope = max(1, (stats_scope_end.date() - stats_scope_start.date()).days + 1)
    rainy_days_scope = 0
    if not stats_df.empty:
        rain_masks = []
        for rain_col in ('rain_min', 'rain_hour', 'rain_day'):
            if rain_col in stats_df.columns:
                rain_series = pd.to_numeric(stats_df[rain_col], errors='coerce').fillna(0)
                rain_masks.append(rain_series > 0)
        if rain_masks:
            rain_any = rain_masks[0]
            for mask in rain_masks[1:]:
                rain_any = rain_any | mask
            rainy_days_scope = int(stats_df.loc[rain_any, 'date'].dt.floor('D').nunique())

    mode = stats_mode or 'minmax'
    stats_lines = []
    for param, label in HISTORY_STATS_PARAMETER_LABELS.items():
        if param in ('rain_min', 'rain_hour', 'rain_total'):
            continue
        if param not in stats_df.columns:
            continue
        numeric = pd.to_numeric(stats_df[param], errors='coerce')
        valid = numeric.dropna()
        if mode == 'meanstd':
            metrics_text = (
                (f"{valid.mean():.1f} +- {valid.std(ddof=0):.1f}")
                if not valid.empty else
                "N/D +- N/D"
            )
            if param == 'wind_dir' and not valid.empty:
                metrics_text = f"{metrics_text} ({_nearest_cardinal_8(valid.mean())})"
        elif mode == 'medianmad':
            if not valid.empty:
                med = float(valid.median())
                mad = float((valid - med).abs().median())
                metrics_text = f"{med:.1f} | MAD: {mad:.1f}"
                if param == 'wind_dir':
                    metrics_text = f"{metrics_text} ({_nearest_cardinal_8(med)})"
            else:
                metrics_text = "N/D | MAD: N/D"
        else:
            metrics_text = (
                (f"Mín: {valid.min():.1f} | Máx: {valid.max():.1f}")
                if not valid.empty else
                "Mín: N/D | Máx: N/D"
            )
            if param == 'wind_dir' and not valid.empty:
                metrics_text = (
                    f"Mín: {valid.min():.1f} ({_nearest_cardinal_8(valid.min())})"
                    f" | Máx: {valid.max():.1f} ({_nearest_cardinal_8(valid.max())})"
                )

        color_class = HISTORY_STATS_COLOR_CLASS_BY_PARAM.get(param, 'color-location')

        stats_lines.append(
            html.P([
                html.I(className=f"{HISTORY_STATS_ICON_BY_PARAM.get(param, 'fa-solid fa-chart-line')} info-icon"),
                f"{label}: ",
                html.Span(
                    metrics_text,
                    className=color_class
                )
            ])
        )

    if not stats_lines:
        stats_lines.append(html.P('Sem parâmetros numéricos disponíveis.'))

    scope_seconds = max(0.0, (stats_scope_end - stats_scope_start).total_seconds())
    expected_scope_count = int(round((scope_seconds + 1.0) / max(1, int(config.get('DATABASE_SAVE_INTERVAL_SECONDS', 30)))))
    actual_scope_count = int(len(stats_df))
    valid_scope_pct = (100.0 * actual_scope_count / expected_scope_count) if expected_scope_count > 0 else 0.0
    scope_text = f"(regs./disp.): {valid_scope_pct:.1f}% ({actual_scope_count}/{expected_scope_count})"
    stats_lines.append(
        html.P([
            html.I(className='fa-solid fa-cloud-rain info-icon'),
            'Dias com chuva no período: ',
            html.Span(f'{rainy_days_scope}/{total_days_scope}', className='color-location')
        ])
    )

    stats_lines.append(
        html.P([
            html.I(className='fa-solid fa-percent info-icon'),
            'Cobertura: ',
            html.Span(scope_text, className='color-location')
        ])
    )

    stats_heading = 'Estatísticas do Período' if not using_month_scope else 'Estatísticas do Mês'
    stats_content = html.Div(stats_lines, className='info-box history-stats-info-box')
    return (
        calendar_fig,
        temp_fig,
        pressure_fig,
        humidity_fig,
        dew_fig,
        wind_fig,
        dir_fig,
        stats_heading,
        stats_content,
        sampling_info,
    )


@app.callback(
    Output('history-export-download', 'data'),
    [Input('history-export-button', 'n_clicks')],
    [
        State('history-start-date', 'date'),
        State('history-end-date', 'date'),
        State('history-end-enabled', 'value'),
        State('history-month-selector', 'value'),
        State('history-parameters-dropdown', 'value'),
    ],
    prevent_initial_call=True
)
def export_history_csv(n_clicks, start_date, end_date, end_enabled, selected_month, selected_params):
    if not n_clicks or not start_date:
        return dash.no_update

    params = [p for p in (selected_params or []) if p in HISTORY_PARAMETER_CONFIG]
    if not params:
        params = ['temperature']

    start_ts = pd.to_datetime(start_date)

    try:
        month_anchor = datetime.datetime.strptime(selected_month, '%Y-%m').date().replace(day=1)
    except (TypeError, ValueError):
        month_anchor = start_ts.date().replace(day=1)

    if month_anchor.month == 12:
        month_next = datetime.date(month_anchor.year + 1, 1, 1)
    else:
        month_next = datetime.date(month_anchor.year, month_anchor.month + 1, 1)
    month_last = month_next - datetime.timedelta(days=1)

    end_enabled_flag = 'enabled' in (end_enabled or [])
    if end_enabled_flag and end_date:
        end_ts = pd.to_datetime(end_date) + datetime.timedelta(days=1) - datetime.timedelta(seconds=1)
        if end_ts < start_ts:
            start_ts, end_ts = end_ts, start_ts
        start_dt = start_ts.to_pydatetime()
        end_dt = end_ts.to_pydatetime()
    else:
        start_dt = datetime.datetime.combine(month_anchor, datetime.time.min)
        end_dt = datetime.datetime.combine(month_last, datetime.time.max)

    df = db.get_readings_between(start_dt, end_dt)
    if df.empty:
        empty_df = pd.DataFrame(columns=['date'] + params)
        filename = f"oasi_weather_history_{start_dt.strftime('%Y%m%d')}_{end_dt.strftime('%Y%m%d')}.csv"
        return dcc.send_data_frame(empty_df.to_csv, filename=filename, index=False)

    export_cols = ['date'] + [col for col in params if col in df.columns]
    export_df = df[export_cols].copy()
    filename = f"oasi_weather_history_{start_dt.strftime('%Y%m%d')}_{end_dt.strftime('%Y%m%d')}.csv"
    return dcc.send_data_frame(export_df.to_csv, filename=filename, index=False)


# ============================================================================
# Application Entry Point
# ============================================================================

start_acquisition_thread()

if __name__ == '__main__':
    # Application entry point when run directly
    # Bind to all network interfaces to make accessible from other computers
    # Access from other devices at: http://192.168.1.88:<port>
    env_debug = os.getenv('DASH_DEBUG')
    if env_debug is None:
        debug_mode = bool(config.get('DASH_DEBUG', False))
    else:
        debug_mode = env_debug.strip().lower() in ('1', 'true', 'yes', 'on')
    app.run(
        debug=debug_mode,
        host=config['SERVER_HOST'],
        port=config['SERVER_PORT'],
        use_reloader=False,
        dev_tools_hot_reload=False,
        threaded=True,
    )
