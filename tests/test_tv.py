import asyncio, time
from unittest.mock import MagicMock, patch
import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

R = "remote.frame_tv_remote"; M = "media_player.frame_tv"


@pytest.fixture
async def entry(hass, tv):
    hass.config.components.add("frontend"); hass.config.components.add("http"); hass.http = MagicMock()
    e = MockConfigEntry(domain="samsung_frame", title="Frame TV", unique_id="uuid:tv",
        data={"host": "127.0.0.1", "token": "tok", "mac": "02:00:00:00:00:01", "model": "QN43"},
        options={"apps": "YouTube: 111\nDisney+: 222", "inputs": "HDMI 1: KEY_HDMI1", "wake_macs": "02:00:00:00:00:02"})
    e.add_to_hass(hass)
    with patch("custom_components.samsung_frame.async_setup", return_value=True):
        assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    yield e
    await hass.config_entries.async_unload(e.entry_id)


async def call(hass, d, s, **data): await hass.services.async_call(d, s, data, blocking=True)


async def test_entities(hass, entry):
    ids = {e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert {M, R, "switch.frame_tv_art_mode", "button.frame_tv_power_tap", "button.frame_tv_power_hold",
            "button.frame_tv_youtube", "button.frame_tv_disney", "button.frame_tv_hdmi_1"} <= ids
    assert hass.states.get(M).state == "on"


async def test_click_hold_press_release(hass, tv, entry):
    await call(hass, "remote", "send_command", entity_id=R, command=["up", "KEY_ENTER"], delay_secs=0)
    await asyncio.sleep(.1); assert tv.sent == [("Click", "KEY_UP"), ("Click", "KEY_ENTER")]
    tv.sent.clear(); t = time.monotonic()
    await call(hass, "samsung_frame", "send_key", entity_id=R, key="power", hold_secs=0.7)
    assert .7 <= time.monotonic() - t < 1.2
    await asyncio.sleep(.1); assert tv.sent == [("Press", "KEY_POWER"), ("Release", "KEY_POWER")]
    tv.sent.clear()
    await call(hass, "samsung_frame", "send_key", entity_id=R, key="KEY_DOWN", action="press")
    await call(hass, "samsung_frame", "send_key", entity_id=R, key="KEY_DOWN", action="release")
    await asyncio.sleep(.1); assert tv.sent == [("Press", "KEY_DOWN"), ("Release", "KEY_DOWN")]


async def test_cancelled_hold_releases(hass, tv, entry):
    task = asyncio.create_task(entry.runtime_data.api.send_key("KEY_POWER", hold=5))
    await asyncio.sleep(.3); task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    await asyncio.sleep(.2); assert tv.sent[-1] == ("Release", "KEY_POWER")


async def test_forgotten_press_is_released(hass, tv, entry, monkeypatch):
    import custom_components.samsung_frame.api as api
    monkeypatch.setattr(api, "MAX_HOLD_SECONDS", -0.8)
    await entry.runtime_data.api.key_down("KEY_UP"); await asyncio.sleep(.5)
    assert tv.sent == [("Press", "KEY_UP"), ("Release", "KEY_UP")]


async def test_power_hold_is_three_seconds(hass, tv, entry):
    t = time.monotonic(); await call(hass, "button", "press", entity_id="button.frame_tv_power_hold")
    assert time.monotonic() - t >= 3
    await asyncio.sleep(.1); assert tv.sent == [("Press", "KEY_POWER"), ("Release", "KEY_POWER")]


async def test_app_opens_over_rest_then_websocket(hass, tv, entry):
    await call(hass, "button", "press", entity_id="button.frame_tv_youtube")
    assert tv.rest_launched == ["111"] and tv.sent == []
    tv.rest_ok = False
    await call(hass, "button", "press", entity_id="button.frame_tv_disney")
    await asyncio.sleep(.1); assert tv.sent == [("launch", "222")]


@pytest.mark.parametrize("off", ["standby", "gone"])
async def test_app_wakes_tv(hass, tv, entry, off):
    tv.power = off; await entry.runtime_data.async_refresh(); assert hass.states.get(M).state == "off"
    macs = []
    def wol(mac, *a): macs.append(mac); tv.power = "on"
    with patch("custom_components.samsung_frame.coordinator.FrameTV.wake_on_lan", side_effect=wol):
        await call(hass, "button", "press", entity_id="button.frame_tv_youtube")
    if off == "standby": assert tv.sent == [("Click", "KEY_POWER")] and not macs
    else: assert tv.sent == [] and set(macs) == {"02:00:00:00:00:01", "02:00:00:00:00:02"}
    assert tv.rest_launched == ["111"]


async def test_input_leaves_art_mode(hass, tv, entry):
    tv.art = "on"; await entry.runtime_data.async_refresh(); assert hass.states.get(M).state == "off"
    await call(hass, "media_player", "select_source", entity_id=M, source="HDMI 1")
    await asyncio.sleep(.1)
    assert tv.art == "off" and tv.sent == [("Click", "KEY_HDMI1")]


async def test_turn_on_never_toggles_a_tv_that_is_on(hass, tv, entry):
    tv.power = "standby"; await entry.runtime_data.async_refresh(); tv.power = "on"
    await call(hass, "media_player", "turn_on", entity_id=M)
    await asyncio.sleep(.1); assert tv.sent == []


async def test_iphone_remote(hass, tv, entry):
    for k, e in (("arrow_up", M), ("select", M), ("back", M), ("arrow_up", "media_player.other")):
        hass.bus.async_fire("homekit_tv_remote_key_pressed", {"key_name": k, "entity_id": e})
        await hass.async_block_till_done()
    await asyncio.sleep(.1); assert tv.sent == [("Click", "KEY_UP"), ("Click", "KEY_ENTER"), ("Click", "KEY_RETURN")]


async def test_reconnects(hass, tv, entry, monkeypatch):
    import custom_components.samsung_frame.api as api
    a = entry.runtime_data.api; await a.send_key("UP"); await asyncio.sleep(.1); n = tv.conns
    for w in list(tv.ws): await w.close()
    await asyncio.sleep(.1)
    await a.send_key("DOWN"); assert tv.conns == n + 1
    monkeypatch.setattr(api, "REMOTE_IDLE_SECONDS", 0); await a.send_key("LEFT"); assert tv.conns == n + 2
    await asyncio.sleep(.1); assert [k for _, k in tv.sent] == ["KEY_UP", "KEY_DOWN", "KEY_LEFT"]


async def test_removed_app_button_goes_away(hass, tv, entry):
    hass.config_entries.async_update_entry(entry, options={**entry.options, "apps": "YouTube: 111"})
    await asyncio.sleep(1); await hass.async_block_till_done()
    assert hass.states.get("button.frame_tv_disney") is None and hass.states.get("button.frame_tv_youtube")


async def test_off_means_art_and_never_toggles_back(hass, tv, entry):
    await call(hass, "media_player", "turn_off", entity_id=M)
    assert tv.art == "on" and tv.power == "on" and tv.sent == []
    st = hass.states.get(M); assert st.state == "off" and st.attributes["art_mode"] is True
    await call(hass, "media_player", "turn_off", entity_id=M)
    assert tv.art == "on" and tv.sent == []
    await call(hass, "media_player", "turn_on", entity_id=M)
    assert tv.art == "off" and hass.states.get(M).state == "on"


async def test_off_checks_the_tv_when_art_was_started_with_the_real_remote(hass, tv, entry):
    tv.art = "on"  # not polled yet
    await call(hass, "media_player", "turn_off", entity_id=M)
    assert tv.art == "on" and tv.sent == []


async def test_typing(hass, tv, entry):
    await call(hass, "samsung_frame", "send_text", entity_id=R, text="café Paris ❄", submit=True)
    await asyncio.sleep(.1); assert tv.typed == ["café Paris ❄", "<end>"]
    await call(hass, "samsung_frame", "send_text", entity_id=R, text="x")
    await asyncio.sleep(.1); assert tv.typed[2:] == ["x"] and tv.sent == []


async def test_unanswered_prompt_stops_after_two_tries(hass, tv, entry):
    tv.forgot = tv.prompt_quietly = True; c = entry.runtime_data
    real = c.api._art_request; c.api._art_request = lambda r: real(r, timeout=.3)
    for _ in range(4): await c.async_refresh(); assert c.last_update_success
    await hass.async_block_till_done()
    assert tv.prompts == 2 and len(hass.config_entries.flow.async_progress_by_handler("samsung_frame")) == 1
    await asyncio.sleep(1)


async def test_forgotten_pairing_asks_once_then_pairs(hass, tv, entry):
    tv.forgot = True; c = entry.runtime_data
    for _ in range(3): await c.async_refresh()
    await hass.async_block_till_done()
    assert tv.prompts == 1
    [flow] = hass.config_entries.flow.async_progress_by_handler("samsung_frame")
    assert flow["step_id"] == "reauth_confirm"
    tv.allow = True
    with patch("custom_components.samsung_frame.async_setup", return_value=True):
        r = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
        await hass.async_block_till_done(); await asyncio.sleep(1); await hass.async_block_till_done()
    assert r["reason"] == "reauth_successful" and entry.data["token"] == "new"
    assert hass.states.get(M).state == "on"


async def test_art_mode_without_a_ready_message(hass, tv, entry):
    tv.says_ready = False; tv.art = "on"; await entry.runtime_data.async_refresh()
    st = hass.states.get(M); assert st.state == "off" and st.attributes["art_mode"] is True
    await call(hass, "media_player", "turn_on", entity_id=M); assert tv.art == "off"
    await call(hass, "media_player", "turn_off", entity_id=M); assert tv.art == "on" and tv.sent == []
    await asyncio.sleep(5)  # let the follow-up poll finish before the fake TV goes away
    assert hass.states.get(M).attributes["art_mode"] is True
