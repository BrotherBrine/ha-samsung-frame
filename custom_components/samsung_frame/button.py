"""One-press buttons: apps, inputs, and the power key (tap / hold)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from homeassistant.components.button import ButtonEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import slugify

from . import FrameConfigEntry
from .api import FrameTVError
from .coordinator import FrameCoordinator
from .entity import FrameEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FrameConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    buttons = [
        FrameButton(
            coordinator, "power_tap", "Power tap", "mdi:power", coordinator.power_tap
        ),
        FrameButton(
            coordinator, "power_hold", "Power hold", "mdi:power-off", coordinator.turn_off
        ),
    ]
    for kind, icon, names in (
        ("app", "mdi:television-play", coordinator.apps),
        ("input", "mdi:video-input-hdmi", coordinator.inputs),
    ):
        buttons.extend(
            FrameButton(
                coordinator,
                f"{kind}_{slugify(name)}",
                name,
                icon,
                lambda name=name: coordinator.select_source(name),
            )
            for name in names
        )

    # Drop buttons for apps and inputs that were removed from the options.
    registry = er.async_get(hass)
    current = {button.unique_id for button in buttons}
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.domain == Platform.BUTTON and entity.unique_id not in current:
            registry.async_remove(entity.entity_id)

    async_add_entities(buttons)


class FrameButton(FrameEntity, ButtonEntity):
    """A button that runs one command."""

    def __init__(
        self,
        coordinator: FrameCoordinator,
        key: str,
        name: str,
        icon: str,
        action: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(coordinator, f"button_{key}")
        self._attr_name = name
        self._attr_icon = icon
        self._action = action

    async def async_press(self) -> None:
        try:
            await self._action()
        except FrameTVError as err:
            raise HomeAssistantError(f"Frame TV command failed: {err}") from err
