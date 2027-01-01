"""Cooks on a real WT03, replayed against the simulated base.

fixtures/wt03_cook.json holds messages between this integration and a WT03 with
firmware 58, with every ID and serial number replaced and the times shifted.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from conftest import FIXTURES
from test_device import COOK_FIELDS, FakeBase, _connected, _run, device_module

RECORDED = json.loads((FIXTURES / "wt03_cook.json").read_text())
# What a cook command decides; the rest is measured or counts on by itself.
DECIDED = ("cookingState", "cookingMode", "startClient", "setParams")


async def _session(report: dict):
    fake = FakeBase.wt03(report)
    replies: list[dict] = []
    send = fake.send

    def record(message, delay=0):
        replies.append(json.loads(json.dumps(message)))
        send(message, delay)

    fake.send = record
    return fake, await _connected(fake), replies


def _command(fake: FakeBase) -> dict:
    (command,) = [m for m in fake.received if m["cmdType"].endswith(":cooking:action")]
    return command["cmdData"]


def _receipts(replies: list[dict]) -> list[dict]:
    """The receipts for cook commands, without the command's ID."""
    receipts = [m["cmdData"] for m in replies if m["cmdType"] == "device:cmd:receipt"]
    return [
        {k: v for k, v in data.items() if k != "cmdId"}
        for data in receipts
        if data["cmdType"].endswith(":cooking:action")
    ]


def _dark(report: dict) -> dict:
    return next(p for p in report["cmdData"]["probes"] if p["probeColor"] == "dark")


@pytest.mark.parametrize(
    "name, operation",
    [
        ("start_smart", lambda base: base.start_cook(1, "smart", 132.8)),
        ("start_manual", lambda base: base.start_cook(1, "manual", 104)),
        ("change", lambda base: base.change_target(1, 86)),
        ("change_started_on_base", lambda base: base.change_target(1, 140)),
        ("stop_resting", lambda base: base.stop_cook(1)),
        ("stop_ready", lambda base: base.stop_cook(1)),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_simulated_base_answers_like_a_wt03(name, operation):
    recorded = RECORDED[name]

    async def scenario():
        fake, base, replies = await _session(recorded["before"])
        await operation(base)

        sent, expected = _command(fake), dict(recorded["command"]["cmdData"])
        if name.startswith("start"):  # each cook gets a new ID
            assert sent["cookUuid"] != expected["cookUuid"]
            expected["cookUuid"] = sent["cookUuid"]
        assert sent == expected

        receipt = dict(recorded["receipt"]["cmdData"])
        assert receipt.pop("cmdId") == recorded["command"]["cmdId"]
        assert _receipts(replies) == [receipt]

        report = next(m for m in reversed(replies) if m["cmdType"] == "WT03:status:report")
        simulated, real = _dark(report), _dark(recorded["after"])
        assert set(simulated) == set(real)
        assert {k: simulated.get(k) for k in DECIDED} == {k: real.get(k) for k in DECIDED}
        assert simulated.get("cookUuid") == (sent["cookUuid"] if "cookUuid" in real else None)
        last = "lastSetTemperature"
        assert report["cmdData"][last] == recorded["after"]["cmdData"][last]

    _run(scenario())


def test_start_with_the_probe_in_its_charger():
    recorded = RECORDED["start_in_charger"]

    async def scenario():
        _fake, base, replies = await _session(recorded["before"])
        with pytest.raises(device_module.ProbeNotReady):
            await base.start_cook(1, "smart", 132.8)
        receipt = dict(recorded["receipt"]["cmdData"])
        del receipt["cmdId"]
        assert _receipts(replies) == [receipt]

    _run(scenario())


def test_probe_put_in_its_charger_during_a_cook():
    """The base ends the cook by itself, so there is nothing left to stop."""
    recorded = RECORDED["put_in_charger"]
    assert not set(COOK_FIELDS) & set(_dark(recorded["after"]))

    async def scenario():
        fake, base, _replies = await _session(recorded["before"])
        assert not base.status.probes[1].is_idle
        fake.report = recorded["after"]
        fake.send_status()
        await _seen(base, "charged")
        assert base.status.probes[1].is_idle
        with pytest.raises(device_module.NotCooking):
            await base.stop_cook(1)

    _run(scenario())


def test_smart_cook_may_rest_without_asking_for_removal():
    """The food passed its target before the base had predicted the time left."""
    recorded = RECORDED["rests_by_itself"]

    async def scenario():
        fake, base, _replies = await _session(recorded["before"])
        cook_id = base.status.probes[1].cook_id
        fake.report = recorded["after"]
        fake.send_status()
        await _seen(base, "resting")
        probe = base.status.probes[1]
        assert (probe.cook_id, probe.elapsed_seconds) == (cook_id, 244)
        with pytest.raises(device_module.NotInRemove):
            await base.begin_resting(1)

    _run(scenario())


def test_manual_cook_gets_ready_and_stops_counting():
    recorded = RECORDED["ready_by_itself"]

    async def scenario():
        fake, base, _replies = await _session(recorded["before"])
        fake.report = recorded["after"]
        fake.send_status()
        await _seen(base, "ready")
        fake.report = RECORDED["stop_ready"]["before"]  # 12 seconds later
        fake.send_status()
        await asyncio.sleep(0.01)
        assert base.status.probes[1].elapsed_seconds == 16

    _run(scenario())


async def _seen(base, state: str) -> None:
    async with asyncio.timeout(1):
        while base.status.probes[1].cooking_state != state:
            await asyncio.sleep(0.001)
