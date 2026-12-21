from __future__ import annotations
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import html
import json
import logging
import math
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from app.database import (
    get_cached_weather_location,
    save_cached_weather_location,
)
from app.constants import MAX_WEATHER_LOCATIONS, WEATHER_LOCATION_MAX_LENGTH


GEOCODING_API_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_API_URL = "https://api.open-meteo.com/v1/forecast"

OPEN_METEO_ATTRIBUTION = "Данные Open-Meteo"
LOCATION_UNAVAILABLE = "Не удалось определить местоположение."
WEATHER_REQUEST_TIMEOUT_SECONDS = 4
WEATHER_REQUEST_ATTEMPTS = 3
WEATHER_REQUEST_RETRY_DELAYS_SECONDS = (1, 2)
WEATHER_RETRY_AFTER_MAX_SECONDS = 30

LOGGER = logging.getLogger(__name__)
WEATHER_DAY_PARTS = (
    ("ночью", 0),
    ("утром", 6),
    ("днём", 12),
    ("вечером", 18),
)

WEATHER_CODE_DESCRIPTIONS = {
    0: "ясно",
    1: "преимущественно ясно",
    2: "переменная облачность",
    3: "пасмурно",
    45: "туман",
    48: "изморозь",
    51: "слабая морось",
    53: "морось",
    55: "сильная морось",
    56: "слабая ледяная морось",
    57: "ледяная морось",
    61: "слабый дождь",
    63: "дождь",
    65: "сильный дождь",
    66: "слабый ледяной дождь",
    67: "ледяной дождь",
    71: "слабый снег",
    73: "снег",
    75: "сильный снег",
    77: "снежные зёрна",
    80: "слабые ливни",
    81: "ливни",
    82: "сильные ливни",
    85: "слабый снегопад",
    86: "сильный снегопад",
    95: "гроза",
    96: "гроза с градом",
    99: "сильная гроза с градом",
}

WEATHER_CODE_EMOJIS = {
    0: "☀️",
    1: "🌤",
    2: "🌤",
    3: "☁️",
    45: "🌫",
    48: "🌫",
    51: "🌦",
    53: "🌦",
    55: "🌦",
    56: "🌦",
    57: "🌦",
    61: "🌧",
    63: "🌧",
    65: "🌧",
    66: "🌧",
    67: "🌧",
    71: "🌨",
    73: "🌨",
    75: "🌨",
    77: "🌨",
    80: "🌧",
    81: "🌧",
    82: "🌧",
    85: "🌨",
    86: "🌨",
    95: "⛈",
    96: "⛈",
    99: "⛈",
}


