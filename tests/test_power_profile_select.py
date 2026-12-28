"""Tests for the active power profile select and the data behind it."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aioresponses import aioresponses
from homeassistant.exceptions import HomeAssistantError

from custom_components.v2c_cloud import v2c_cloud as api
from custom_components.v2c_cloud.select import V2CPowerProfileSelect

PROFILES = [
    {"name": "SolarMode", "active": True},
    {"name": "Night", "active": False},
]
ENDPOINT = re.compile(r".*/device/personalicepower/v2\?.*")


def _make_select(profiles=PROFILES, *, cloud_usable=True):
    state = {
        "power_profiles": profiles,
        "additional": {"_power_profiles_next_refresh": 9e12},
    }
    coordinator = MagicMock()
    coordinator.data = {"devices": {"dev-1": state}, "pairings": []}
    coordinator.last_update_success = True
    coordinator.async_request_refresh = AsyncMock()
    client = MagicMock()
    client.async_activate_personal_power_profile = AsyncMock()
    runtime_data = MagicMock()
    runtime_data.cloud_commands_available = cloud_usable
    select = V2CPowerProfileSelect(coordinator, client, runtime_data, "dev-1")
    select.async_write_ha_state = MagicMock()
    return select, client, coordinator, state


class TestSelect:
    """State and commands of the entity."""

    def test_shows_active_profile(self):
        select, *_ = _make_select()
        assert select.available
        assert select.options == ["SolarMode", "Night"]
        assert select.current_option == "SolarMode"

    def test_no_active_profile(self):
        select, *_ = _make_select([{"name": "Night", "active": False}])
        assert select.available
        assert select.current_option is None

    def test_unavailable_until_profiles_are_read(self):
        assert not _make_select(None)[0].available

    def test_unavailable_without_cloud(self):
        assert not _make_select(cloud_usable=False)[0].available

    async def test_select_activates_and_refreshes(self):
        select, client, coordinator, state = _make_select()
        await select.async_select_option("Night")
        client.async_activate_personal_power_profile.assert_awaited_once_with(
            "dev-1", "Night"
        )
        assert state["additional"]["_power_profiles_next_refresh"] == 0
        coordinator.async_request_refresh.assert_awaited_once()
        assert select.current_option == "Night"

    @pytest.mark.parametrize(
        "error", [api.V2CRequestError("boom"), api.V2CAuthError("")]
    )
    async def test_failure_restores_real_state(self, error):
        select, client, _, state = _make_select()
        client.async_activate_personal_power_profile.side_effect = error
        with pytest.raises(HomeAssistantError):
            await select.async_select_option("Night")
        assert select.current_option == "SolarMode"
        assert state["additional"]["_power_profiles_next_refresh"] == 0


class TestActivateRequest:
    """HTTP request sent to activate a profile."""

    async def test_request_shape(self, monkeypatch):
        monkeypatch.setattr(api.time, "time", lambda: 1765220000.5)
        with aioresponses() as mocked:
            mocked.post(
                ENDPOINT,
                body="Command executed succesfully",
                content_type="text/plain",
            )
            async with aiohttp.ClientSession() as session:
                client = api.V2CClient(session, "key")
                await client.async_activate_personal_power_profile("dev-1", "Night")
            ((_, url), calls), *_ = mocked.requests.items()
        assert dict(url.query) == {
            "id": "dev-1",
            "name": "Night",
            "updateAt": "1765220000500",
        }
        assert calls[0].kwargs["json"] == {}

    async def test_discarded_change_is_an_error(self):
        with aioresponses() as mocked:
            mocked.post(
                ENDPOINT,
                status=208,
                body="Too old for update",
                content_type="text/plain",
            )
            async with aiohttp.ClientSession() as session:
                client = api.V2CClient(session, "key")
                with pytest.raises(api.V2CRequestError, match="Too old"):
                    await client.async_activate_personal_power_profile("dev-1", "Night")


class TestPolling:
    """Profiles in the coordinator refresh."""

    @staticmethod
    def _client(**profiles):
        client = MagicMock()
        for name in ("reported", "rfid_cards", "version", "current_state_charge"):
            setattr(client, f"async_get_{name}", AsyncMock(return_value={}))
        client.async_list_personal_power_profiles = AsyncMock(**profiles)
        return client

    async def test_read_once_per_interval(self):
        client = self._client(return_value=PROFILES)
        pairings = [{"deviceId": "dev-1"}]
        first = await api.async_gather_devices_state(client, pairings)
        second = await api.async_gather_devices_state(client, pairings, first)
        assert second["dev-1"]["power_profiles"] == PROFILES
        assert client.async_list_personal_power_profiles.await_count == 1

        api.mark_power_profiles_stale(second["dev-1"])
        await api.async_gather_devices_state(client, pairings, second)
        assert client.async_list_personal_power_profiles.await_count == 2

    async def test_interval_scales_with_chargers(self, monkeypatch):
        monkeypatch.setattr(api.time, "time", lambda: 1000.0)
        client = self._client(return_value=[])
        result = await api.async_gather_devices_state(
            client, [{"deviceId": "a"}, {"deviceId": "b"}]
        )
        assert (
            result["a"]["additional"]["_power_profiles_next_refresh"]
            == 1000 + 2 * api.POWER_PROFILES_REFRESH_INTERVAL
        )

    async def test_error_400_keeps_last_known_profiles(self):
        client = self._client(side_effect=api.V2CRequestError("400", status=400))
        previous = {"dev-1": {"power_profiles": PROFILES, "additional": {}}}
        result = await api.async_gather_devices_state(
            client, [{"deviceId": "dev-1"}], previous
        )
        assert result["dev-1"]["power_profiles"] == PROFILES
        assert result["dev-1"]["additional"]["_power_profiles_next_refresh"] > 0
