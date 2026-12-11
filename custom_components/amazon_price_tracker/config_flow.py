from __future__ import annotations

import logging
import re
from typing import Any

import httpx
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult

from .const import (
    DEFAULT_MARKETPLACE,
    DOMAIN,
    DOMAIN_CONFIG,
    HISTORY,
    HISTORY_MIN_DAYS,
    WISHLIST_ID_RE,
    product_key,
)
from .exceptions import AmazonBlockedError
from .session import async_get_session

_LOGGER = logging.getLogger(__name__)

_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
_WISHLIST_RE = re.compile(WISHLIST_ID_RE, re.IGNORECASE)
_MARKETPLACES = sorted(DOMAIN_CONFIG.keys())

# A discount of 0% is not a threshold and 100% is not a price. The bounds exist
# to catch the user who reads the field as "alert me at 80% of the usual price"
# and types 80 meaning 20.
_DISCOUNT_PCT = vol.All(vol.Coerce(float), vol.Range(min=1, max=99))

_COUNTRY_TO_MARKETPLACE: dict[str, str] = {
    "IT": "amazon.it",
    "DE": "amazon.de",
    "FR": "amazon.fr",
    "ES": "amazon.es",
    "NL": "amazon.nl",
    "BE": "amazon.com.be",
    "PL": "amazon.pl",
    "SE": "amazon.se",
    "GB": "amazon.co.uk",
    "IE": "amazon.ie",
    "US": "amazon.com",
    "CA": "amazon.ca",
    "JP": "amazon.co.jp",
    "AU": "amazon.com.au",
    "BR": "amazon.com.br",
    "MX": "amazon.com.mx",
    "IN": "amazon.in",
    "TR": "amazon.com.tr",
    "AE": "amazon.ae",
    "SG": "amazon.sg",
}


def _default_marketplace(country: str | None) -> str:
    if country:
        return _COUNTRY_TO_MARKETPLACE.get(country.upper(), DEFAULT_MARKETPLACE)
    return DEFAULT_MARKETPLACE


def _build_add_product_schema(default_marketplace: str) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required("asin"): str,
            vol.Required("name"): str,
            vol.Required("marketplace", default=default_marketplace): vol.In(_MARKETPLACES),
            vol.Optional("alert_threshold"): vol.Coerce(float),
            vol.Optional("alert_discount_pct"): _DISCOUNT_PCT,
        }
    )

_STEP_WISHLIST_SCHEMA = vol.Schema(
    {
        vol.Required("url"): str,
        vol.Optional("alert_threshold"): vol.Coerce(float),
        vol.Optional("alert_discount_pct"): _DISCOUNT_PCT,
    }
)


def _validate_asin(raw: str) -> str:
    asin = raw.strip().upper()
    if not _ASIN_RE.match(asin):
        raise ValueError(f"Invalid ASIN: {raw!r}")
    return asin


class AmazonPriceTrackerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1
    MINOR_VERSION = 3

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> AmazonPriceTrackerOptionsFlow:
        return AmazonPriceTrackerOptionsFlow(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        return self.async_show_menu(
            step_id="user",
            menu_options=["add_product", "import_wishlist"],
        )

    async def async_step_add_product(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                asin = _validate_asin(user_input["asin"])
            except ValueError:
                errors["asin"] = "invalid_asin"
            else:
                marketplace = user_input.get("marketplace", DEFAULT_MARKETPLACE)
                # The same ASIN on another marketplace is another product
                # (issue #17): only the pair is refused twice.
                await self.async_set_unique_id(product_key(marketplace, asin))
                self._abort_if_unique_id_configured()

                if not await self._check_reachable(asin, marketplace):
                    errors["base"] = "cannot_connect"

            if not errors:
                name = user_input["name"].strip()
                return self.async_create_entry(
                    title=name,
                    data={
                        "asin": asin,
                        "name": name,
                        "marketplace": marketplace,
                        "alert_threshold": user_input.get("alert_threshold"),
                        "alert_discount_pct": user_input.get("alert_discount_pct"),
                    },
                )

        return self.async_show_form(
            step_id="add_product",
            data_schema=_build_add_product_schema(
                _default_marketplace(self.hass.config.country)
            ),
            errors=errors,
        )

    async def async_step_import_wishlist(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            url: str = user_input["url"].strip()
            alert_threshold: float | None = user_input.get("alert_threshold")
            alert_discount_pct: float | None = user_input.get("alert_discount_pct")

            if not (wishlist_match := _WISHLIST_RE.search(url)):
                errors["url"] = "invalid_wishlist_url"
            else:
                marketplace_suffix = wishlist_match.group(1).lower()
                wishlist_id = wishlist_match.group(2)
                marketplace = f"amazon.{marketplace_suffix}"
                if marketplace not in DOMAIN_CONFIG:
                    marketplace = DEFAULT_MARKETPLACE

                wishlist_url = f"https://www.{marketplace}/hz/wishlist/ls/{wishlist_id}"

                session = async_get_session(self.hass, marketplace)
                try:
                    response = await session.async_get(wishlist_url)
                    response.raise_for_status()
                except AmazonBlockedError:
                    errors["base"] = "amazon_blocked"
                except httpx.HTTPStatusError:
                    errors["base"] = "wishlist_not_found"
                except httpx.HTTPError:
                    errors["base"] = "cannot_connect"

                if not errors:
                    from .coordinator import parse_wishlist_page  # avoid circular import

                    products = await self.hass.async_add_executor_job(
                        parse_wishlist_page, response.text
                    )

                    if not products:
                        errors["base"] = "wishlist_empty"

                if not errors:
                    added = 0
                    for product in products:
                        result = await self.hass.config_entries.flow.async_init(
                            DOMAIN,
                            context={"source": config_entries.SOURCE_IMPORT},
                            data={
                                "asin": product["asin"],
                                "name": product["name"],
                                "marketplace": marketplace,
                                "alert_threshold": alert_threshold,
                                "alert_discount_pct": alert_discount_pct,
                            },
                        )
                        if result.get("type") == "create_entry":
                            added += 1

                    return self.async_abort(
                        reason="wishlist_imported",
                        description_placeholders={
                            "added": str(added),
                            "total": str(len(products)),
                        },
                    )

        return self.async_show_form(
            step_id="import_wishlist",
            data_schema=_STEP_WISHLIST_SCHEMA,
            errors=errors,
        )

    async def _check_reachable(self, asin: str, marketplace: str) -> bool:
        url = f"https://www.{marketplace}/dp/{asin}"
        try:
            response = await async_get_session(self.hass, marketplace).async_get(url)
            return response.status_code == 200
        except AmazonBlockedError as err:
            # Amazon is walling us, not evidence that the ASIN is wrong. Let the
            # entry be created; the coordinator will pick the price up later.
            _LOGGER.warning("Skipping reachability check for %s: %s", asin, err)
            return True
        except httpx.HTTPError as err:
            _LOGGER.warning("Connectivity check failed for %s on %s: %s", asin, marketplace, err)
            return False

    async def async_step_import(self, import_data: dict[str, Any]) -> FlowResult:
        """Create an entry from the import_wishlist service — no network check."""
        asin = import_data["asin"]
        marketplace = import_data.get("marketplace", DEFAULT_MARKETPLACE)
        await self.async_set_unique_id(product_key(marketplace, asin))
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=import_data.get("name", asin),
            data=import_data,
        )


class AmazonPriceTrackerOptionsFlow(config_entries.OptionsFlow):
    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._config_entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        current_name = self._config_entry.options.get(
            "name", self._config_entry.data["name"]
        )
        current_threshold = self._config_entry.options.get(
            "alert_threshold", self._config_entry.data.get("alert_threshold")
        )
        current_discount = self._config_entry.options.get(
            "alert_discount_pct", self._config_entry.data.get("alert_discount_pct")
        )

        if user_input is not None:
            name = user_input["name"].strip()
            # Both keys are always written, including as None: falling back to
            # entry.data on a missing key would resurrect the threshold the user
            # has just cleared.
            return self.async_create_entry(
                title=name,
                data={
                    "name": name,
                    "alert_threshold": user_input.get("alert_threshold"),
                    "alert_discount_pct": user_input.get("alert_discount_pct"),
                },
            )

        # The threshold is compared against the sensor's own value, which is in
        # the marketplace's currency — never converted. Issue #9: the label used
        # to say "in EUR" on every marketplace, so a .com user reasonably read a
        # correct USD comparison as a broken one.
        marketplace = self._config_entry.data.get("marketplace", DEFAULT_MARKETPLACE)
        currency = DOMAIN_CONFIG.get(marketplace, DOMAIN_CONFIG[DEFAULT_MARKETPLACE])[
            "currency"
        ]

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required("name", default=current_name): str,
                    vol.Optional(
                        "alert_threshold",
                        description={"suggested_value": current_threshold},
                    ): vol.Coerce(float),
                    vol.Optional(
                        "alert_discount_pct",
                        description={"suggested_value": current_discount},
                    ): _DISCOUNT_PCT,
                }
            ),
            description_placeholders={
                "marketplace": marketplace,
                "currency": currency,
                "reference": self._reference_state(currency),
            },
        )

    def _reference_state(self, currency: str) -> str:
        """What a percentage threshold would be measured against, right now.

        A percentage needs about a fortnight of history before it can mean
        anything, and this form is where the user decides to use one — so the
        wait belongs here, not in a silent sensor that simply never fires.
        """
        key = product_key(
            self._config_entry.data.get("marketplace", DEFAULT_MARKETPLACE),
            self._config_entry.data["asin"],
        )
        history = self.hass.data.get(DOMAIN, {}).get(HISTORY)

        if history is None:
            return "No price history has been collected yet."

        days = history.coverage_days(key)
        if (reference := history.reference_price(key)) is not None:
            return (
                f"Usual price so far: {reference} {currency}, "
                f"the median of {days} days."
            )

        return (
            f"Not enough history for a percentage threshold yet: {days} of "
            f"{HISTORY_MIN_DAYS} days collected. A percentage set now starts "
            "alerting once that is reached."
        )
