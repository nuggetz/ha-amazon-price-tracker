from __future__ import annotations

import logging
import re

import httpx
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, SOURCE_IMPORT
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import (
    COORDINATORS,
    DEFAULT_MARKETPLACE,
    DOMAIN,
    DOMAIN_CONFIG,
    HISTORY,
    WISHLIST_ID_RE,
    product_key,
)
from .coordinator import AmazonPriceCoordinator, parse_wishlist_page
from .exceptions import AmazonBlockedError
from .history import PriceHistory
from .session import async_close_sessions, async_get_session

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor"]

SERVICE_FORCE_REFRESH = "force_refresh"
SERVICE_IMPORT_WISHLIST = "import_wishlist"

_FORCE_REFRESH_SCHEMA = vol.Schema({vol.Optional("entity_id"): cv.entity_ids})
_IMPORT_WISHLIST_SCHEMA = vol.Schema(
    {
        vol.Required("url"): cv.string,
        vol.Optional("marketplace"): vol.In(list(DOMAIN_CONFIG.keys())),
        vol.Optional("alert_threshold"): vol.Coerce(float),
    }
)
_WISHLIST_RE = re.compile(WISHLIST_ID_RE, re.IGNORECASE)

# Marketplace keys that were wrong when they shipped. amazon.be is not Amazon —
# the Belgian store is amazon.com.be (issue #13) — so an entry saved with the
# old key has never fetched a real page.
_RENAMED_MARKETPLACES = {"amazon.be": "amazon.com.be"}


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if entry.version > 1:
        return False

    if entry.minor_version < 2:
        data = dict(entry.data)
        old = data.get("marketplace")
        if old in _RENAMED_MARKETPLACES:
            data["marketplace"] = _RENAMED_MARKETPLACES[old]
            _LOGGER.info(
                "Moved %s from %s to %s", entry.data.get("asin"), old, data["marketplace"]
            )
        hass.config_entries.async_update_entry(entry, data=data, minor_version=2)

    if entry.minor_version < 3:
        await _async_key_on_marketplace(hass, entry)
        hass.config_entries.async_update_entry(entry, minor_version=3)

    return True


