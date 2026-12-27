"""Remote entity: send any KEY_* to the Frame TV."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

import voluptuous as vol

from homeassistant.components.remote import (
    ATTR_DELAY_SECS,
    ATTR_HOLD_SECS,
    ATTR_NUM_REPEATS,
    DEFAULT_DELAY_SECS,
    RemoteEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    async_get_current_platform,
)

from . import FrameConfigEntry
from .api import MAX_HOLD_SECONDS, FrameTVError
from .entity import FrameEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FrameConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([FrameRemote(entry.runtime_data)])
    async_get_current_platform().async_register_entity_service(
        "send_key",
        {
            vol.Required("key"): cv.string,
            vol.Optional("action", default="click"): vol.In(["click", "press", "release"]),
            vol.Optional("hold_secs"): vol.All(
                vol.Coerce(float), vol.Range(min=0, max=MAX_HOLD_SECONDS)
            ),
        },
        "async_send_key",
    )
    async_get_current_platform().async_register_entity_service(
        "send_text",
        {
            vol.Required("text"): cv.string,
            vol.Optional("submit", default=False): cv.boolean,
        },
        "async_send_text",
    )


class FrameRemote(FrameEntity, RemoteEntity):
    """Navigation / key remote."""

    _attr_translation_key = "remote"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "remote")

    @property
    def is_on(self) -> bool:
        data = self.coordinator.data
        return bool(data and data.power_on)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.turn_on()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.rest()

    async def async_send_key(
        self, key: str, action: str = "click", hold_secs: float | None = None
    ) -> None:
        """Send one raw key: a click, a timed hold, or press / release by hand."""
        api = self.coordinator.api
        try:
            if action == "press":
                await api.key_down(key)
            elif action == "release":
                await api.key_up(key)
            else:
                await api.send_key(key, hold=hold_secs)
        except FrameTVError as err:
            raise HomeAssistantError(f"Frame TV command failed: {err}") from err

    async def async_send_text(self, text: str, submit: bool = False) -> None:
        """Type into the text box that is focused on the TV."""
        try:
            await self.coordinator.api.send_text(text, submit)
        except FrameTVError as err:
            raise HomeAssistantError(f"Frame TV command failed: {err}") from err

    async def async_send_command(self, command: Iterable[str], **kwargs: Any) -> None:
        repeats = kwargs.get(ATTR_NUM_REPEATS, 1)
        delay = kwargs.get(ATTR_DELAY_SECS, DEFAULT_DELAY_SECS)
        hold = kwargs.get(ATTR_HOLD_SECS) or None
        try:
            keys = list(command) * repeats
            for index, key in enumerate(keys):
                if index:
                    await asyncio.sleep(delay)
                await self.coordinator.api.send_key(key, hold=hold)
        except FrameTVError as err:
            raise HomeAssistantError(f"Frame TV command failed: {err}") from err