class WeatherServiceError(Exception):
    """Raised when weather data cannot be loaded or parsed."""

    def __init__(
        self,
        message: str,
        *,
        user_message: str = "Прогноз временно недоступен.",
        retryable: bool = False,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.user_message = user_message
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


class RetryableWeatherRequestError(Exception):
    """Raised when a weather request can be retried."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


def parse_weather_locations(raw_locations: str) -> list[str]:
    locations = [
        location.strip()
        for location in re.split(r"[;\n]+", raw_locations)
        if location.strip()
    ]

    unique_locations = []
    seen_locations = set()

    for location in locations:
        if len(location) > WEATHER_LOCATION_MAX_LENGTH:
            raise ValueError(
                "Название населённого пункта не должно быть длиннее "
                f"{WEATHER_LOCATION_MAX_LENGTH} символов."
            )

        normalized_location = location.casefold()
        if normalized_location in seen_locations:
            continue

        unique_locations.append(location)
        seen_locations.add(normalized_location)

    if not unique_locations:
        raise ValueError("Укажи хотя бы один населённый пункт.")

    if len(unique_locations) > MAX_WEATHER_LOCATIONS:
        raise ValueError(
            f"Можно указать не больше {MAX_WEATHER_LOCATIONS} населённых пунктов."
        )

    return unique_locations


def build_weather_report(
    raw_locations: str,
    *,
    target_time_utc: datetime | None = None,
    raise_on_error: bool = False,
    request_attempts: int = WEATHER_REQUEST_ATTEMPTS,
) -> str:
    locations = parse_weather_locations(raw_locations)
    location_blocks: list[str] = []
    location_errors: list[WeatherServiceError] = []
    successful_locations = 0

    for location_name in locations:
        try:
            location = find_location(
                location_name,
                request_attempts=request_attempts,
            )
            forecast = fetch_forecast(
                location,
                request_attempts=request_attempts,
            )
            location_blocks.append(
                format_location_forecast(
                    location,
                    forecast,
                    target_time_utc=target_time_utc,
                )
            )
            successful_locations += 1
        except WeatherServiceError as error:
            if raise_on_error:
                raise

            location_errors.append(error)
            location_blocks.append(
                f"⚠️ <b>{escape_html(location_name)}</b>\n{escape_html(error.user_message)}"
            )

    if (
        successful_locations == 0
        and location_errors
        and all(error.retryable for error in location_errors)
    ):
        retry_after_values = [
            error.retry_after_seconds
            for error in location_errors
            if error.retry_after_seconds is not None
        ]
        raise WeatherServiceError(
            "Не удалось получить прогноз ни для одного населённого пункта.",
            retryable=True,
            retry_after_seconds=(
                min(max(retry_after_values), WEATHER_RETRY_AFTER_MAX_SECONDS)
                if retry_after_values
                else None
            ),
        )

    return "\n\n".join(
        [
            "<b>Прогноз погоды</b>",
            *location_blocks,
            f"<i>{OPEN_METEO_ATTRIBUTION}</i>",
        ]
    )


def find_location(
    location_name: str,
    *,
    request_attempts: int = WEATHER_REQUEST_ATTEMPTS,
) -> dict[str, Any]:
    location_key = normalize_location_key(location_name)
    cached_location = get_cached_weather_location_best_effort(location_key)

    if cached_location is not None:
        return cached_location

    payload = fetch_json(
        GEOCODING_API_URL,
        {
            "name": location_name,
            "count": 1,
            "language": "ru",
            "format": "json",
        },
        stage="geocoding",
        location_name=location_name,
        attempts=request_attempts,
    )
    results = payload.get("results")

    if not isinstance(results, list):
        raise WeatherServiceError(
            "Не смог прочитать данные населённого пункта.",
            user_message=LOCATION_UNAVAILABLE,
            retryable=True,
        )

    if not results:
        raise WeatherServiceError(
            "Не нашёл населённый пункт.",
            user_message="Не удалось найти населённый пункт. Проверь написание названия.",
        )

    location = results[0]

    if not isinstance(location, dict):
        raise WeatherServiceError(
            "Не смог прочитать данные населённого пункта.",
            user_message=LOCATION_UNAVAILABLE,
            retryable=True,
        )

    location = normalize_location_coordinates(location)

    save_cached_weather_location_best_effort(location_key, location)

    return location


def normalize_location_coordinates(location: dict[str, Any]) -> dict[str, Any]:
    try:
        latitude = as_location_coordinate(location.get("latitude"), limit=90)
        longitude = as_location_coordinate(location.get("longitude"), limit=180)
    except (TypeError, ValueError, OverflowError) as error:
        raise WeatherServiceError(
            "Не смог прочитать координаты населённого пункта.",
            user_message=LOCATION_UNAVAILABLE,
            retryable=True,
        ) from error

    normalized_location = dict(location)
    normalized_location["latitude"] = latitude
    normalized_location["longitude"] = longitude
    return normalized_location


def as_location_coordinate(value: object, *, limit: float) -> float:
    if value is None or isinstance(value, bool):
        raise ValueError("location coordinate is missing")

    coordinate = float(value)
    if not math.isfinite(coordinate) or not -limit <= coordinate <= limit:
        raise ValueError("location coordinate is outside its valid range")

    return coordinate


def get_cached_weather_location_best_effort(
    location_key: str,
) -> dict[str, Any] | None:
    try:
        return get_cached_weather_location(location_key)
    except sqlite3.Error:
        LOGGER.exception(
            "Weather location cache lookup failed: location_key=%r",
            location_key,
        )
        return None


def save_cached_weather_location_best_effort(
    location_key: str,
    location: dict[str, Any],
) -> None:
    try:
        save_cached_weather_location(location_key, location)
    except sqlite3.Error:
        LOGGER.exception(
            "Weather location cache write failed: location_key=%r",
            location_key,
        )


def fetch_forecast(
    location: dict[str, Any],
    *,
    request_attempts: int = WEATHER_REQUEST_ATTEMPTS,
) -> dict[str, Any]:
    location_name = str(location.get("name") or "Населённый пункт")

    return fetch_json(
        FORECAST_API_URL,
        {
            "latitude": location["latitude"],
            "longitude": location["longitude"],
            "current": (
                "temperature_2m,apparent_temperature,weather_code,wind_speed_10m"
            ),
            "hourly": "precipitation_probability",
            "daily": (
                "weather_code,"
                "temperature_2m_max,"
                "temperature_2m_min,"
                "precipitation_probability_max,"
                "precipitation_sum"
            ),
            "forecast_days": 2,
            "timezone": "auto",
        },
        stage="forecast",
        location_name=location_name,
        attempts=request_attempts,
    )


def fetch_json(
    base_url: str,
    params: dict[str, object],
    *,
    stage: str = "request",
    location_name: str = "unknown",
    timeout_seconds: float = WEATHER_REQUEST_TIMEOUT_SECONDS,
    attempts: int = WEATHER_REQUEST_ATTEMPTS,
) -> dict[str, Any]:
    url = build_url(base_url, params)
    if attempts < 1:
        raise ValueError("attempts must be at least 1.")
    for attempt in range(1, attempts + 1):
        started_at = time.monotonic()

        try:
            raw_body = fetch_response_body(url, timeout_seconds)
        except (OSError, RetryableWeatherRequestError) as error:
            elapsed_seconds = time.monotonic() - started_at
            retrying = attempt < attempts

            log_weather_request_failure(
                stage=stage,
                location_name=location_name,
                attempt=attempt,
                attempts=attempts,
                elapsed_seconds=elapsed_seconds,
                retrying=retrying,
                error=error,
            )

            if not retrying:
                retry_after_seconds = (
                    error.retry_after_seconds
                    if isinstance(error, RetryableWeatherRequestError)
                    else None
                )
                if is_timeout_error(error):
                    raise WeatherServiceError(
                        "Погодный сервис не ответил вовремя.",
                        retryable=True,
                        retry_after_seconds=retry_after_seconds,
                    ) from error

                raise WeatherServiceError(
                    "Погодный сервис временно недоступен.",
                    retryable=True,
                    retry_after_seconds=retry_after_seconds,
                ) from error

            time.sleep(get_weather_request_retry_delay(error, attempt))
            continue

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise WeatherServiceError(
                "Погодный сервис вернул некорректный ответ.",
                retryable=True,
            ) from error

        if not isinstance(payload, dict):
            raise WeatherServiceError(
                "Погодный сервис вернул некорректный ответ.",
                retryable=True,
            )

        return payload

    raise RuntimeError("Weather request retry loop ended unexpectedly.")


def fetch_response_body(url: str, timeout_seconds: float) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "telegram-reminder-bot"},
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            status_code = response.status

            if status_code != 200:
                if status_code == 429:
                    raise RetryableWeatherRequestError(
                        "HTTP status 429",
                        retry_after_seconds=parse_retry_after_seconds(
                            getattr(response, "headers", None)
                        ),
                    )
                if status_code is not None and 500 <= status_code < 600:
                    raise RetryableWeatherRequestError(f"HTTP status {status_code}")

                raise WeatherServiceError("Погодный сервис временно недоступен.")

            return response.read()
    except urllib.error.HTTPError as error:
        if error.code == 429:
            raise RetryableWeatherRequestError(
                "HTTP status 429",
                retry_after_seconds=parse_retry_after_seconds(error.headers),
            ) from error
        if 500 <= error.code < 600:
            raise RetryableWeatherRequestError(f"HTTP status {error.code}") from error

        raise WeatherServiceError("Погодный сервис временно недоступен.") from error


def parse_retry_after_seconds(headers: object) -> int | None:
    get_header = getattr(headers, "get", None)
    if not callable(get_header):
        return None

    raw_value = get_header("Retry-After")
    if raw_value is None:
        return None

    try:
        delay_seconds = float(raw_value)
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(str(raw_value))
        except (TypeError, ValueError, OverflowError):
            return None

        if retry_at.tzinfo is None or retry_at.utcoffset() is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        delay_seconds = (
            retry_at.astimezone(timezone.utc) - datetime.now(timezone.utc)
        ).total_seconds()

    if not math.isfinite(delay_seconds):
        return None

    return min(
        max(math.ceil(delay_seconds), 1),
        WEATHER_RETRY_AFTER_MAX_SECONDS,
    )


def get_weather_request_retry_delay(error: Exception, attempt: int) -> int:
    if (
        isinstance(error, RetryableWeatherRequestError)
        and error.retry_after_seconds is not None
    ):
        return min(
            max(error.retry_after_seconds, 1),
            WEATHER_RETRY_AFTER_MAX_SECONDS,
        )

    retry_delay_index = min(
        attempt - 1,
        len(WEATHER_REQUEST_RETRY_DELAYS_SECONDS) - 1,
    )
    return WEATHER_REQUEST_RETRY_DELAYS_SECONDS[retry_delay_index]


def normalize_location_key(location_name: str) -> str:
    return " ".join(location_name.casefold().split())


def is_timeout_error(error: Exception) -> bool:
    if isinstance(error, TimeoutError):
        return True

    return isinstance(error, urllib.error.URLError) and isinstance(
        error.reason, TimeoutError
    )


def log_weather_request_failure(
    *,
    stage: str,
    location_name: str,
    attempt: int,
    attempts: int,
    elapsed_seconds: float,
    retrying: bool,
    error: Exception,
) -> None:
    LOGGER.warning(
        (
            "Weather request failed: stage=%s location=%r attempt=%s/%s "
            "duration_seconds=%.2f retrying=%s error=%s"
        ),
        stage,
        location_name,
        attempt,
        attempts,
        elapsed_seconds,
        retrying,
        format_weather_request_error(error),
    )


def format_weather_request_error(error: Exception) -> str:
    if isinstance(error, RetryableWeatherRequestError):
        return str(error)

    if isinstance(error, urllib.error.URLError):
        return f"{type(error.reason).__name__}: {error.reason}"

    return type(error).__name__


def build_url(base_url: str, params: dict[str, object]) -> str:
    return f"{base_url}?{urllib.parse.urlencode(params)}"


def format_location_forecast(
    location: dict[str, Any],
    forecast: dict[str, Any],
    *,
    target_time_utc: datetime | None = None,
) -> str:
    current = get_dict(forecast, "current")
    daily = get_dict(forecast, "daily")
    hourly = get_dict(forecast, "hourly")

    current_time = get_forecast_reference_time(
        forecast,
        current,
        target_time_utc=target_time_utc,
    )
    first_period_start = get_precipitation_periods(current_time)[0][1]
    daily_forecast_index = get_daily_forecast_index(
        daily,
        first_period_start,
    )
    current_temperature = format_temperature(current.get("temperature_2m"))
    max_temperature = value_at(daily.get("temperature_2m_max"), daily_forecast_index)
    maximum = ""
    if max_temperature is not None:
        label = format_daily_temperature_label(current_time, first_period_start)
        maximum = f" {label} — {format_temperature(max_temperature)}."
    current_weather_code = current.get("weather_code")
    current_weather = format_weather_code(current_weather_code)
    weather_emoji = format_weather_emoji(current_weather_code)

    return "\n".join(
        [
            f"{weather_emoji} <b>{format_location_name(location)}</b>",
            f"Сейчас {current_temperature}, {current_weather}.{maximum}",
            format_precipitation_line(hourly, current_time),
        ]
    )


def get_dict(payload: dict[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key)
    if not isinstance(value, dict):
        raise WeatherServiceError(
            "Не смог прочитать прогноз погоды.",
            retryable=True,
        )
    return value


def format_location_name(location: dict[str, Any]) -> str:
    name = str(location.get("name") or "Населённый пункт")
    admin1 = normalize_location_part(location.get("admin1"))
    country = normalize_location_part(location.get("country"))

    if admin1 and admin1.casefold() != name.casefold():
        return escape_html(f"{name} · {admin1}")
    if country and country.casefold() != name.casefold():
        return escape_html(f"{name} · {country}")
    return escape_html(name)


def normalize_location_part(value: object) -> str:
    if not value:
        return ""
    return str(value).strip().capitalize()


def escape_html(value: object) -> str:
    return html.escape(str(value), quote=False)


def format_temperature(value: object) -> str:
    if value is None:
        return "—"

    try:
        temperature = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise WeatherServiceError(
            "Не смог прочитать температуру в прогнозе.",
            retryable=True,
        ) from error

    if not math.isfinite(temperature):
        raise WeatherServiceError(
            "Не смог прочитать температуру в прогнозе.",
            retryable=True,
        )

    degrees = round(temperature)
    sign = "+" if degrees > 0 else ""
    return f"<b>{sign}{degrees} °C</b>"


def format_weather_code(value: object) -> str:
    weather_code = parse_weather_code(value)
    if weather_code is None:
        return "погода неизвестна"

    return WEATHER_CODE_DESCRIPTIONS.get(weather_code, "погода неизвестна")


def format_weather_emoji(value: object) -> str:
    weather_code = parse_weather_code(value)
    if weather_code is None:
        return "🌡"

    return WEATHER_CODE_EMOJIS.get(weather_code, "🌡")


def parse_weather_code(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise WeatherServiceError(
            "Не смог прочитать код погоды в прогнозе.",
            retryable=True,
        )

    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise WeatherServiceError(
            "Не смог прочитать код погоды в прогнозе.",
            retryable=True,
        ) from error


def parse_forecast_datetime(value: object) -> datetime:
    if not isinstance(value, str):
        raise WeatherServiceError(
            "Не смог прочитать время прогноза.",
            retryable=True,
        )

    try:
        return datetime.fromisoformat(value)
    except ValueError as error:
        raise WeatherServiceError(
            "Не смог прочитать время прогноза.",
            retryable=True,
        ) from error


def get_forecast_reference_time(
    forecast: dict[str, Any],
    current: dict[str, Any],
    *,
    target_time_utc: datetime | None,
) -> datetime:
    if target_time_utc is None:
        return parse_forecast_datetime(current.get("time"))

    if target_time_utc.tzinfo is None or target_time_utc.utcoffset() is None:
        raise WeatherServiceError("Не смог прочитать время отправки прогноза.")

    timezone_name = forecast.get("timezone")
    if not isinstance(timezone_name, str) or not timezone_name:
        raise WeatherServiceError(
            "Не смог прочитать часовой пояс прогноза.",
            retryable=True,
        )

    try:
        location_timezone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise WeatherServiceError(
            "Не смог прочитать часовой пояс прогноза.",
            retryable=True,
        ) from error

    return target_time_utc.astimezone(location_timezone).replace(tzinfo=None)


def get_daily_forecast_index(
    daily: dict[str, Any],
    reference_time: datetime,
) -> int:
    raw_dates = daily.get("time")
    if not isinstance(raw_dates, list):
        raise WeatherServiceError(
            "Не смог найти прогноз на нужную дату.",
            user_message="Прогноз на эту дату пока недоступен.",
            retryable=True,
        )

    reference_date = reference_time.date().isoformat()
    for index, raw_date in enumerate(raw_dates):
        if raw_date == reference_date:
            return index

    raise WeatherServiceError(
        "Не смог найти прогноз на нужную дату.",
        user_message="Прогноз на эту дату пока недоступен.",
        retryable=True,
    )


def format_daily_temperature_label(
    current_time: datetime,
    daily_forecast_time: datetime,
) -> str:
    if daily_forecast_time.date() > current_time.date():
        return "Максимум завтра"

    return "Максимум сегодня"


def value_at(value: object, index: int) -> object:
    if isinstance(value, list) and 0 <= index < len(value):
        return value[index]

    return None


def get_precipitation_periods(
    current_time: datetime,
) -> tuple[tuple[str, datetime, datetime], tuple[str, datetime, datetime]]:
    first_period_index = ((current_time.hour + 3) // 6) % len(WEATHER_DAY_PARTS)
    first_period_name, first_period_start_hour = WEATHER_DAY_PARTS[first_period_index]

    first_period_start = current_time.replace(
        hour=first_period_start_hour,
        minute=0,
        second=0,
        microsecond=0,
    )
    if first_period_index == 0 and current_time.hour >= 21:
        first_period_start += timedelta(days=1)

    first_period_end = first_period_start + timedelta(hours=6)
    second_period_index = (first_period_index + 1) % len(WEATHER_DAY_PARTS)
    second_period_name = WEATHER_DAY_PARTS[second_period_index][0]
    second_period_start = first_period_end
    second_period_end = second_period_start + timedelta(hours=6)

    return (
        (first_period_name, first_period_start, first_period_end),
        (second_period_name, second_period_start, second_period_end),
    )


def format_precipitation_line(hourly: dict[str, Any], current_time: datetime) -> str:
    parts = []

    for period_name, period_start, period_end in get_precipitation_periods(
        current_time
    ):
        probability = get_period_precipitation_probability(
            hourly,
            current_time=current_time,
            period_start=period_start,
            period_end=period_end,
        )
        if probability is None:
            parts.append(f"{period_name} — нет данных")
        else:
            parts.append(f"{period_name} до {round(probability)}%")

    return f"Вероятность осадков {', '.join(parts)}."


def get_period_precipitation_probability(
    hourly: dict[str, Any],
    *,
    current_time: datetime,
    period_start: datetime,
    period_end: datetime,
) -> float | None:
    raw_times = hourly.get("time")
    raw_probabilities = hourly.get("precipitation_probability")

    if not isinstance(raw_times, list) or not isinstance(raw_probabilities, list):
        raise WeatherServiceError(
            "Не смог прочитать почасовой прогноз осадков.",
            retryable=True,
        )
    if len(raw_times) != len(raw_probabilities):
        raise WeatherServiceError(
            "Не смог прочитать почасовой прогноз осадков.",
            retryable=True,
        )

    first_relevant_time = max(
        period_start,
        round_up_to_hour(current_time),
    )
    probabilities = []

    for raw_time, raw_probability in zip(raw_times, raw_probabilities):
        hourly_time = parse_forecast_datetime(raw_time)
        if not first_relevant_time <= hourly_time < period_end:
            continue

        probability = as_float(raw_probability)
        if probability is not None:
            probabilities.append(probability)

    if not probabilities:
        return None

    return max(probabilities)


def round_up_to_hour(value: datetime) -> datetime:
    rounded = value.replace(minute=0, second=0, microsecond=0)
    if rounded == value:
        return rounded
    return rounded + timedelta(hours=1)


def as_float(value: object) -> float | None:
    if value is None:
        return None

    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise WeatherServiceError(
            "Не смог прочитать почасовой прогноз осадков.",
            retryable=True,
        ) from error

    if not math.isfinite(number):
        raise WeatherServiceError(
            "Не смог прочитать почасовой прогноз осадков.",
            retryable=True,
        )

    return number
