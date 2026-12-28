"""Polling coordinator and command helpers for a Samsung Frame TV."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .api import FrameTV, FrameTVError, FrameTVNoWelcome, FrameTVUnauthorized
from .const import (
    CONF_APPS,
    CONF_INPUTS,
    CONF_MAC,
    CONF_SMARTTHINGS_ENTITY,
    CONF_WAKE_MACS,
    DEFAULT_APPS,
    DEFAULT_INPUTS,
    DOMAIN,
    INPUT_COMMAND_GRACE_SECONDS,
    POWER_HOLD_SECONDS,
    SCAN_INTERVAL_SECONDS,
    TUNER_SOURCE_ALIASES,
    WAKE_TIMEOUT_SECONDS,
    parse_mapping,
)

_LOGGER = logging.getLogger(__name__)


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


@dataclass
class FrameState:
    """Snapshot of the TV."""

    reachable: bool = False
    power_on: bool = False
    art_mode: bool | None = None
    art_supported: bool = False
    volume: int | None = None
    muted: bool | None = None
    app: str | None = None
    info: dict = field(default_factory=dict)


class FrameCoordinator(DataUpdateCoordinator[FrameState]):
    """Polls the TV and exposes high level commands to entities."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, api: FrameTV) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=SCAN_INTERVAL_SECONDS),
        )
        self.api = api
        self.current_input: str | None = None
        self._input_commanded_at = 0.0
        self._art_failures = 0
        self._needs_pairing = False
        self._no_welcome = 0

    # ------------------------------------------------------------- settings

    @property
    def apps(self) -> dict[str, tuple[str, bool]]:
        return parse_mapping(self.config_entry.options.get(CONF_APPS, DEFAULT_APPS))

    @property
    def inputs(self) -> dict[str, tuple[str, bool]]:
        return parse_mapping(self.config_entry.options.get(CONF_INPUTS, DEFAULT_INPUTS))

    @property
    def smartthings_entity(self) -> str | None:
        return self.config_entry.options.get(CONF_SMARTTHINGS_ENTITY) or None

    @property
    def wake_macs(self) -> list[str]:
        """The TV's own MAC plus any extra ones (e.g. its wired adapter)."""
        extra = self.config_entry.options.get(CONF_WAKE_MACS, "")
        macs = [self.config_entry.data.get(CONF_MAC), *re.split(r"[\s,]+", extra)]
        return list(dict.fromkeys(mac.lower() for mac in macs if mac))

    # ---------------------------------------------------------- active input

    def _smartthings_input(self) -> str | None:
        """Map the linked SmartThings entity's source onto one of our input names."""
        if not self.smartthings_entity:
            return None
        st = self.hass.states.get(self.smartthings_entity)
        raw = st and st.attributes.get("source")
        if not raw:
            return None
        norm = _norm(raw)
        for name, (key, _) in self.inputs.items():
            # "HDMI 1" / "KEY_HDMI1" both match SmartThings "HDMI1"
            if norm in (_norm(name), _norm(key.removeprefix("KEY_"))):
                return name
            if norm in TUNER_SOURCE_ALIASES and key.upper() == "KEY_TV":
                return name
        return str(raw)

    def active_input(self) -> str | None:
        """Best guess at the current input: a fresh command wins, then SmartThings."""
        recent = (
            self.current_input is not None
            and time.monotonic() - self._input_commanded_at < INPUT_COMMAND_GRACE_SECONDS
        )
        if recent:
            return self.current_input
        return self._smartthings_input() or self.current_input

    # --------------------------------------------------------------- polling

    async def _async_update_data(self) -> FrameState:
        info = await self.api.device_info()
        if not info:
            await self.api.close()
            return FrameState()

        device = info.get("device", {})
        state = FrameState(
            reachable=True,
            power_on=device.get("PowerState", "on").lower() == "on",
            art_supported=str(device.get("FrameTVSupport", "")).lower() == "true",
            info=device,
        )
        if not state.power_on:
            # The TV drops its sockets in standby; start fresh when it wakes.
            await self.api.close()
            return state

        # Every try without a valid pairing pops up a prompt on the TV, so stop
        # asking until the user has paired again.
        if state.art_supported and not self._needs_pairing:
            try:
                state.art_mode = await self.api.get_art_mode()
                self._art_failures = self._no_welcome = 0
            except FrameTVUnauthorized:
                self._ask_to_pair()
            except FrameTVError as err:
                self._no_welcome = (
                    self._no_welcome + 1 if isinstance(err, FrameTVNoWelcome) else 0
                )
                if self._no_welcome >= 2:
                    self._ask_to_pair()
                self._art_failures += 1
                # keep the last known value through brief hiccups
                if self.data and self._art_failures < 3:
                    state.art_mode = self.data.art_mode
                _LOGGER.debug("Art mode query failed: %s", err)

        state.volume, state.muted = await asyncio.gather(
            self.api.get_volume(), self.api.get_mute()
        )

        if not state.art_mode:
            apps = self.apps
            visible = await asyncio.gather(
                *(self.api.app_visible(app_id) for app_id, _ in apps.values())
            )
            state.app = next(
                (name for name, vis in zip(apps, visible, strict=True) if vis), None
            )
        return state

    def _ask_to_pair(self) -> None:
        _LOGGER.warning("The TV no longer accepts this pairing")
        self._needs_pairing = True
        self.config_entry.async_start_reauth(self.hass)

    # -------------------------------------------------------------- commands

    async def _refresh_soon(self, delay: float = 1.5) -> None:
        """Re-poll a little later without blocking the service call."""

        async def _later() -> None:
            await asyncio.sleep(delay)
            await self.async_request_refresh()

        self.config_entry.async_create_background_task(
            self.hass, _later(), f"{DOMAIN}_refresh"
        )

    async def turn_on(self) -> None:
        state = self.data
        if state and state.power_on:
            if state.art_mode:
                await self.set_art_mode(False)
            return
        # Ask the TV itself: the last poll can be 10 seconds old, and a power key
        # sent to a TV that is already on would switch it to Art Mode instead.
        info = await self.api.device_info()
        power = str((info or {}).get("device", {}).get("PowerState", "")).lower()
        if info and power != "on":
            try:
                await self.api.send_key("KEY_POWER")
            except FrameTVError as err:
                _LOGGER.debug("Standby power key failed (%s), using Wake-on-LAN", err)
                await self._send_wake()
        elif not info:
            await self._send_wake()
        await self._refresh_soon(4)

    async def _send_wake(self) -> None:
        for _ in range(3):
            for mac in self.wake_macs:
                await self.hass.async_add_executor_job(FrameTV.wake_on_lan, mac)
            await asyncio.sleep(0.3)

    async def _wake(self) -> None:
        """Make sure the TV is on before opening something."""
        if not (self.data and self.data.power_on):
            await self.turn_on()
            try:
                async with asyncio.timeout(WAKE_TIMEOUT_SECONDS):
                    while True:
                        info = await self.api.device_info()
                        device = (info or {}).get("device", {})
                        if info and device.get("PowerState", "on").lower() == "on":
                            break
                        await asyncio.sleep(1)
            except TimeoutError as err:
                raise FrameTVError("The TV did not wake up") from err
            await asyncio.sleep(3)
            await self.async_refresh()

    async def _leave_art(self) -> None:
        if self.data and self.data.art_mode:
            await self.set_art_mode(False)
            await asyncio.sleep(1.5)

    async def power_tap(self) -> None:
        """Short press: switches between TV and Art Mode, or wakes the TV."""
        if self.data and self.data.power_on:
            await self.api.send_key("KEY_POWER")
            await self._refresh_soon(3)
        else:
            await self.turn_on()

    async def rest(self) -> None:
        """What "off" means day to day: a Frame shows art, other TVs power off.

        A Frame that is fully off leaves the network and may not wake again.
        """
        state = self.data
        if not state or not state.power_on:
            return
        if not state.art_supported:
            await self.turn_off()
            return
        try:
            # The last poll can be 10 seconds old, and the fallback is a toggle.
            showing_art = await self.api.get_art_mode()
        except FrameTVError as err:
            if state.art_mode is None:
                raise FrameTVError("Can't tell whether the TV is showing art") from err
            showing_art = state.art_mode
        state.art_mode = showing_art
        if showing_art:
            self.async_set_updated_data(state)
        else:
            await self.set_art_mode(True)

    async def turn_off(self) -> None:
        # A long press fully powers off a Frame; a short press only enters Art Mode.
        await self.api.send_key("KEY_POWER", hold=POWER_HOLD_SECONDS)
        await self._refresh_soon(2)

    async def set_art_mode(self, on: bool) -> None:
        state = self.data
        if state and not state.power_on and on:
            # From standby the TV wakes straight into Art Mode with a short press.
            await self.turn_on()
            return
        try:
            await self.api.set_art_mode(on)
        except FrameTVError as err:
            _LOGGER.debug("Art API failed (%s), falling back to KEY_POWER", err)
            if state is None or state.art_mode != on:
                await self.api.send_key("KEY_POWER")
        if state:
            state.art_mode = on
            self.async_set_updated_data(state)
        await self._refresh_soon(3)

    async def select_source(self, source: str) -> None:
        if source not in self.inputs and source not in self.apps:
            raise ValueError(f"Unknown source {source}")
        if source in self.inputs:
            await self._wake()
            await self._leave_art()
            key, _ = self.inputs[source]
            await self.api.send_key(key)
            self.current_input = source
            self._input_commanded_at = time.monotonic()
        else:
            await self.open_app(*self.apps[source])
            return
        await self._refresh_soon(3)

    async def open_app(self, app_id: str, native: bool = False) -> None:
        """Open an app. This also leaves Art Mode, so there is no need to first."""
        await self._wake()
        if native or not await self.api.rest_launch(app_id):
            await self.api.launch_app(app_id, native)
        self.current_input = None
        await self._refresh_soon(3)

    async def set_volume(self, level: int) -> None:
        if not await self.api.set_volume(level):
            raise FrameTVError("Volume could not be set over UPnP")
        if self.data:
            self.data.volume = level
            self.async_set_updated_data(self.data)

    async def set_mute(self, mute: bool) -> None:
        if not await self.api.set_mute(mute):
            await self.api.send_key("KEY_MUTE")
        if self.data:
            self.data.muted = mute
            self.async_set_updated_data(self.data)
