from __future__ import annotations

from datetime import datetime, timezone
import json
import sqlite3

import pytest

from app import weather_service


class FakeResponse:
    def __init__(
        self,
        payload: dict[str, object],
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.payload = payload
        self.status = status
        self.headers = headers or {}

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        return False

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_fetch_json_retries_server_errors(monkeypatch, status) -> None:
    requests = []
    delays = []

    def fake_urlopen(request, timeout):
        requests.append(request.full_url)
        if len(requests) == 1:
            raise weather_service.urllib.error.HTTPError(
                request.full_url, status, "Unavailable", {}, None
            )
        return FakeResponse({"ok": True})

    monkeypatch.setattr(weather_service.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(weather_service.time, "sleep", delays.append)

    assert weather_service.fetch_json(
        "https://weather.example.test/forecast", {}, attempts=2
    ) == {"ok": True}
    assert requests == ["https://weather.example.test/forecast?"] * 2
    assert delays == [1]


@pytest.mark.parametrize(
    ("value", "expected"), [("1.2", 2), ("1", 1), ("0.1", 1), ("120", 30)]
)
def test_retry_after_rounds_up_and_caps_delay(value, expected) -> None:
    assert weather_service.parse_retry_after_seconds({"Retry-After": value}) == expected


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [(91, 0), (-91, 0), (0, 181), (0, -181), (float("nan"), 0), (0, float("inf"))],
)
def test_location_rejects_invalid_coordinates(latitude, longitude) -> None:
    with pytest.raises(
        weather_service.WeatherServiceError, match="координаты"
    ) as error:
        weather_service.normalize_location_coordinates(
            {"name": "Тестовый город", "latitude": latitude, "longitude": longitude}
        )
    assert error.value.retryable is True


@pytest.mark.parametrize(("latitude", "longitude"), [(90, 180), (-90, -180), (0, 0)])
def test_location_accepts_coordinate_boundaries(latitude, longitude) -> None:
    assert weather_service.normalize_location_coordinates(
        {
            "name": "Тестовый город",
            "latitude": str(latitude),
            "longitude": str(longitude),
        }
    ) == {"name": "Тестовый город", "latitude": latitude, "longitude": longitude}


def test_fetch_json_retries_after_timeout(monkeypatch) -> None:
    timeouts = []
    retry_delays = []

    def fake_urlopen(request, timeout):
        timeouts.append(timeout)

        if len(timeouts) == 1:
            raise TimeoutError

        return FakeResponse({"ok": True})

    monkeypatch.setattr(
        weather_service.urllib.request,
        "urlopen",
        fake_urlopen,
    )
    monkeypatch.setattr(
        weather_service.time,
        "sleep",
        retry_delays.append,
    )

    payload = weather_service.fetch_json(
        "https://weather.example.test/forecast",
        {"city": "Yekaterinburg"},
        stage="forecast",
        location_name="Екатеринбург",
    )

    assert payload == {"ok": True}
    assert timeouts == [
        weather_service.WEATHER_REQUEST_TIMEOUT_SECONDS,
        weather_service.WEATHER_REQUEST_TIMEOUT_SECONDS,
    ]
    assert retry_delays == [1]


def test_fetch_json_returns_timeout_error_after_all_attempts(monkeypatch) -> None:
    timeouts = []
    retry_delays = []

    def fake_urlopen(request, timeout):
        timeouts.append(timeout)
        raise TimeoutError

    monkeypatch.setattr(
        weather_service.urllib.request,
        "urlopen",
        fake_urlopen,
    )
    monkeypatch.setattr(
        weather_service.time,
        "sleep",
        retry_delays.append,
    )

    with pytest.raises(
        weather_service.WeatherServiceError,
        match="Погодный сервис не ответил вовремя.",
    ) as captured:
        weather_service.fetch_json(
            "https://weather.example.test/forecast",
            {"city": "Yekaterinburg"},
            stage="forecast",
            location_name="Екатеринбург",
        )

    assert timeouts == [
        weather_service.WEATHER_REQUEST_TIMEOUT_SECONDS,
        weather_service.WEATHER_REQUEST_TIMEOUT_SECONDS,
        weather_service.WEATHER_REQUEST_TIMEOUT_SECONDS,
    ]
    assert retry_delays == [1, 2]
    assert captured.value.retryable is True


def test_fetch_json_retries_429_with_capped_retry_after(monkeypatch) -> None:
    requests = []
    retry_delays = []

    def fake_urlopen(request, timeout):
        requests.append((request, timeout))
        raise weather_service.urllib.error.HTTPError(
            request.full_url,
            429,
            "Too Many Requests",
            {"Retry-After": "120"},
            None,
        )

    monkeypatch.setattr(
        weather_service.urllib.request,
        "urlopen",
        fake_urlopen,
    )
    monkeypatch.setattr(
        weather_service.time,
        "sleep",
        retry_delays.append,
    )

    with pytest.raises(weather_service.WeatherServiceError) as captured:
        weather_service.fetch_json(
            "https://weather.example.test/forecast",
            {"city": "Yekaterinburg"},
            attempts=2,
        )

    assert len(requests) == 2
    assert retry_delays == [weather_service.WEATHER_RETRY_AFTER_MAX_SECONDS]
    assert captured.value.retryable is True
    assert (
        captured.value.retry_after_seconds
        == weather_service.WEATHER_RETRY_AFTER_MAX_SECONDS
    )


def test_find_location_returns_cached_location_without_network(monkeypatch) -> None:
    cached_location = {
        "name": "Екатеринбург",
        "admin1": "Свердловская область",
        "country": "Россия",
        "latitude": 56.8519,
        "longitude": 60.6122,
    }
    requested_keys = []

    def fake_get_cached_weather_location(location_key: str):
        requested_keys.append(location_key)
        return cached_location

    def fail_fetch_json(*args, **kwargs):
        raise AssertionError("Network request must not be made for cached location.")

    monkeypatch.setattr(
        weather_service,
        "get_cached_weather_location",
        fake_get_cached_weather_location,
    )
    monkeypatch.setattr(
        weather_service,
        "fetch_json",
        fail_fetch_json,
    )

    location = weather_service.find_location("  Екатеринбург  ")

    assert location == cached_location
    assert requested_keys == ["екатеринбург"]


def test_find_location_saves_new_location_to_cache(monkeypatch) -> None:
    found_location = {
        "name": "Хургада",
        "admin1": "Red Sea",
        "country": "Egypt",
        "latitude": 27.2579,
        "longitude": 33.8116,
    }
    saved_locations = []
    fetch_calls = []

    def fake_fetch_json(*args, **kwargs):
        fetch_calls.append((args, kwargs))
        return {"results": [found_location]}

    def fake_save_cached_weather_location(location_key: str, location: dict) -> None:
        saved_locations.append((location_key, location))

    monkeypatch.setattr(
        weather_service,
        "get_cached_weather_location",
        lambda location_key: None,
    )
    monkeypatch.setattr(
        weather_service,
        "fetch_json",
        fake_fetch_json,
    )
    monkeypatch.setattr(
        weather_service,
        "save_cached_weather_location",
        fake_save_cached_weather_location,
    )

    location = weather_service.find_location("Хургада")

    assert location == found_location
    assert saved_locations == [("хургада", found_location)]
    assert fetch_calls[0][0][0] == weather_service.GEOCODING_API_URL
    assert fetch_calls[0][0][1] == {
        "name": "Хургада",
        "count": 1,
        "language": "ru",
        "format": "json",
    }
    assert fetch_calls[0][1]["stage"] == "geocoding"
    assert fetch_calls[0][1]["location_name"] == "Хургада"


def test_find_location_uses_network_when_derived_cache_is_unavailable(
    monkeypatch,
    caplog,
) -> None:
    found_location = {
        "name": "Хургада",
        "admin1": "Red Sea",
        "country": "Egypt",
        "latitude": 27.2579,
        "longitude": 33.8116,
    }

    monkeypatch.setattr(
        weather_service,
        "get_cached_weather_location",
        lambda location_key: (_ for _ in ()).throw(
            sqlite3.OperationalError("cache unavailable")
        ),
    )
    monkeypatch.setattr(
        weather_service,
        "fetch_json",
        lambda *args, **kwargs: {"results": [found_location]},
    )
    monkeypatch.setattr(
        weather_service,
        "save_cached_weather_location",
        lambda *args: (_ for _ in ()).throw(
            sqlite3.OperationalError("cache unavailable")
        ),
    )

    with caplog.at_level("ERROR"):
        location = weather_service.find_location("Хургада")

    assert location == found_location
    assert "Weather location cache lookup failed" in caplog.text
    assert "Weather location cache write failed" in caplog.text


@pytest.mark.parametrize(
    ("results", "expected_retryable", "expected_message"),
    [
        (
            [],
            False,
            "Не удалось найти населённый пункт. Проверь написание названия.",
        ),
        ("unexpected payload", True, "Не удалось определить местоположение."),
    ],
)
def test_find_location_types_permanent_and_transient_errors(
    monkeypatch,
    results: object,
    expected_retryable: bool,
    expected_message: str,
) -> None:
    monkeypatch.setattr(
        weather_service,
        "get_cached_weather_location",
        lambda location_key: None,
    )
    monkeypatch.setattr(
        weather_service,
        "fetch_json",
        lambda *args, **kwargs: {"results": results},
    )

    with pytest.raises(weather_service.WeatherServiceError) as captured:
        weather_service.find_location("Неизвестный город")

    assert captured.value.retryable is expected_retryable
    assert captured.value.user_message == expected_message


def test_fetch_json_wraps_invalid_utf8_response(monkeypatch) -> None:
    monkeypatch.setattr(
        weather_service,
        "fetch_response_body",
        lambda *args: b"\xff",
    )

    with pytest.raises(
        weather_service.WeatherServiceError,
        match="Погодный сервис вернул некорректный ответ.",
    ) as captured:
        weather_service.fetch_json(
            "https://weather.example.test/forecast",
            {"city": "Yekaterinburg"},
        )

    assert captured.value.retryable is True


@pytest.mark.parametrize(
    ("current_time", "expected_names"),
    [
        (datetime(2026, 7, 7, 2, 59), ("ночью", "утром")),
        (datetime(2026, 7, 7, 3, 0), ("утром", "днём")),
        (datetime(2026, 7, 7, 8, 59), ("утром", "днём")),
        (datetime(2026, 7, 7, 9, 0), ("днём", "вечером")),
        (datetime(2026, 7, 7, 14, 59), ("днём", "вечером")),
        (datetime(2026, 7, 7, 15, 0), ("вечером", "ночью")),
        (datetime(2026, 7, 7, 20, 59), ("вечером", "ночью")),
        (datetime(2026, 7, 7, 21, 0), ("ночью", "утром")),
    ],
)
def test_get_precipitation_periods_selects_upcoming_periods(
    current_time: datetime,
    expected_names: tuple[str, str],
) -> None:
    periods = weather_service.get_precipitation_periods(current_time)

    assert tuple(period[0] for period in periods) == expected_names


def test_get_precipitation_periods_moves_night_to_next_day_after_21() -> None:
    periods = weather_service.get_precipitation_periods(datetime(2026, 7, 7, 21, 15))

    assert periods == (
        (
            "ночью",
            datetime(2026, 7, 8, 0, 0),
            datetime(2026, 7, 8, 6, 0),
        ),
        (
            "утром",
            datetime(2026, 7, 8, 6, 0),
            datetime(2026, 7, 8, 12, 0),
        ),
    )


def test_format_precipitation_line_uses_maximum_probability_in_each_period() -> None:
    result = weather_service.format_precipitation_line(
        {
            "time": [
                "2026-07-07T15:00",
                "2026-07-07T17:00",
                "2026-07-07T18:00",
                "2026-07-07T19:00",
                "2026-07-07T23:00",
                "2026-07-08T00:00",
                "2026-07-08T02:00",
                "2026-07-08T05:00",
            ],
            "precipitation_probability": [100, 100, 30, 70, 55, 20, 90, 80],
        },
        datetime(2026, 7, 7, 15, 15),
    )

    assert result == "Вероятность осадков вечером до 70%, ночью до 90%."


def test_format_precipitation_line_ignores_passed_hours() -> None:
    result = weather_service.format_precipitation_line(
        {
            "time": [
                "2026-07-07T00:00",
                "2026-07-07T01:00",
                "2026-07-07T02:00",
                "2026-07-07T03:00",
                "2026-07-07T04:00",
                "2026-07-07T05:00",
                "2026-07-07T06:00",
                "2026-07-07T07:00",
            ],
            "precipitation_probability": [100, 100, 100, 20, 70, 50, 10, 40],
        },
        datetime(2026, 7, 7, 2, 30),
    )

    assert result == "Вероятность осадков ночью до 70%, утром до 40%."


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (-4.2, "<b>-4 °C</b>"),
        (0, "<b>0 °C</b>"),
        (0.3, "<b>0 °C</b>"),
        (14.1, "<b>+14 °C</b>"),
        (None, "—"),
    ],
)
def test_format_temperature_emphasizes_only_available_values(value, expected) -> None:
    assert weather_service.format_temperature(value) == expected


