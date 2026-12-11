"""Tests for entry setup behaviour when Amazon blocks us."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.amazon_price_tracker.const import (
    DOMAIN,
    HISTORY,
    SESSIONS,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from custom_components.amazon_price_tracker.exceptions import AmazonBlockedError

# Amazon's "Continue shopping" wall, served with HTTP 200
BLOCKED_PAGE = """
<!DOCTYPE html><html lang="it"><head><title>Amazon.it</title></head><body>
<form method="get" action="/errors_page/validateCaptcha"></form>
</body></html>
"""


@pytest.fixture
def entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Product",
        data={
            "asin": "B09FKN79QR",
            "name": "Test Product",
            "marketplace": "amazon.it",
            "alert_threshold": None,
        },
        unique_id="B09FKN79QR",
    )
    entry.add_to_hass(hass)
    return entry


def _response(text: str) -> MagicMock:
    response = MagicMock()
    response.text = text
    response.status_code = 200
    response.raise_for_status = MagicMock()
    return response


async def test_block_during_setup_still_loads_the_entry(hass, entry):
    """A wall must not fail setup — that hands control to HA's retry ladder.

    See issue #1: failing here produced 40 retries in five hours instead of
    the 30 minute backoff the log promised.
    """
    with patch(
        "custom_components.amazon_price_tracker.session.AmazonSession.async_get",
        AsyncMock(return_value=_response(BLOCKED_PAGE)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.test_product").state == "unavailable"


async def test_network_failure_leaves_the_sensor_unavailable(hass, entry):
    """Setup no longer fails on a fetch error — the coordinator owns the retry."""
    with patch(
        "custom_components.amazon_price_tracker.session.AmazonSession.async_get",
        AsyncMock(side_effect=httpx.ConnectError("no route to host")),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.test_product").state == "unavailable"


async def test_setup_does_not_wait_for_the_first_fetch(hass, entry):
    """Setup must not block on the session queue (N products * ~12s spacing)."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_get(*args, **kwargs):
        started.set()
        await release.wait()
        return _response(BLOCKED_PAGE)

    with patch(
        "custom_components.amazon_price_tracker.session.AmazonSession.async_get",
        _slow_get,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        # Setup returned while the fetch is still in flight
        await asyncio.wait_for(started.wait(), timeout=5)
        assert entry.state is ConfigEntryState.LOADED

        release.set()
        await hass.async_block_till_done()


async def test_a_wall_puts_the_whole_marketplace_in_cooldown(hass, entry):
    """One blocked product must silence the marketplace, not just itself."""
    with patch(
        "custom_components.amazon_price_tracker.session.AmazonSession.async_get",
        AsyncMock(return_value=_response(BLOCKED_PAGE)),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    session = hass.data[DOMAIN][SESSIONS]["amazon.it"]
    assert session.is_blocked is True

    # A second product on the same marketplace is refused without a request
    with pytest.raises(AmazonBlockedError):
        await session.async_get("https://www.amazon.it/dp/B0D6NMDNNX")


async def test_an_amazon_be_entry_moves_to_amazon_com_be(hass):
    """amazon.be is not Amazon (issue #13); saved entries must follow the rename."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Belgian Product",
        data={
            "asin": "B09FKN79QR",
            "name": "Belgian Product",
            "marketplace": "amazon.be",
            "alert_threshold": None,
        },
        unique_id="B09FKN79QR",
        version=1,
        minor_version=1,
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.amazon_price_tracker.session.AmazonSession.async_get",
        AsyncMock(return_value=_response(BLOCKED_PAGE)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.minor_version == 3
    assert entry.data["marketplace"] == "amazon.com.be"
    assert "amazon.com.be" in hass.data[DOMAIN][SESSIONS]


async def test_migration_leaves_other_marketplaces_alone(hass, entry):
    hass.config_entries.async_update_entry(entry, minor_version=1)

    with patch(
        "custom_components.amazon_price_tracker.session.AmazonSession.async_get",
        AsyncMock(return_value=_response(BLOCKED_PAGE)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.minor_version == 3
    assert entry.data["marketplace"] == "amazon.it"


async def test_a_0_6_entry_is_rekeyed_on_asin_and_marketplace(hass, hass_storage):
    """Issue #17: everything keyed on the bare ASIN moves, and nothing is lost.

    The entity keeps its entity_id — the Recorder, min_price and the user's
    automations hang off it — and the price history keeps its window.
    """
    asin, key = "B09FKN79QR", "amazon.de_B09FKN79QR"
    hass_storage[STORAGE_KEY] = {
        "version": STORAGE_VERSION,
        "data": {asin: {"days": {"2026-12-01": 99.0}, "pending_day": None, "pending": []}},
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Old Product",
        data={"asin": asin, "name": "Old Product", "marketplace": "amazon.de"},
        unique_id=asin,
        version=1,
        minor_version=2,
    )
    entry.add_to_hass(hass)

    entities = er.async_get(hass)
    entity = entities.async_get_or_create(
        "sensor", DOMAIN, f"amazon_price_{asin}",
        config_entry=entry, suggested_object_id="old_product",
    )
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, asin)}
    )

    with patch(
        "custom_components.amazon_price_tracker.session.AmazonSession.async_get",
        AsyncMock(return_value=_response(BLOCKED_PAGE)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.minor_version == 3
    assert entry.unique_id == key

    moved = entities.async_get(entity.entity_id)
    assert moved.unique_id == f"amazon_price_{key}"
    assert moved.entity_id == "sensor.old_product"
    assert hass.states.get("sensor.old_product") is not None

    assert dr.async_get(hass).async_get(device.id).identifiers == {(DOMAIN, key)}

    data = hass.data[DOMAIN][HISTORY]._data
    assert asin not in data
    assert data[key]["days"] == {"2026-12-01": 99.0}


async def test_one_asin_on_two_marketplaces_is_two_sensors(hass):
    """Issue #17: two entries, two entities, two devices — nothing shared."""
    entries = []
    for marketplace in ("amazon.it", "amazon.de"):
        entry = MockConfigEntry(
            domain=DOMAIN,
            title=f"Product {marketplace}",
            data={"asin": "B09FKN79QR", "name": f"Product {marketplace}", "marketplace": marketplace},
            unique_id=f"{marketplace}_B09FKN79QR",
            version=1,
            minor_version=3,
        )
        entry.add_to_hass(hass)
        entries.append(entry)

    with patch(
        "custom_components.amazon_price_tracker.session.AmazonSession.async_get",
        AsyncMock(return_value=_response(BLOCKED_PAGE)),
    ):
        # Setting up the first one sets up the domain, and with it the second.
        assert await hass.config_entries.async_setup(entries[0].entry_id)
        await hass.async_block_till_done()

    registry = er.async_get(hass)
    sensors = [
        e for entry in entries
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    ]
    assert len({e.unique_id for e in sensors}) == 2
    assert len({e.device_id for e in sensors}) == 2
