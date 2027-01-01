"""The base station's settings, against the simulated base in test_device."""

from __future__ import annotations

import asyncio
import json

import pytest

from conftest import FIXTURES
from test_cook import _base, _fails, short_timeouts  # noqa: F401
from test_device import FakeBase, _connected, _run, device_module

REPORT = json.loads((FIXTURES / "wt03_cook.json").read_text())["start_smart"]["before"]
ALL = {
    "volume": "high",
    "screenBrightness": "high",
    "screenSleepTime": 300,
    "readyNotification": 3,
}
SHOWN = {
    "volume": "high",
    "screen_brightness": "high",
    "screen_sleep": "5_minutes",
    "ready_alarm": "three_times",
}


def _reporting(**settings) -> FakeBase:
    """A base with these settings in its status reports."""
    fake = _base("standby")
    fake.report["cmdData"].update(settings)
    return fake


def _changes(fake: FakeBase) -> list[dict]:
    return [m for m in fake.received if m["cmdType"].endswith(":setting:modify")]


@pytest.mark.parametrize(
    "key, option, field, value",
    [
        ("volume", "low", "volume", "low"),
        ("volume", "mute", "volume", "mute"),
        ("volume", "high", "volume", "high"),
        ("screen_brightness", "low", "screenBrightness", "low"),
        ("screen_brightness", "medium", "screenBrightness", "medium"),
        ("screen_brightness", "high", "screenBrightness", "high"),
        ("screen_sleep", "5_minutes", "screenSleepTime", 300),
        ("screen_sleep", "10_minutes", "screenSleepTime", 600),
        ("screen_sleep", "30_minutes", "screenSleepTime", 1800),
        ("ready_alarm", "three_times", "readyNotification", 3),
        ("ready_alarm", "1_minute", "readyNotification", 46),
        ("ready_alarm", "5_minutes", "readyNotification", 231),
        ("ready_alarm", "continuous", "readyNotification", 0),
    ],
)
def test_change(key, option, field, value):
    async def scenario():
        fake = _reporting(**ALL)
        base = await _connected(fake)
        assert base.settings == SHOWN
        assert await base.change_setting(key, option) is True
        (command,) = _changes(fake)
        assert command["cmdType"] == "WT04:setting:modify"
        assert command["cmdData"] == {field: value}
        assert base.settings == {**SHOWN, key: option}

    _run(scenario())


def test_settings_a_wt03_leaves_out_of_its_reports():
    """It names them only when it accepts a session, so its reply has to do."""

    async def scenario():
        fake = FakeBase.wt03(REPORT)
        base = await _connected(fake)
        assert base.settings == SHOWN
        shown = []
        base.add_listener(lambda: shown.append(base.settings["screen_brightness"]))
        assert await base.change_setting("screen_brightness", "low") is False
        assert shown[-1] == "low"
        assert await base.change_setting("volume", "mute") is True
        now = {**SHOWN, "screen_brightness": "low", "volume": "mute"}
        assert base.settings == now

        # The next session shows what the base really has.
        fake.settings["screenSleepTime"] = 1800
        await base.disconnect()
        await base.connect()
        assert base.settings == {**now, "screen_sleep": "30_minutes"}

    _run(scenario())


def test_reply_that_shows_another_value():
    async def scenario():
        fake = FakeBase.wt03(REPORT)
        fake.receipt_fields["screenBrightness"] = "high"
        base = await _connected(fake)
        await _fails(base.change_setting("screen_brightness", "low"), device_module.NoEffect)
        assert base.settings["screen_brightness"] == "high"
        assert await base.change_setting("screen_brightness", "high") is True

    _run(scenario())


def test_only_reported_settings():
    async def scenario():
        fake = _reporting(volume="low", screenBrightness=None)
        base = await _connected(fake)
        assert base.settings == {"volume": "low"}
        await _fails(
            base.change_setting("screen_brightness", "low"), device_module.SettingNotReported
        )
        assert _changes(fake) == []

    _run(scenario())


def test_values_without_an_option():
    async def scenario():
        fake = _reporting(
            volume="medium", screenBrightness="auto", screenSleepTime=17, readyNotification=[1]
        )
        base = await _connected(fake)
        assert base.settings == {
            "volume": "high",  # as the app shows it
            "screen_brightness": None,
            "screen_sleep": None,
            "ready_alarm": None,
        }
        assert await base.change_setting("screen_sleep", "10_minutes") is True

    _run(scenario())


@pytest.mark.parametrize("code", [2, 8, 99])
@pytest.mark.parametrize("key", ["volume", "screen_brightness"])
def test_refused(code, key):
    """The codes that mean something about a cook don't here."""

    async def scenario():
        fake = FakeBase.wt03(REPORT)
        base = await _connected(fake)
        fake.refuse = code
        err = await _fails(base.change_setting(key, "low"), device_module.CommandRefused)
        assert err.error_code == code
        assert base.settings == SHOWN
        assert len(_changes(fake)) == 1

    _run(scenario())


def test_no_effect():
    async def scenario():
        fake = _reporting(**ALL)
        base = await _connected(fake)
        fake.ignore = True
        await _fails(base.change_setting("volume", "low"), device_module.NoEffect)
        assert base.settings == SHOWN
        assert len(_changes(fake)) == 1

    _run(scenario())


@pytest.mark.parametrize("key", ["volume", "screen_brightness"])
def test_no_answer(key):
    async def scenario():
        fake = FakeBase.wt03(REPORT)
        base = await _connected(fake)
        fake.ignore, fake.answer_commands = True, False
        await _fails(base.change_setting(key, "low"), device_module.NoAnswer)
        assert base.settings == SHOWN
        assert len(_changes(fake)) == 1

    _run(scenario())


def test_connection_lost():
    async def scenario():
        fake = _reporting(**ALL)
        base = await _connected(fake)
        fake.drop_on_command = True
        await _fails(base.change_setting("volume", "low"), device_module.ConnectionLost)
        await _fails(base.change_setting("volume", "low"), device_module.ConnectionLost)
        assert len(_changes(fake)) == 1

    _run(scenario())


def test_one_command_at_a_time():
    async def scenario():
        fake = _reporting(**ALL)
        base = await _connected(fake)
        await asyncio.gather(
            base.change_setting("volume", "low"),
            base.start_cook(1, "smart", 140),
            base.change_setting("volume", "mute"),
        )
        assert base.settings["volume"] == "mute"
        assert base.status.probes[1].cooking_state == "cooking"

    _run(scenario())


def test_a_failed_cook_command_is_still_in_the_diagnostics_afterwards():
    async def scenario():
        fake = _reporting(**ALL)
        base = await _connected(fake)
        fake.refuse = 2
        await _fails(base.start_cook(1, "smart", 140), device_module.TargetNotAccepted)
        fake.refuse = None
        await base.change_setting("volume", "low")
        assert base.last_commands[":cooking:action"].receipt.error_code == 2
        assert base.last_commands[":setting:modify"].receipt.success

    _run(scenario())
