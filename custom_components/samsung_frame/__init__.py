"""Samsung Frame TV integration."""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import FrameTV, FrameTVError
from .const import CARD_URL, CARD_VERSION, CONF_TOKEN, DOMAIN, HOMEKIT_KEYS
from .coordinator import FrameCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BUTTON, Platform.MEDIA_PLAYER, Platform.REMOTE, Platform.SWITCH]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type FrameConfigEntry = ConfigEntry[FrameCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the bundled Lovelace card and load it on every dashboard."""
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                CARD_URL,
                str(Path(__file__).parent / "frontend" / "frame-tv-card.js"),
                cache_headers=False,
            )
        ]
    )
    frontend.add_extra_js_url(hass, f"{CARD_URL}?v={CARD_VERSION}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: FrameConfigEntry) -> bool:
    @callback
    def _save_token(token: str) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_TOKEN: token}
        )

    api = FrameTV(
        async_get_clientsession(hass, verify_ssl=False),
        entry.data[CONF_HOST],
        token=entry.data.get(CONF_TOKEN),
        on_new_token=_save_token,
    )
    coordinator = FrameCoordinator(hass, entry, api)
    # The TV may simply be off, so don't fail setup if the first poll misses it.
    await coordinator.async_refresh()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Buttons and the SmartThings link are set up once, so reload when the
    # options change (but not when only a new token is saved).
    options = dict(entry.options)

    async def _options_updated(hass: HomeAssistant, entry: FrameConfigEntry) -> None:
        if dict(entry.options) != options:
            await hass.config_entries.async_reload(entry.entry_id)

    async def _homekit_key(event: Event) -> None:
        """Forward the iPhone's Apple TV remote (via HomeKit) to the TV."""
        player = er.async_get(hass).async_get_entity_id(
            Platform.MEDIA_PLAYER, DOMAIN, f"{entry.unique_id or entry.entry_id}_media_player"
        )
        if event.data.get("entity_id") != player:
            return
        if key := HOMEKIT_KEYS.get(event.data.get("key_name")):
            try:
                await api.send_key(key)
            except FrameTVError as err:
                _LOGGER.warning("Could not send %s from Apple Home: %s", key, err)

    entry.async_on_unload(
        hass.bus.async_listen("homekit_tv_remote_key_pressed", _homekit_key)
    )

    entry.async_on_unload(entry.add_update_listener(_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: FrameConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.api.close()
    return unloaded