@pytest.mark.parametrize(
    ("max_temperature", "maximum"),
    [(24.2, " Максимум сегодня — <b>+24 °C</b>."), (None, "")],
)
def test_format_location_forecast_includes_two_precipitation_periods(
    max_temperature, maximum
) -> None:
    result = weather_service.format_location_forecast(
        {
            "name": "Екатеринбург",
            "admin1": "Свердловская область",
        },
        {
            "current": {
                "temperature_2m": 18.4,
                "time": "2026-07-07T09:30",
                "weather_code": 61,
            },
            "daily": {
                "time": ["2026-07-07"],
                "temperature_2m_max": [max_temperature],
                "weather_code": [61],
            },
            "hourly": {
                "time": [
                    "2026-07-07T12:00",
                    "2026-07-07T13:00",
                    "2026-07-07T18:00",
                    "2026-07-07T19:00",
                ],
                "precipitation_probability": [20, 80, 30, 60],
            },
        },
    )

    assert result == (
        "🌧 <b>Екатеринбург · Свердловская область</b>\n"
        f"Сейчас <b>+18 °C</b>, слабый дождь.{maximum}\n"
        "Вероятность осадков днём до 80%, вечером до 60%."
    )


@pytest.mark.parametrize(
    ("name", "escaped_name"),
    [("Екатеринбург", "Екатеринбург"), ("Город <&>", "Город &lt;&amp;&gt;")],
)
def test_format_location_forecast_describes_current_not_daily_weather(
    name, escaped_name
) -> None:
    result = weather_service.format_location_forecast(
        {"name": name},
        {
            "current": {
                "temperature_2m": 17.2,
                "time": "2026-07-07T09:30",
                "weather_code": 61,
            },
            "daily": {
                "time": ["2026-07-07"],
                "temperature_2m_max": [21.1],
                "weather_code": [0],
            },
            "hourly": {
                "time": [],
                "precipitation_probability": [],
            },
        },
    )

    assert result.startswith(f"🌧 <b>{escaped_name}</b>\n")
    assert (
        "Сейчас <b>+17 °C</b>, слабый дождь. Максимум сегодня — <b>+21 °C</b>."
        in result
    )
    assert "ясно" not in result


