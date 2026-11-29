"""Tests für Coordinator-Kernlogik: Batterie-Dedup, Merged-PUT-Guard, Auth-Mapping,
Geräte-Metadaten aus /v3/users/{abbId}/devices und Key-Rotation."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from freezegun import freeze_time
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.abb_smart_ems.const import (
    CLOUD_BASE,
    CONF_ABB_ID,
    CONF_API_KEY,
    CONF_HOST,
    CONF_MODE,
    CONF_SCHEME,
    DOMAIN,
    MODE_CLOUD,
    MODE_LOCAL,
)
from custom_components.abb_smart_ems.coordinator import SmartEmsCoordinator

HOST = "192.168.1.100"
POINT_URL = f"http://{HOST}/v2/point"
DEVICES_URL = f"http://{HOST}/v2/devices"
LOGIN_URL = f"{CLOUD_BASE}/v3/auth/refresh"

ABB_ID = "002A0001"
STREAM_URL = f"{CLOUD_BASE}/v3/users/{ABB_ID}/data/stream"
CLOUD_DEVICES_URL = f"{CLOUD_BASE}/v3/users/{ABB_ID}/devices"
STATS_URL = f"{CLOUD_BASE}/v1/statistics/gateways/{ABB_ID}"
LOGIN_RESPONSE = {
    "access_token": "tok",
    "token_type": "Bearer",
    "expires_in": 3600,
}
EMPTY_STATS = {
    "production": 0,
    "consumption": 0,
    "selfConsumption": 0,
    "selfConsumptionRate": None,
    "autarchyDegree": None,
}


def _local_entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MODE: MODE_LOCAL, CONF_HOST: HOST, CONF_SCHEME: "http"},
        unique_id=f"local_{HOST}",
    )
    entry.add_to_hass(hass)
    return entry


def _cloud_entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_MODE: MODE_CLOUD,
            CONF_ABB_ID: ABB_ID,
            CONF_API_KEY: "key-1",
        },
        unique_id=f"{DOMAIN}_{ABB_ID}",
    )
    entry.add_to_hass(hass)
    return entry


async def test_battery_daily_sum_dedups_same_stream_point(hass, aioclient_mock):
    """Gleicher Stream-Timestamp t → bcWh/bdWh nicht doppelt summieren."""
    entry = _local_entry(hass)
    aioclient_mock.get(DEVICES_URL, json=[])
    aioclient_mock.get(
        POINT_URL,
        json={"t": "2026-07-05T10:00:00Z", "iv": 10, "bcWh": 5.0, "bdWh": 1.0},
    )

    coord = SmartEmsCoordinator(hass, entry)
    await coord.async_refresh()
    assert coord.last_update_success
    assert coord.data["stat_bat_charge"] == 5.0
    assert coord.data["stat_bat_discharge"] == 1.0

    # Zweiter Poll mit identischem t → Summen unverändert
    await coord.async_refresh()
    assert coord.data["stat_bat_charge"] == 5.0
    assert coord.data["stat_bat_discharge"] == 1.0

    # Neuer Datenpunkt (anderes t) → Summen wachsen
    aioclient_mock.clear_requests()
    aioclient_mock.get(DEVICES_URL, json=[])
    aioclient_mock.get(
        POINT_URL,
        json={"t": "2026-07-05T10:00:10Z", "iv": 10, "bcWh": 5.0, "bdWh": 1.0},
    )
    await coord.async_refresh()
    assert coord.data["stat_bat_charge"] == 10.0
    assert coord.data["stat_bat_discharge"] == 2.0


async def test_battery_daily_sum_skips_points_without_timestamp(hass, aioclient_mock):
    """Punkte ohne Stream-Timestamp t → nicht summieren (kein Dedup möglich)."""
    entry = _local_entry(hass)
    aioclient_mock.get(DEVICES_URL, json=[])
    aioclient_mock.get(POINT_URL, json={"iv": 10, "bcWh": 5.0, "bdWh": 1.0})

    coord = SmartEmsCoordinator(hass, entry)
    await coord.async_refresh()
    await coord.async_refresh()

    assert coord.last_update_success
    assert coord.data["stat_bat_charge"] == 0.0
    assert coord.data["stat_bat_discharge"] == 0.0


async def test_cloud_grid_import_zero_at_night_despite_rest_stats_consumption(hass, aioclient_mock):
    """iW=0 (Netz unbeteiligt, Batterie deckt Verbrauch) → stat_grid_import bleibt 0,
    auch wenn die REST-Tagesstatistik consumption>0 und selfConsumption=0 zeigt (Upstream ha-solarmanager, Issue #25)."""
    entry = _cloud_entry(hass)
    aioclient_mock.post(LOGIN_URL, json=LOGIN_RESPONSE)
    aioclient_mock.get(CLOUD_DEVICES_URL, json=[])
    aioclient_mock.get(STREAM_URL, json={"t": "2026-08-01T02:00:00Z", "iv": 10, "iW": 0, "eW": 0})
    aioclient_mock.get(
        STATS_URL,
        json={
            "production": 0,
            "consumption": 500,
            "selfConsumption": 0,
            "selfConsumptionRate": 0,
            "autarchyDegree": 100,
        },
    )

    coord = SmartEmsCoordinator(hass, entry)
    await coord.async_refresh()
    assert coord.last_update_success
    assert coord.data["stat_grid_import"] == 0.0
    assert coord.data["stat_grid_export"] == 0.0
    assert coord.data["stat_consumption"] == 500  # REST-Wert bleibt unverändert Quelle

    await coord.async_refresh()
    assert coord.data["stat_grid_import"] == 0.0


async def test_cloud_grid_import_accumulates_over_time(hass, aioclient_mock):
    """iW>0 über ein definiertes Zeitintervall → stat_grid_import wächst um P*dt/3600."""
    entry = _cloud_entry(hass)
    aioclient_mock.post(LOGIN_URL, json=LOGIN_RESPONSE)
    aioclient_mock.get(CLOUD_DEVICES_URL, json=[])
    aioclient_mock.get(STREAM_URL, json={"t": "2026-08-01T10:00:00Z", "iv": 10, "iW": 1200, "eW": 0})
    aioclient_mock.get(
        STATS_URL,
        json={
            "production": 0,
            "consumption": 0,
            "selfConsumption": 0,
            "selfConsumptionRate": None,
            "autarchyDegree": None,
        },
    )

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        await coord.async_refresh()
        assert coord.data["stat_grid_import"] == 0.0  # erster Poll: kein vorheriges _cloud_grid_t

        frozen.tick(delta=timedelta(seconds=30))
        await coord.async_refresh()
        assert coord.data["stat_grid_import"] == pytest.approx(10.0)  # 1200W * 30s/3600
        assert coord.data["stat_grid_export"] == 0.0


async def test_cloud_login_auth_error_maps_to_config_entry_auth_failed(hass, aioclient_mock):
    """Abgelehnter API Key beim ersten Tausch → ConfigEntryAuthFailed (löst den Reauth-Flow aus)."""
    entry = _cloud_entry(hass)
    aioclient_mock.post(LOGIN_URL, status=401)

    coord = SmartEmsCoordinator(hass, entry)
    await coord.async_refresh()
    await hass.async_block_till_done()

    assert not coord.last_update_success
    assert isinstance(coord.last_exception, ConfigEntryAuthFailed)


async def test_cloud_device_meta_from_v3_devices(hass, aioclient_mock):
    """Geräte-Metadaten aus /v3/users/{abbId}/devices: tag ist ein String, das
    Modell steht in deviceKey, Fahrzeuge tragen ihren Namen in carName."""
    entry = _cloud_entry(hass)
    aioclient_mock.post(LOGIN_URL, json=LOGIN_RESPONSE)
    aioclient_mock.get(STREAM_URL, json={"t": "2026-08-01T10:00:00Z", "iv": 10})
    aioclient_mock.get(STATS_URL, json=EMPTY_STATS)
    aioclient_mock.get(
        CLOUD_DEVICES_URL,
        json=[
            {
                "_id": "bat1",
                "type": "battery",
                "tag": "Hausspeicher",
                "deviceKey": "BYD HVS",
                "data": {"batteryMode": 1},
            },
            {"_id": "car1", "type": "car", "tag": "", "carName": "ID.4"},
            {"_id": "wh1", "type": "waterheater", "deviceKey": "myPV AC THOR"},
            {"_id": "sw1", "type": "switches"},
            {"_id": "old1", "type": "Battery", "tag": {"name": "Alt-Format"}},
            {"type": "inverter", "tag": "ohne ID"},
            "kein Objekt",
        ],
    )

    coord = SmartEmsCoordinator(hass, entry)
    await coord.async_refresh()

    assert coord.last_update_success
    assert set(coord.device_meta) == {"bat1", "car1", "wh1", "sw1", "old1"}
    assert coord.get_device_name("bat1") == "Hausspeicher"
    assert coord.get_device_model("bat1") == "BYD HVS"
    assert coord.device_meta["bat1"]["type"] == "battery"
    assert coord.device_meta["bat1"]["raw"]["data"] == {"batteryMode": 1}
    assert coord.get_device_name("car1") == "ID.4"
    assert coord.get_device_name("wh1") == "myPV AC THOR"
    assert coord.get_device_name("sw1") == "switches"
    assert coord.get_device_model("sw1") is None
    assert coord.get_device_name("old1") == "Alt-Format"


async def test_cloud_rotated_api_key_is_persisted_in_entry(hass, aioclient_mock):
    """Key-Rotation im laufenden Betrieb: der neue Key landet sofort im Config-Entry.

    Sonst stünde nach dem nächsten HA-Neustart der entwertete Key in der
    Konfiguration und die Integration wäre ausgesperrt.
    """
    entry = _cloud_entry(hass)
    aioclient_mock.post(LOGIN_URL, json={**LOGIN_RESPONSE, "refresh_token": "key-2"})
    aioclient_mock.get(CLOUD_DEVICES_URL, json=[])
    aioclient_mock.get(STREAM_URL, json={"t": "2026-08-01T10:00:00Z", "iv": 10})
    aioclient_mock.get(STATS_URL, json=EMPTY_STATS)

    coord = SmartEmsCoordinator(hass, entry)
    await coord.async_refresh()

    assert coord.last_update_success
    assert entry.data[CONF_API_KEY] == "key-2"
    assert entry.data[CONF_ABB_ID] == ABB_ID


async def test_cloud_polling_respects_rate_limits(hass, aioclient_mock):
    """Viele Polls → genau ein Token-Tausch, Geräte/Statistik nur nach Ablauf ihres TTL.

    Limits der ABB-Cloud: 500 Abfragen pro Stunde und Endpunkt, 50 pro Stunde
    für /v3/auth/refresh.
    """
    entry = _cloud_entry(hass)
    aioclient_mock.post(LOGIN_URL, json=LOGIN_RESPONSE)
    aioclient_mock.get(CLOUD_DEVICES_URL, json=[])
    aioclient_mock.get(STREAM_URL, json={"t": "2026-08-01T10:00:00Z", "iv": 10})
    aioclient_mock.get(STATS_URL, json=EMPTY_STATS)

    coord = SmartEmsCoordinator(hass, entry)
    for _ in range(6):
        await coord.async_refresh()

    paths = [(m, u.path) for m, u, *_ in aioclient_mock.mock_calls]
    assert paths.count(("POST", "/v3/auth/refresh")) == 1
    assert paths.count(("GET", f"/v3/users/{ABB_ID}/data/stream")) == 6
    assert paths.count(("GET", f"/v3/users/{ABB_ID}/devices")) == 1
    assert paths.count(("GET", f"/v1/statistics/gateways/{ABB_ID}")) == 1


async def test_put_battery_merged_refuses_without_cached_settings(hass):
    """Ohne gecachte Settings kein PUT — sonst reseten Backend-Defaults andere Felder."""
    entry = _cloud_entry(hass)
    coord = SmartEmsCoordinator(hass, entry)
    coord.client = AsyncMock()
    coord.device_meta = {}

    with pytest.raises(HomeAssistantError):
        await coord.async_put_battery_merged("dev1", {"batteryMode": 1})

    coord.client.put_battery_settings.assert_not_awaited()


async def test_put_battery_merged_sends_full_settings_object(hass):
    """Merged-PUT überlagert Änderungen über die gecachten Settings."""
    entry = _cloud_entry(hass)
    coord = SmartEmsCoordinator(hass, entry)
    coord.client = AsyncMock()
    coord.async_refresh_device_meta = AsyncMock()
    coord.device_meta = {
        "dev1": {
            "raw": {
                "data": {
                    "batteryMode": 0,
                    "upperSocLimit": 90,
                    "lowerSocLimit": 10,
                    "unrelatedField": "ignored",
                }
            }
        }
    }

    await coord.async_put_battery_merged("dev1", {"batteryMode": 3})

    coord.client.put_battery_settings.assert_awaited_once()
    _, payload = coord.client.put_battery_settings.await_args.args
    assert payload["batteryMode"] == 3
    assert payload["upperSocLimit"] == 90
    assert payload["lowerSocLimit"] == 10
    # Nur Whitelist-Felder (BATTERY_PUT_FIELDS) werden mitgesendet
    assert "unrelatedField" not in payload


async def test_put_battery_merged_carries_aria_settings_only_when_set(hass):
    """Aria-Felder (mpc…) werden zurückgeschrieben, wenn die Cloud Werte liefert —
    aber nie als null, das würde die Schema-Validierung der API ablehnen."""
    entry = _cloud_entry(hass)
    coord = SmartEmsCoordinator(hass, entry)
    coord.client = AsyncMock()
    coord.async_refresh_device_meta = AsyncMock()
    coord.device_meta = {
        "dev1": {
            "raw": {
                "data": {
                    "batteryMode": 6,
                    "mpcLowerSocLimit": 20,
                    "mpcUpperSocLimit": None,
                    "mpcChargingFromGrid": False,
                }
            }
        }
    }

    await coord.async_put_battery_merged("dev1", {"upperSocLimit": 95})

    _, payload = coord.client.put_battery_settings.await_args.args
    assert payload == {
        "batteryMode": 6,
        "upperSocLimit": 95,
        "mpcLowerSocLimit": 20,
        "mpcChargingFromGrid": False,
    }


def _point_with_device(ts: str, i_total: float, e_total: float) -> dict:
    return {
        "t": ts,
        "iv": 10,
        "devices": [{"_id": "dev1", "iWhTotal": i_total, "eWhTotal": e_total}],
    }


def _mock_point(aioclient_mock, point: dict) -> None:
    aioclient_mock.clear_requests()
    aioclient_mock.get(DEVICES_URL, json=[])
    aioclient_mock.get(POINT_URL, json=point)


async def test_device_daily_energy_starts_at_zero_and_resets_at_midnight(hass, aioclient_mock):
    """iWhTotal/eWhTotal sind kumulativ → summiert wird der Zuwachs, um Mitternacht ab 0."""
    await hass.config.async_set_time_zone("UTC")
    entry = _local_entry(hass)
    _mock_point(aioclient_mock, _point_with_device("2026-08-01T23:59:40Z", 1000.0, 200.0))

    with freeze_time("2026-08-01 23:59:40+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        await coord.async_refresh()
        assert coord.last_update_success
        dev = coord.data["devices"][0]
        assert dev["iWhToday"] == 0.0
        assert dev["eWhToday"] == 0.0

        # Gleicher Tag: Tageswert wächst um den Zuwachs des Zählers
        _mock_point(aioclient_mock, _point_with_device("2026-08-01T23:59:50Z", 1100.0, 220.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        dev = coord.data["devices"][0]
        assert dev["iWhToday"] == 100.0
        assert dev["eWhToday"] == 20.0

        # Tageswechsel ohne Zuwachs in diesem Schritt → Tageswert exakt 0
        _mock_point(aioclient_mock, _point_with_device("2026-08-02T00:00:00Z", 1100.0, 220.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        dev = coord.data["devices"][0]
        assert dev["iWhToday"] == 0.0
        assert dev["eWhToday"] == 0.0

        # Neuer Tag zählt vom Gesamtstand um Mitternacht weiter
        _mock_point(aioclient_mock, _point_with_device("2026-08-02T00:00:10Z", 1150.0, 230.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        dev = coord.data["devices"][0]
        assert dev["iWhToday"] == 50.0
        assert dev["eWhToday"] == 10.0


async def test_device_daily_energy_counts_real_gap_after_restart(hass, aioclient_mock):
    """Nach einer Lücke (Neustart/Ausfall) zählt der echte Zuwachs mit — die
    Plausibilitätsgrenze richtet sich nach der verstrichenen Zeit."""
    await hass.config.async_set_time_zone("UTC")
    entry = _local_entry(hass)
    _mock_point(aioclient_mock, _point_with_device("2026-08-01T08:00:00Z", 1000.0, 0.0))

    with freeze_time("2026-08-01 08:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        await coord.async_refresh()

        # 2 h Lücke, in der das Gerät real 20 kWh bezogen hat
        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:00Z", 21_000.0, 0.0))
        frozen.tick(delta=timedelta(hours=2))
        await coord.async_refresh()
        assert coord.data["devices"][0]["iWhToday"] == 20_000.0


async def test_device_daily_energy_survives_counter_reset(hass, aioclient_mock):
    """Zählerreset im Gerät → Tageswert läuft weiter, statt negativ zu werden."""
    await hass.config.async_set_time_zone("UTC")
    entry = _local_entry(hass)
    _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:00Z", 1000.0, 0.0))

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        await coord.async_refresh()

        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:10Z", 1100.0, 0.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["devices"][0]["iWhToday"] == 100.0

        # Zähler springt auf 0 (Reset im Gerät) → kein negativer Wert, nur Resync
        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:20Z", 0.0, 0.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["devices"][0]["iWhToday"] == 100.0

        # Danach zählt der Tageswert vom neuen Stand aus weiter
        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:30Z", 50.0, 0.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["devices"][0]["iWhToday"] == 150.0


async def test_device_daily_energy_ignores_zero_glitch_and_recovery_jump(hass, aioclient_mock):
    """Kurzzeitige 0 mit Rücksprung auf den Gesamtstand darf keinen Tagesverbrauch
    in Höhe des Lebenszählers erzeugen (HA schreibt den Sprung sonst als Statistik)."""
    await hass.config.async_set_time_zone("UTC")
    entry = _local_entry(hass)
    _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:00Z", 2_300_000.0, 0.0))

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        await coord.async_refresh()

        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:10Z", 2_300_300.0, 0.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["devices"][0]["iWhToday"] == 300.0

        # Ausreißer: Stream meldet 0
        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:20Z", 0.0, 0.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["devices"][0]["iWhToday"] == 300.0

        # Rücksprung auf den echten Gesamtstand → nicht plausibel, zählt nicht mit
        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:30Z", 2_300_400.0, 0.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["devices"][0]["iWhToday"] == 300.0

        # Normalbetrieb läuft danach wieder
        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:40Z", 2_300_450.0, 0.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["devices"][0]["iWhToday"] == 350.0


async def test_device_daily_energy_survives_prolonged_zero_outage(hass, aioclient_mock):
    """Gerät meldet über mehrere Polls 0 (getrennt) → auch der spätere Rücksprung
    auf den Gesamtstand darf nicht als Tagesverbrauch gezählt werden."""
    await hass.config.async_set_time_zone("UTC")
    entry = _local_entry(hass)
    _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:00Z", 2_300_000.0, 0.0))

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        await coord.async_refresh()

        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:10Z", 2_300_300.0, 0.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["devices"][0]["iWhToday"] == 300.0

        # Fünf Polls lang 0
        for i in range(5):
            _mock_point(aioclient_mock, _point_with_device(f"2026-08-01T10:00:{20 + i * 10}Z", 0.0, 0.0))
            frozen.tick(delta=timedelta(seconds=10))
            await coord.async_refresh()
            assert coord.data["devices"][0]["iWhToday"] == 300.0

        # Gerät meldet sich mit dem echten Gesamtstand zurück
        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:01:10Z", 2_300_500.0, 0.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["devices"][0]["iWhToday"] == 300.0

        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:01:20Z", 2_300_560.0, 0.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["devices"][0]["iWhToday"] == 360.0


# -------------------- Issue #3 --------------------


def _bat_point(ts: str, bc_wh: float, iv: int = 10) -> dict:
    return {"t": ts, "iv": iv, "bcWh": bc_wh, "bdWh": 0.0}


def _stored_daily(hass_storage, entry) -> dict | None:
    stored = hass_storage.get(f"{DOMAIN}.{entry.entry_id}_daily")
    return None if stored is None else stored["data"]


async def test_daily_counters_saved_periodically_despite_frequent_polls(
    hass, aioclient_mock, hass_storage
):
    """Polls alle 10 s dürfen das Speichern nicht endlos aufschieben (Issue #3)."""
    await hass.config.async_set_time_zone("UTC")
    entry = _local_entry(hass)

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        charge = 0.0
        for i in range(8):  # 0 … 70 s
            _mock_point(aioclient_mock, _bat_point(f"2026-08-01T10:{i // 6:02d}:{i % 6 * 10:02d}Z", 5.0))
            await coord.async_refresh()
            await hass.async_block_till_done()
            charge += 5.0
            if i == 0:
                # Erster Poll schreibt sofort
                assert _stored_daily(hass_storage, entry)["bat_charge_wh"] == 5.0
            elif i < 6:
                # Dazwischen nur vorgemerkt, nicht geschrieben
                assert _stored_daily(hass_storage, entry)["bat_charge_wh"] == 5.0
            frozen.tick(delta=timedelta(seconds=10))

        # Nach 60 s wurde trotz laufender Polls geschrieben
        # (Poll bei 60 s ist der siebte → 7 × 5 Wh)
        assert _stored_daily(hass_storage, entry)["bat_charge_wh"] == 35.0
        assert coord.data["stat_bat_charge"] == charge

        await coord.async_shutdown()


async def test_shutdown_flushes_daily_counters(hass, aioclient_mock, hass_storage):
    """Entladen (Reload/Optionen) schreibt den letzten Stand sofort."""
    await hass.config.async_set_time_zone("UTC")
    entry = _local_entry(hass)

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        _mock_point(aioclient_mock, _bat_point("2026-08-01T10:00:00Z", 5.0))
        await coord.async_refresh()
        _mock_point(aioclient_mock, _bat_point("2026-08-01T10:00:10Z", 5.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert _stored_daily(hass_storage, entry)["bat_charge_wh"] == 5.0

        await coord.async_shutdown()
        await hass.async_block_till_done()
        assert _stored_daily(hass_storage, entry)["bat_charge_wh"] == 10.0


async def test_shutdown_without_restored_store_does_not_overwrite(hass, hass_storage):
    """Ist der Speicher nie geladen worden (Setup gescheitert), nichts überschreiben."""
    entry = _local_entry(hass)
    key = f"{DOMAIN}.{entry.entry_id}_daily"
    hass_storage[key] = {"version": 1, "key": key, "data": {"bat_charge_wh": 1234.0}}

    coord = SmartEmsCoordinator(hass, entry)
    await coord.async_shutdown()
    await hass.async_block_till_done()
    assert hass_storage[key]["data"] == {"bat_charge_wh": 1234.0}


async def test_battery_daily_scales_to_real_point_spacing(hass, aioclient_mock):
    """Stream-Punkte alle 15 s mit iv=10 → bcWh auf 15 s hochrechnen (Issue #3)."""
    await hass.config.async_set_time_zone("UTC")
    entry = _local_entry(hass)

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        _mock_point(aioclient_mock, _bat_point("2026-08-01T10:00:00Z", 10.0))
        await coord.async_refresh()
        assert coord.data["stat_bat_charge"] == 10.0

        for ts in ("10:00:15", "10:00:30", "10:00:45"):
            _mock_point(aioclient_mock, _bat_point(f"2026-08-01T{ts}Z", 10.0))
            frozen.tick(delta=timedelta(seconds=15))
            await coord.async_refresh()
        assert coord.data["stat_bat_charge"] == pytest.approx(10.0 + 3 * 15.0)

        # Verpasster Punkt (20 s Abstand bei iv=10) → doppelt zählen
        _mock_point(aioclient_mock, _bat_point("2026-08-01T10:01:05Z", 10.0))
        frozen.tick(delta=timedelta(seconds=20))
        await coord.async_refresh()
        assert coord.data["stat_bat_charge"] == pytest.approx(55.0 + 20.0)


async def test_battery_daily_does_not_extrapolate_over_outage(hass, aioclient_mock):
    """Lange Lücke (Ausfall/Neustart) → Punkt zählt einfach, keine Hochrechnung;
    ein älterer Punkt als der vorige zählt gar nicht."""
    await hass.config.async_set_time_zone("UTC")
    entry = _local_entry(hass)

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        _mock_point(aioclient_mock, _bat_point("2026-08-01T10:00:00Z", 10.0))
        await coord.async_refresh()

        _mock_point(aioclient_mock, _bat_point("2026-08-01T10:10:00Z", 10.0))
        frozen.tick(delta=timedelta(minutes=10))
        await coord.async_refresh()
        assert coord.data["stat_bat_charge"] == 20.0

        _mock_point(aioclient_mock, _bat_point("2026-08-01T10:09:50Z", 10.0))
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["stat_bat_charge"] == 20.0


async def test_device_daily_counts_coarse_kwh_steps(hass, aioclient_mock):
    """Zähler in 1-kWh-Schritten (ABB B23 via KNX) → Schritte zählen mit, weil die
    Zeit seit der letzten Zähleränderung zählt, nicht seit dem letzten Poll (Issue #3)."""
    await hass.config.async_set_time_zone("UTC")
    entry = _local_entry(hass)

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:00Z", 10_000.0, 0.0))
        await coord.async_refresh()

        total = 10_000.0
        for step in range(3):  # alle 3 min ein 1-kWh-Schritt (≈ 20 kW wäre zu viel, 2 kW real)
            for _ in range(17):
                frozen.tick(delta=timedelta(seconds=10))
                _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:00Z", total, 0.0))
                await coord.async_refresh()
            total += 1000.0
            frozen.tick(delta=timedelta(seconds=10))
            _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:00:00Z", total, 0.0))
            await coord.async_refresh()
            assert coord.data["devices"][0]["iWhToday"] == 1000.0 * (step + 1)


async def test_device_daily_restores_change_time_after_restart(hass, aioclient_mock, hass_storage):
    """Die Zeit der letzten Zähleränderung überlebt den Neustart; alte Speicherstände
    ohne "t" fallen auf den letzten Poll vor dem Neustart zurück."""
    await hass.config.async_set_time_zone("UTC")
    entry = _local_entry(hass)
    key = f"{DOMAIN}.{entry.entry_id}_daily"
    base = 1785578400.0  # 2026-08-01 10:00:00 UTC
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "dev_day": "2026-08-01",
            "dev_t": base + 170,
            "dev_daily": {
                # neu: letzte Änderung vor 3 min
                "dev1:iWhTotal": {"total": 10_000.0, "today": 2000.0, "t": base},
                # alt: ohne "t" → Bezug ist dev_t (10 s vor dem Neustart-Poll)
                "dev1:eWhTotal": {"total": 5_000.0, "today": 0.0},
            },
        },
    }

    with freeze_time("2026-08-01 10:03:00+00:00"):
        coord = SmartEmsCoordinator(hass, entry)
        _mock_point(aioclient_mock, _point_with_device("2026-08-01T10:03:00Z", 11_000.0, 6_000.0))
        await coord.async_refresh()
        dev = coord.data["devices"][0]
        assert dev["iWhToday"] == 3000.0  # 1 kWh in 3 min → plausibel
        assert dev["eWhToday"] == 0.0  # 1 kWh in ≤30 s → verworfen
        await coord.async_shutdown()


async def test_unparseable_stream_timestamp_does_not_break_poll(hass, aioclient_mock):
    """Ein ungültiger Zeitstempel t darf den Poll nicht scheitern lassen."""
    entry = _local_entry(hass)
    coord = SmartEmsCoordinator(hass, entry)
    _mock_point(aioclient_mock, _bat_point("2026-08-01T10:00:00Z", 5.0))
    await coord.async_refresh()
    _mock_point(aioclient_mock, _bat_point("2026-08-01T10:00:60Z", 5.0))
    await coord.async_refresh()
    assert coord.last_update_success
    assert coord.data["stat_bat_charge"] == 10.0
    await coord.async_shutdown()


# -------------------- Netzenergie aus dem Netzzähler --------------------

GRID_METER_META = {"_id": "sm1", "type": "smartmeter", "deviceKey": "Fronius TCP SM"}


def _mock_cloud(aioclient_mock, stream: dict, devices: list) -> None:
    aioclient_mock.clear_requests()
    aioclient_mock.post(LOGIN_URL, json=LOGIN_RESPONSE)
    aioclient_mock.get(CLOUD_DEVICES_URL, json=devices)
    aioclient_mock.get(STREAM_URL, json=stream)
    aioclient_mock.get(STATS_URL, json=EMPTY_STATS)


def _grid_stream(ts: str, i_w: float, i_total: float | None, e_total: float | None = 0.0,
                 dev_id: str = "sm1") -> dict:
    dev: dict = {"_id": dev_id}
    if i_total is not None:
        dev["iWhTotal"] = i_total
    if e_total is not None:
        dev["eWhTotal"] = e_total
    return {"t": ts, "iv": 10, "iW": i_w, "eW": 0, "devices": [dev]}


async def test_grid_energy_from_meter_counts_gap(hass, aioclient_mock):
    """Mit genau einem Netzzähler zählen Netzbezug/-einspeisung auch eine Lücke
    mit, in der nicht gepollt wurde (Neustart, Cloud-Ausfall)."""
    await hass.config.async_set_time_zone("UTC")
    entry = _cloud_entry(hass)

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        _mock_cloud(aioclient_mock, _grid_stream("2026-08-01T10:00:00Z", 1200, 5_000_000, 1_000_000),
                    [GRID_METER_META])
        await coord.async_refresh()
        assert coord.data["stat_grid_import"] == 0.0

        _mock_cloud(aioclient_mock, _grid_stream("2026-08-01T10:00:10Z", 1200, 5_000_004, 1_000_000),
                    [GRID_METER_META])
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["stat_grid_import"] == 4.0

        # 5 min Lücke: Integration über die Zeit lässt sie aus, der Zähler nicht
        _mock_cloud(aioclient_mock, _grid_stream("2026-08-01T10:05:10Z", 1200, 5_000_104, 1_000_002),
                    [GRID_METER_META])
        frozen.tick(delta=timedelta(minutes=5))
        await coord.async_refresh()
        assert coord.data["stat_grid_import"] == 104.0
        assert coord.data["stat_grid_export"] == 2.0
        await coord.async_shutdown()


async def test_grid_energy_ambiguous_meters_fall_back_to_integration(hass, aioclient_mock):
    """Zwei Geräte vom Typ smartmeter → unklar, welcher am Netz sitzt → Integration."""
    await hass.config.async_set_time_zone("UTC")
    entry = _cloud_entry(hass)
    metas = [GRID_METER_META, {"_id": "sm2", "type": "smartmeter"}]

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        _mock_cloud(aioclient_mock, _grid_stream("2026-08-01T10:00:00Z", 1200, 5_000_000), metas)
        await coord.async_refresh()
        _mock_cloud(aioclient_mock, _grid_stream("2026-08-01T10:00:30Z", 1200, 5_000_500), metas)
        frozen.tick(delta=timedelta(seconds=30))
        await coord.async_refresh()
        assert coord.data["stat_grid_import"] == pytest.approx(10.0)  # 1200 W * 30 s
        await coord.async_shutdown()


async def test_grid_energy_negative_meter_total_falls_back_per_direction(hass, aioclient_mock):
    """Meldet der Zähler eine Richtung nicht (Zählerstand -1), gilt dafür die Integration."""
    await hass.config.async_set_time_zone("UTC")
    entry = _cloud_entry(hass)

    def stream(ts, i_total):
        s = _grid_stream(ts, 0, i_total, -1)
        s["eW"] = 3600
        return s

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        _mock_cloud(aioclient_mock, stream("2026-08-01T10:00:00Z", 5_000_000), [GRID_METER_META])
        await coord.async_refresh()
        _mock_cloud(aioclient_mock, stream("2026-08-01T10:00:10Z", 5_000_003), [GRID_METER_META])
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["stat_grid_import"] == 3.0  # Zähler
        assert coord.data["stat_grid_export"] == pytest.approx(10.0)  # 3600 W * 10 s
        await coord.async_shutdown()


async def test_grid_energy_never_drops_when_source_switches(hass, aioclient_mock, hass_storage):
    """Update mitten am Tag: Der integrierte Wert ist schon höher als der Tageswert
    des Zählers → die Ausgabe bleibt stehen, bis der Zähler aufholt (kein Fall,
    den total_increasing als Reset werten würde)."""
    await hass.config.async_set_time_zone("UTC")
    entry = _cloud_entry(hass)
    key = f"{DOMAIN}.{entry.entry_id}_daily"
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {"cloud_grid_day": "2026-08-01", "cloud_grid_import_wh": 500.0,
                 "cloud_grid_export_wh": 0.0},
    }

    with freeze_time("2026-08-01 10:00:00+00:00") as frozen:
        coord = SmartEmsCoordinator(hass, entry)
        _mock_cloud(aioclient_mock, _grid_stream("2026-08-01T10:00:00Z", 0, 5_000_000), [GRID_METER_META])
        await coord.async_refresh()
        assert coord.data["stat_grid_import"] == 500.0

        _mock_cloud(aioclient_mock, _grid_stream("2026-08-01T10:00:10Z", 0, 5_000_300), [GRID_METER_META])
        frozen.tick(delta=timedelta(seconds=10))
        await coord.async_refresh()
        assert coord.data["stat_grid_import"] == 500.0  # Zähler erst bei 300

        _mock_cloud(aioclient_mock, _grid_stream("2026-08-01T10:01:10Z", 0, 5_000_700), [GRID_METER_META])
        frozen.tick(delta=timedelta(minutes=1))
        await coord.async_refresh()
        assert coord.data["stat_grid_import"] == 700.0
        await coord.async_shutdown()


async def test_grid_meter_remembered_when_metadata_unavailable(hass, aioclient_mock, hass_storage):
    """Scheitert das Laden der Geräteliste nach einem Neustart, gilt der zuletzt
    erkannte Netzzähler weiter (sonst Quellwechsel mitten am Tag)."""
    await hass.config.async_set_time_zone("UTC")
    entry = _cloud_entry(hass)
    key = f"{DOMAIN}.{entry.entry_id}_daily"
    base = 1785578400.0  # 2026-08-01 10:00:00 UTC
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "grid_meter": "sm1",
            "dev_day": "2026-08-01",
            "dev_t": base,
            "dev_daily": {
                "sm1:iWhTotal": {"total": 5_000_000.0, "today": 2000.0, "t": base},
                "sm1:eWhTotal": {"total": 1_000_000.0, "today": 0.0, "t": base},
            },
        },
    }

    with freeze_time("2026-08-01 10:10:00+00:00"):
        coord = SmartEmsCoordinator(hass, entry)
        aioclient_mock.clear_requests()
        aioclient_mock.post(LOGIN_URL, json=LOGIN_RESPONSE)
        aioclient_mock.get(CLOUD_DEVICES_URL, status=500)
        aioclient_mock.get(STREAM_URL, json=_grid_stream("2026-08-01T10:10:00Z", 0, 5_000_150, 1_000_000))
        aioclient_mock.get(STATS_URL, json=EMPTY_STATS)
        await coord.async_refresh()
        assert coord.device_meta == {}
        assert coord.data["stat_grid_import"] == 2150.0
        await coord.async_shutdown()
