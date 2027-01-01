"""The target and mode chosen for the next cook, and what is shown during one."""

from __future__ import annotations

import asyncio

import pytest

from test_cook import _base, _commands, _fails, short_timeouts  # noqa: F401
from test_device import _connected, _run, device_module


def test_choose_then_start():
    async def scenario():
        fake = _base("standby", "standby")
        base = await _connected(fake)
        assert (base.shown_target(1), base.shown_mode(1)) == (None, "smart")
        await base.set_target(1, 132.8)
        base.set_mode(2, "manual")
        assert (base.shown_target(1), base.shown_mode(1)) == (132.8, "smart")
        assert (base.shown_target(2), base.shown_mode(2)) == (None, "manual")
        assert _commands(fake) == []
        await base.start_next_cook(1)
        (command,) = _commands(fake)
        assert command["cmdData"]["cookingMode"] == "smart"
        assert command["cmdData"]["setParams"] == [{"setTemperature": 1330}]

    _run(scenario())


def test_start_without_a_target():
    async def scenario():
        fake = _base("standby", "standby")
        base = await _connected(fake)
        await _fails(base.start_next_cook(1), device_module.NoTargetChosen)
        # With a cook, choosing a target would change that cook instead.
        await base.start_cook(1, "smart", 140)
        await _fails(base.start_next_cook(1), device_module.CookAlreadyActive)
        assert len(_commands(fake)) == 1

    _run(scenario())


@pytest.mark.parametrize("target", [31, 213, float("nan")])
def test_target_out_of_range_is_not_kept(target):
    async def scenario():
        base = await _connected(_base("standby"))
        await base.set_target(1, 140)
        await _fails(base.set_target(1, target), device_module.TargetNotAccepted)
        assert base.shown_target(1) == 140

    _run(scenario())


def test_target_stays_as_entered_during_the_cook():
    """The base keeps whole degrees F, so it reports 133 for 132.8 (56 C)."""

    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        shown = []
        base.add_listener(lambda: shown.append(base.shown_target(1)))
        await base.set_target(1, 132.8)
        await base.start_next_cook(1)
        assert base.status.probes[1].target_temperature == 133
        await base.set_target(1, 136.4)
        assert base.status.probes[1].target_temperature == 136
        # The same whole degree, so there is nothing to send.
        await base.set_target(1, 136.22)
        assert len(_commands(fake)) == 2
        assert list(dict.fromkeys(shown)) == [132.8, 136.4, 136.22]
        # The next cook still gets the target chosen for it.
        await base.stop_cook(1)
        assert base.shown_target(1) == 132.8

    _run(scenario())


def test_failed_change_shows_the_running_target():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        await base.start_cook(1, "smart", 132.8)
        fake.refuse = 2
        await _fails(base.set_target(1, 150), device_module.TargetNotAccepted)
        assert base.shown_target(1) == 132.8

    _run(scenario())


def test_changes_made_elsewhere_are_shown():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        await base.set_target(1, 132.8)
        fake.probes[0].update(
            cookingState="cooking",
            cookingMode="manual",
            cookUuid="ab" * 16,
            startClient="device",
            setParams=[{"setTemperature": 1500}],
        )
        fake.send_status()
        await asyncio.sleep(0.05)
        assert (base.shown_target(1), base.shown_mode(1)) == (150, "manual")
        fake.move("probe1", "standby")
        await asyncio.sleep(0.05)
        assert (base.shown_target(1), base.shown_mode(1)) == (132.8, "smart")

    _run(scenario())


def test_mode_of_a_running_cook_is_fixed():
    async def scenario():
        base = await _connected(_base("standby"))
        await base.start_cook(1, "manual", 140)
        with pytest.raises(device_module.ModeFixed):
            base.set_mode(1, "smart")
        base.set_mode(1, "manual")  # what it already is
        assert base.next_cook(1).mode == "smart"

    _run(scenario())


def test_choices_survive_a_reconnection():
    async def scenario():
        base = await _connected(_base("standby"))
        await base.set_target(1, 140)
        base.set_mode(1, "manual")
        await base.disconnect()
        await base.connect()
        assert (base.shown_target(1), base.shown_mode(1)) == (140, "manual")

    _run(scenario())


@pytest.mark.parametrize("state", ["lost", "new-state", None])
def test_nothing_is_chosen_while_it_is_unknown_if_there_is_a_cook(state):
    """Choosing would seem to change a cook that may still be running."""

    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        await base.set_target(1, 132.8)
        await base.start_next_cook(1)
        fake.move("probe1", state)
        await asyncio.sleep(0.05)
        await _fails(base.set_target(1, 150), device_module.CookStateUnknown)
        with pytest.raises(device_module.CookStateUnknown):
            base.set_mode(1, "manual")
        assert base.next_cook(1) == device_module.NextCook(132.8, "smart")
        assert len(_commands(fake)) == 1

    _run(scenario())