def test_fetch_forecast_requests_hourly_probability_for_two_days(
    monkeypatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_fetch_json(
        base_url: str,
        params: dict[str, object],
        **kwargs: object,
    ) -> dict[str, object]:
        captured["base_url"] = base_url
        captured["params"] = params
        captured["kwargs"] = kwargs
        return {"ok": True}

    monkeypatch.setattr(weather_service, "fetch_json", fake_fetch_json)

    result = weather_service.fetch_forecast(
        {
            "name": "Екатеринбург",
            "latitude": 56.84,
            "longitude": 60.61,
        }
    )

    assert result == {"ok": True}

    params = captured["params"]
    assert isinstance(params, dict)
    assert captured["base_url"] == weather_service.FORECAST_API_URL
    assert params["latitude"] == 56.84
    assert params["longitude"] == 60.61
    assert params["hourly"] == "precipitation_probability"
    assert params["forecast_days"] == 2
    assert params["timezone"] == "auto"


def test_build_weather_report_uses_neutral_header(monkeypatch) -> None:
    monkeypatch.setattr(
        weather_service,
        "find_location",
        lambda location_name, *, request_attempts: {"name": location_name},
    )
    monkeypatch.setattr(
        weather_service,
        "fetch_forecast",
        lambda location, *, request_attempts: {},
    )
    monkeypatch.setattr(
        weather_service,
        "format_location_forecast",
        lambda location, forecast, *, target_time_utc: "Готовый прогноз",
    )

    result = weather_service.build_weather_report("Екатеринбург")

    assert result.startswith("<b>Прогноз погоды</b>\n\nГотовый прогноз")
    assert "на сегодня" not in result


def test_build_weather_report_raises_when_every_location_fails_transiently(
    monkeypatch,
) -> None:
    def fail_find_location(location_name: str, *, request_attempts: int):
        raise weather_service.WeatherServiceError(
            f"Временный сбой: {location_name}",
            retryable=True,
            retry_after_seconds={"Первый": 5, "Второй": 12}[location_name],
        )

    monkeypatch.setattr(weather_service, "find_location", fail_find_location)

    with pytest.raises(weather_service.WeatherServiceError) as captured:
        weather_service.build_weather_report("Первый;Второй")

    assert captured.value.retryable is True
    assert captured.value.retry_after_seconds == 12


def test_build_weather_report_keeps_partial_success_for_malformed_payload(
    monkeypatch,
) -> None:
    def fake_find_location(location_name: str, *, request_attempts: int):
        return {"name": location_name}

    def fake_fetch_forecast(location: dict, *, request_attempts: int):
        temperature: object = (
            "not-a-temperature" if location["name"] == "Сломанный" else 18.4
        )
        return {
            "current": {
                "temperature_2m": temperature,
                "time": "2026-07-07T09:30",
                "weather_code": 0,
            },
            "daily": {
                "time": ["2026-07-07"],
                "temperature_2m_max": [24.2],
            },
            "hourly": {
                "time": [],
                "precipitation_probability": [],
            },
        }

    monkeypatch.setattr(weather_service, "find_location", fake_find_location)
    monkeypatch.setattr(weather_service, "fetch_forecast", fake_fetch_forecast)

    result = weather_service.build_weather_report("Сломанный;Исправный")

    assert result.count("<b>Прогноз погоды</b>") == 1
    assert "⚠️ <b>Сломанный</b>\nПрогноз временно недоступен." in result
    assert (
        "☀️ <b>Исправный</b>\nСейчас <b>+18 °C</b>, ясно. Максимум сегодня — <b>+24 °C</b>."
        in result
    )
    assert result.count(weather_service.OPEN_METEO_ATTRIBUTION) == 1
    assert result.endswith("\n\n<i>Данные Open-Meteo</i>")


def test_format_location_forecast_uses_target_time_for_periods() -> None:
    result = weather_service.format_location_forecast(
        {
            "name": "Екатеринбург",
            "admin1": "Свердловская область",
        },
        {
            "timezone": "Asia/Yekaterinburg",
            "current": {
                "temperature_2m": 18.4,
                "time": "2026-07-07T08:56",
            },
            "daily": {
                "time": ["2026-07-07"],
                "temperature_2m_max": [24.2],
                "weather_code": [3],
            },
            "hourly": {
                "time": [
                    "2026-07-07T09:00",
                    "2026-07-07T12:00",
                    "2026-07-07T13:00",
                    "2026-07-07T18:00",
                    "2026-07-07T19:00",
                ],
                "precipitation_probability": [15, 20, 80, 30, 60],
            },
        },
        target_time_utc=datetime(2026, 7, 7, 4, 0, tzinfo=timezone.utc),
    )

    assert result.endswith("Вероятность осадков днём до 80%, вечером до 60%.")


def test_get_daily_forecast_index_selects_target_date() -> None:
    result = weather_service.get_daily_forecast_index(
        {
            "time": [
                "2026-07-07",
                "2026-07-08",
            ],
        },
        datetime(2026, 7, 8, 0, 0),
    )

    assert result == 1


def test_get_daily_forecast_index_rejects_missing_target_date() -> None:
    with pytest.raises(weather_service.WeatherServiceError) as captured:
        weather_service.get_daily_forecast_index(
            {"time": ["2026-07-07"]},
            datetime(2026, 7, 8, 0, 0),
        )

    assert captured.value.retryable is True
    assert captured.value.user_message == "Прогноз на эту дату пока недоступен."


@pytest.mark.parametrize(
    (
        "location_timezone",
        "target_time",
        "forecast_time",
        "expected_day",
        "expected_precipitation",
    ),
    [
        (
            "Asia/Yekaterinburg",
            "2026-07-07T15:59:59+00:00",
            "2026-07-07T20:56",
            "Максимум сегодня — <b>+24 °C</b>.",
            "Вероятность осадков вечером до 55%, ночью до 70%.",
        ),
        (
            "Asia/Yekaterinburg",
            "2026-07-07T16:00:00+00:00",
            "2026-07-07T20:56",
            "Максимум завтра — <b>+20 °C</b>.",
            "Вероятность осадков ночью до 70%, утром до 40%.",
        ),
        (
            "Asia/Yekaterinburg",
            "2026-07-07T16:00:01+00:00",
            "2026-07-07T20:56",
            "Максимум завтра — <b>+20 °C</b>.",
            "Вероятность осадков ночью до 70%, утром до 40%.",
        ),
        (
            "Europe/Moscow",
            "2026-07-07T16:00:00+00:00",
            "2026-07-07T18:56",
            "Максимум сегодня — <b>+24 °C</b>.",
            "Вероятность осадков вечером до 99%, ночью до 70%.",
        ),
        (
            "Europe/Moscow",
            "2026-07-07T18:00:00+00:00",
            "2026-07-07T20:56",
            "Максимум завтра — <b>+20 °C</b>.",
            "Вероятность осадков ночью до 70%, утром до 40%.",
        ),
    ],
    ids=["ekb-before-21", "ekb-at-21", "ekb-after-21", "moscow-at-19", "moscow-at-21"],
)
def test_format_location_forecast_switches_day_at_21_in_each_location_timezone(
    location_timezone, target_time, forecast_time, expected_day, expected_precipitation
) -> None:
    result = weather_service.format_location_forecast(
        {"name": "Тестовый город"},
        {
            "timezone": location_timezone,
            "current": {
                "temperature_2m": 18.4,
                "time": forecast_time,
                "weather_code": 0,
            },
            "daily": {
                "time": [
                    "2026-07-07",
                    "2026-07-08",
                ],
                "temperature_2m_max": [24.2, 20.4],
                "weather_code": [3, 0],
            },
            "hourly": {
                "time": [
                    "2026-07-07T19:00",
                    "2026-07-07T20:00",
                    "2026-07-07T21:00",
                    "2026-07-07T23:00",
                    "2026-07-08T00:00",
                    "2026-07-08T02:00",
                    "2026-07-08T05:00",
                    "2026-07-08T06:00",
                    "2026-07-08T07:00",
                    "2026-07-08T11:00",
                ],
                "precipitation_probability": [35, 99, 30, 55, 20, 70, 50, 10, 40, 30],
            },
        },
        target_time_utc=datetime.fromisoformat(target_time),
    )

    assert f"Сейчас <b>+18 °C</b>, ясно. {expected_day}" in result
    assert result.endswith(expected_precipitation)