async def _async_key_on_marketplace(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Re-key a product from its bare ASIN to ASIN + marketplace (issue #17).

    The ASIN is the same on every Amazon store, so keying on it alone refused
    the same product on a second marketplace. Every key moves together — entry,
    entity, device and price history — and the entity keeps its entity_id, so
    the Recorder history, min_price and the user's automations carry on.
    """
    asin = entry.data["asin"]
    key = product_key(entry.data.get("marketplace", DEFAULT_MARKETPLACE), asin)

    if entry.unique_id == asin:
        hass.config_entries.async_update_entry(entry, unique_id=key)

    old_uid, new_uid = f"amazon_price_{asin}", f"amazon_price_{key}"

    @callback
    def _move_entity(entity_entry: er.RegistryEntry) -> dict | None:
        if entity_entry.unique_id == old_uid:
            return {"new_unique_id": new_uid}
        return None

    await er.async_migrate_entries(hass, entry.entry_id, _move_entity)

    devices = dr.async_get(hass)
    if device := devices.async_get_device(identifiers={(DOMAIN, asin)}):
        devices.async_update_device(device.id, new_identifiers={(DOMAIN, key)})

    history = hass.data.setdefault(DOMAIN, {}).get(HISTORY)
    if history is None:
        history = hass.data[DOMAIN][HISTORY] = PriceHistory(hass)
    await history.async_load()
    history.async_rename(asin, key)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    domain_data = hass.data.setdefault(DOMAIN, {})
    coordinators = domain_data.setdefault(COORDINATORS, {})

    # Price history is collected for every product, whatever kind of threshold
    # it uses. Tying collection to the percentage mode would mean that switching
    # a product to it starts a two-week warm-up even on an installation that has
    # been running for a year — the feature would look broken on first use.
    if (history := domain_data.get(HISTORY)) is None:
        history = domain_data[HISTORY] = PriceHistory(hass)
    await history.async_load()

    # Options override the original data for mutable fields (name, alert_threshold)
    name = entry.options.get("name", entry.data["name"])
    # marketplace is immutable (set once at creation, not in options)
    marketplace = entry.data.get("marketplace", DEFAULT_MARKETPLACE)

    coordinator = AmazonPriceCoordinator(
        hass,
        asin=entry.data["asin"],
        name=name,
        marketplace=marketplace,
        history=history,
    )

    coordinators[entry.entry_id] = coordinator

    # The first fetch runs in the background rather than blocking setup.
    #
    # Two reasons. Requests to one marketplace are serialised and spaced, so
    # awaiting here would make the last of N products wait N * ~12s inside
    # async_setup_entry and trip Home Assistant's slow-setup warnings. And
    # raising ConfigEntryNotReady on an anti-bot block would hand control to
    # HA's setup-retry ladder, which retries far more aggressively than our own
    # backoff — that is what produced 40 retries in five hours in issue #1.
    #
    # The sensor reports unavailable until the first fetch lands, and the
    # coordinator's own schedule owns every retry from then on. A wrong ASIN is
    # already caught by the config flow's reachability check, so nothing is lost
    # by not failing setup here.
    entry.async_create_background_task(
        hass,
        coordinator.async_refresh(),
        name=f"{DOMAIN} initial refresh {entry.data['asin']}",
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Reload the entry when the user saves new options so all values stay in sync
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # Register services once for the whole domain
    if not hass.services.has_service(DOMAIN, SERVICE_FORCE_REFRESH):
        hass.services.async_register(
            DOMAIN,
            SERVICE_FORCE_REFRESH,
            _make_force_refresh_handler(hass),
            schema=_FORCE_REFRESH_SCHEMA,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_IMPORT_WISHLIST):
        hass.services.async_register(
            DOMAIN,
            SERVICE_IMPORT_WISHLIST,
            _make_import_wishlist_handler(hass),
            schema=_IMPORT_WISHLIST_SCHEMA,
        )

    return True


def _make_force_refresh_handler(hass: HomeAssistant):
    async def _handle_force_refresh(call: ServiceCall) -> None:
        domain_data: dict[str, AmazonPriceCoordinator] = hass.data.get(DOMAIN, {}).get(
            COORDINATORS, {}
        )
        entity_ids: list[str] | None = call.data.get("entity_id")

        if not entity_ids:
            for coordinator in domain_data.values():
                await coordinator.async_request_refresh()
            return

        registry = er.async_get(hass)
        entry_ids: set[str] = set()
        for entity_id in entity_ids:
            entity_entry = registry.async_get(entity_id)
            if entity_entry and entity_entry.config_entry_id in domain_data:
                entry_ids.add(entity_entry.config_entry_id)

        for entry_id in entry_ids:
            await domain_data[entry_id].async_request_refresh()

    return _handle_force_refresh


def _make_import_wishlist_handler(hass: HomeAssistant):
    async def _handle_import_wishlist(call: ServiceCall) -> None:
        url: str = call.data["url"]
        override_marketplace: str | None = call.data.get("marketplace")
        alert_threshold: float | None = call.data.get("alert_threshold")

        # Parse marketplace and wishlist ID from the URL
        match = _WISHLIST_RE.search(url)
        if not match:
            raise ServiceValidationError(
                f"Invalid wishlist URL: {url!r}. "
                "Expected format: https://www.amazon.xx/hz/wishlist/ls/XXXX"
            )

        marketplace_suffix = match.group(1).lower()   # e.g. "it", "co.uk"
        wishlist_id = match.group(2)
        marketplace = override_marketplace or f"amazon.{marketplace_suffix}"

        if marketplace not in DOMAIN_CONFIG:
            _LOGGER.warning(
                "Marketplace %r not supported, falling back to %s",
                marketplace, DEFAULT_MARKETPLACE,
            )
            marketplace = DEFAULT_MARKETPLACE

        wishlist_url = f"https://www.{marketplace}/hz/wishlist/ls/{wishlist_id}"

        _LOGGER.debug("Fetching wishlist %s", wishlist_url)

        try:
            response = await async_get_session(hass, marketplace).async_get(wishlist_url)
            response.raise_for_status()
        except AmazonBlockedError as err:
            raise ServiceValidationError(
                f"Amazon is currently blocking requests to {marketplace}: {err}"
            ) from err
        except httpx.HTTPStatusError as err:
            raise ServiceValidationError(
                f"Cannot fetch wishlist (HTTP {err.response.status_code}). "
                "Make sure the wishlist is set to Public."
            ) from err
        except httpx.HTTPError as err:
            raise ServiceValidationError(f"Network error fetching wishlist: {err}") from err

        products = await hass.async_add_executor_job(parse_wishlist_page, response.text)

        if not products:
            _LOGGER.warning(
                "No products found in wishlist %s — it may be empty or set to Private.",
                wishlist_url,
            )
            return

        _LOGGER.info(
            "Wishlist %s: found %d products, importing…", wishlist_id, len(products)
        )

        added = skipped = 0
        for product in products:
            result = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_IMPORT},
                data={
                    "asin": product["asin"],
                    "name": product["name"],
                    "marketplace": marketplace,
                    "alert_threshold": alert_threshold,
                },
            )
            if result.get("type") == "create_entry":
                added += 1
            else:
                skipped += 1

        _LOGGER.info(
            "Wishlist import complete: %d added, %d skipped (already configured)",
            added, skipped,
        )

    return _handle_import_wishlist


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the product's price history when the product itself is removed.

    Without this the window outlives every product ever tracked, and the user
    loses the one reset they have: remove and re-add.
    """
    history = hass.data.get(DOMAIN, {}).get(HISTORY)
    if history is None:
        # The entry may never have been set up — an ASIN added while Amazon was
        # walling, say — so there is nothing in memory to remove it from.
        history = PriceHistory(hass)
        await history.async_load()

    asin = entry.data["asin"]
    # An entry that never got as far as migrating still has its history under
    # the bare ASIN; one that did has it under the product key.
    if entry.minor_version < 3:
        history.async_remove(asin)
    else:
        history.async_remove(
            product_key(entry.data.get("marketplace", DEFAULT_MARKETPLACE), asin)
        )
    await history.async_flush()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        coordinators: dict[str, AmazonPriceCoordinator] = hass.data[DOMAIN][COORDINATORS]
        coordinator = coordinators.pop(entry.entry_id)
        await coordinator.async_shutdown()

        # Remove services and drop the shared sessions when the last entry goes.
        # The history stays: it holds no resources, and Home Assistant unloads an
        # entry *before* calling async_remove_entry — dropping it here would
        # leave the last product's history behind on the way out, which is the
        # one case where the user is explicitly asking for it to go.
        if not coordinators:
            await async_close_sessions(hass)
            hass.services.async_remove(DOMAIN, SERVICE_FORCE_REFRESH)
            hass.services.async_remove(DOMAIN, SERVICE_IMPORT_WISHLIST)

    return unload_ok
