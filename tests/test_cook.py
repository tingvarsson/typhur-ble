"""Starting and stopping cooks, against the simulated base in test_device."""

from __future__ import annotations

import asyncio

import pytest

from conftest import protocol
from test_device import OWNER, FakeBase, _connected, _run, device_module


@pytest.fixture(autouse=True)
def short_timeouts(monkeypatch):
    monkeypatch.setattr(device_module, "_COMMAND_TIMEOUT", 0.5)
    monkeypatch.setattr(device_module, "_REPORT_WAIT", 0.1)
    monkeypatch.setattr(device_module, "_LATE_RECEIPT_WAIT", 0.1)
    monkeypatch.setattr(device_module, "_HUNG_WRITE_WAIT", 0.1)
    monkeypatch.setattr(device_module, "_FRAGMENT_DELAY", 0.001)


def _base(*states: str) -> FakeBase:
    """A base whose first probes are in these states, without a cook."""
    fake = FakeBase(owner=OWNER)
    for probe, state in zip(fake.probes, states):
        probe["cookingState"] = state
        for key in ("cookUuid", "startClient", "setParams", "curCookSec"):
            probe.pop(key, None)
    return fake


def _commands(fake: FakeBase) -> list[dict]:
    """The cook commands the base received (not status requests)."""
    return [m for m in fake.received if m["cmdType"].endswith(":cooking:action")]


@pytest.mark.parametrize("mode, name", [("smart", "Smart cook"), ("manual", "Manual cook")])
def test_start(mode, name):
    async def scenario():
        fake = _base("standby", "standby")
        base = await _connected(fake)
        await base.start_cook(2, mode, 132.8)
        (command,) = _commands(fake)
        assert command["cmdType"] == "WT04:cooking:action"
        data = dict(command["cmdData"])
        cook_id = data.pop("cookUuid")
        assert len(cook_id) == 32 and int(cook_id, 16)
        assert data == {
            "cookingAction": 1,
            "probeColor": "probe2",
            "cookingMode": mode,
            "startClient": "android",
            "setParams": [{"setTemperature": 1330}],  # whole degrees F
            "cookingData": {
                "dataType": "manual",
                "dataId": "",
                "dataName": name,
                "dataImgUrl": "",
            },
        }
        probe = base.status.probes[2]
        assert (probe.cooking_state, probe.cooking_mode) == ("cooking", mode)
        assert probe.target_temperature == 133

        fake.probe("probe1")["cookingState"] = "standby"
        fake.send_status()
        await asyncio.sleep(0.01)
        await base.start_cook(1, mode, 140)
        assert _commands(fake)[1]["cmdData"]["cookUuid"] != cook_id

    _run(scenario())


async def _fails(operation, error: type[Exception]):
    try:
        await asyncio.wait_for(operation, 5)
    except error as err:
        assert type(err) is error
        assert isinstance(err, device_module.CommandError)
        return err
    raise AssertionError(f"expected {error.__name__}")


async def _report(fake: FakeBase) -> None:
    """The base pushes a report of its probes, and it arrives."""
    fake.send_status()
    await asyncio.sleep(0.01)


@pytest.mark.parametrize("target", [31.9, 212.1, float("nan")])
def test_target_out_of_range(target):
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        await _fails(base.start_cook(1, "smart", target), device_module.TargetNotAccepted)
        assert _commands(fake) == []

    _run(scenario())


@pytest.mark.parametrize("state", ["cooking", "remove", "resting", "ready"])
def test_start_refused_during_a_cook(state):
    async def scenario():
        fake = _base(state)
        base = await _connected(fake)
        await _fails(base.start_cook(1, "smart", 140), device_module.CookAlreadyActive)
        assert _commands(fake) == []

    _run(scenario())


@pytest.mark.parametrize("state", ["cooking", "remove", "resting", "ready"])
@pytest.mark.parametrize("client", ["android", "ios", "device"])
def test_stop_a_cook_started_elsewhere(state, client):
    async def scenario():
        fake = _base(state)
        fake.probe("probe1").update(cookUuid="ab" * 16, startClient=client)
        base = await _connected(fake)
        await base.stop_cook(1)
        (command,) = _commands(fake)
        assert command["cmdData"] == {
            "cookingAction": 2,
            "probeColor": "probe1",
            "cookUuid": "ab" * 16,
        }
        assert base.status.probes[1].cooking_state == "standby"

    _run(scenario())


@pytest.mark.parametrize("target, tenths", [(32, 320), (212, 2120)])
def test_target_at_the_ends_of_the_range(target, tenths):
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        await base.start_cook(1, "manual", target)
        assert _commands(fake)[0]["cmdData"]["setParams"] == [{"setTemperature": tenths}]

    _run(scenario())


def test_probe_is_addressed_by_its_reported_colour():
    """A WT03 names its probes, and may list them in either order."""

    async def scenario():
        fake = _base("standby", "standby")
        del fake.probes[2:]
        fake.probes[0]["probeColor"] = "bright"
        fake.probes[1]["probeColor"] = "dark"
        base = await _connected(fake)
        await base.start_cook(1, "manual", 140)
        await base.stop_cook(1)
        assert [m["cmdData"]["probeColor"] for m in _commands(fake)] == ["dark", "dark"]

    _run(scenario())


def test_probe_the_base_does_not_report():
    async def scenario():
        fake = _base("standby")
        del fake.probes[1:]
        base = await _connected(fake)
        await _fails(base.start_cook(2, "smart", 140), device_module.ProbeNotReady)
        await _fails(base.stop_cook(2), device_module.ProbeNotReady)
        assert _commands(fake) == []

    _run(scenario())


def test_stop_without_a_cook():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        await _fails(base.stop_cook(1), device_module.NotCooking)
        assert _commands(fake) == []

    _run(scenario())


@pytest.mark.parametrize(
    "code, error",
    [
        (1, "CommandRefused"),
        (2, "TargetNotAccepted"),
        (3, "ProbeNotReady"),
        (4, "NotCooking"),
        (5, "CommandRefused"),
        (8, "CookAlreadyActive"),
    ],
)
def test_refused_by_the_base(code, error):
    async def scenario():
        fake = _base("charging")
        base = await _connected(fake)
        fake.refuse = code
        err = await _fails(base.start_cook(1, "smart", 140), getattr(device_module, error))
        assert err.error_code == code
        assert err.reason == protocol.RECEIPT_ERRORS[code]
        assert len(_commands(fake)) == 1

    _run(scenario())


def test_success_without_effect():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        fake.ignore = True
        await _fails(base.start_cook(1, "smart", 140), device_module.NoEffect)
        assert len(_commands(fake)) == 1
        # The operation asked for reports; that isn't sending the command again.
        assert [m["cmdType"] for m in fake.received].count("WT04:status:request") >= 1

    _run(scenario())


def test_stop_without_effect():
    async def scenario():
        fake = _base("cooking")
        fake.probe("probe1")["cookUuid"] = "ab" * 16
        base = await _connected(fake)
        fake.ignore = True
        await _fails(base.stop_cook(1), device_module.NoEffect)

    _run(scenario())


def test_no_answer():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        fake.ignore, fake.answer_commands = True, False
        await _fails(base.start_cook(1, "smart", 140), device_module.NoAnswer)
        assert len(_commands(fake)) == 1

    _run(scenario())


@pytest.mark.parametrize("spontaneous", [True, False])
def test_lost_receipt(spontaneous):
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        fake.answer_commands, fake.report_changes = False, spontaneous
        await base.start_cook(1, "smart", 140)
        assert len(_commands(fake)) == 1

    _run(scenario())


@pytest.mark.parametrize("report", ["probe missing", "state missing", "lost", "no report"])
def test_stop_is_not_confirmed_by(report):
    async def scenario():
        fake = _base("cooking")
        fake.probe("probe1")["cookUuid"] = "ab" * 16
        base = await _connected(fake)
        fake.ignore = True
        if report == "probe missing":
            del fake.probes[0]
        elif report == "state missing":
            del fake.probes[0]["cookingState"]
        elif report == "lost":
            fake.probes[0]["cookingState"] = "lost"
        else:
            fake.answer_status = "nothing"
        await _fails(base.stop_cook(1), device_module.NoEffect)

    _run(scenario())


def test_disconnect_during_a_command():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        fake.drop_on_command = True
        await _fails(base.start_cook(1, "smart", 140), device_module.ConnectionLost)
        await _fails(base.start_cook(1, "smart", 140), device_module.ConnectionLost)
        assert len(_commands(fake)) == 1
        # Nothing is left waiting: the next command works.
        fake.drop_on_command = False
        await base.connect()
        await asyncio.wait_for(base.start_cook(1, "smart", 140), 5)

    _run(scenario())


@pytest.mark.parametrize("after", [0.015, 0.1])  # while sending, and while waiting
def test_cancelled_command(monkeypatch, after):
    async def scenario():
        monkeypatch.setattr(device_module, "_COMMAND_TIMEOUT", 30)
        monkeypatch.setattr(device_module, "_FRAGMENT_DELAY", 0.01)
        fake = _base("standby")
        base = await _connected(fake)
        fake.ignore, fake.answer_commands = True, False
        task = asyncio.ensure_future(base.start_cook(1, "smart", 140))
        await asyncio.sleep(after)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        fake.ignore, fake.answer_commands = False, True
        await asyncio.wait_for(base.start_cook(1, "smart", 140), 5)

    _run(scenario())


def test_two_starts_at_once():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        first, second = await asyncio.gather(
            base.start_cook(1, "smart", 140),
            base.start_cook(1, "manual", 150),
            return_exceptions=True,
        )
        assert first is None
        assert type(second) is device_module.CookAlreadyActive
        assert len(_commands(fake)) == 1

    _run(scenario())


def test_commands_run_one_at_a_time():
    async def scenario():
        fake = _base("standby", "standby")
        base = await _connected(fake)
        fake.ignore = True
        tasks = [
            asyncio.ensure_future(base.start_cook(slot, "smart", 140)) for slot in (1, 2)
        ]
        await asyncio.sleep(0.2)
        assert len(_commands(fake)) == 1
        await asyncio.gather(*tasks, return_exceptions=True)
        assert len(_commands(fake)) == 2

    _run(scenario())


def test_two_probes_with_separate_cooks():
    async def scenario():
        fake = _base("standby", "standby")
        fake.report_cook_ids = False
        base = await _connected(fake)
        await asyncio.gather(
            base.start_cook(1, "smart", 140), base.start_cook(2, "manual", 150)
        )
        first, second = (m["cmdData"]["cookUuid"] for m in _commands(fake))
        await base.stop_cook(2)
        assert base.status.probes[1].cooking_state == "cooking"
        await base.stop_cook(1)
        assert [m["cmdData"]["cookUuid"] for m in _commands(fake)[2:]] == [second, first]

    _run(scenario())


async def _running(fake: FakeBase, mode: str = "smart", client: str = "device"):
    """A base 100 s into a cook on probe 1."""
    fake.probe("probe1").update(
        cookingState="cooking",
        cookingMode=mode,
        cookUuid="ab" * 16,
        startClient=client,
        setParams=[{"setTemperature": 1400}],
        curCookSec=100,
    )
    return await _connected(fake)


@pytest.mark.parametrize("mode", ["smart", "manual"])
@pytest.mark.parametrize("client", ["android", "ios", "device"])
def test_change_target(mode, client):
    async def scenario():
        fake = _base("standby")
        base = await _running(fake, mode, client)
        await base.change_target(1, 150.8)
        (command,) = _commands(fake)
        assert command["cmdData"] == {
            "cookingAction": 1,
            "probeColor": "probe1",
            "cookingMode": mode,
            "cookUuid": "ab" * 16,
            "startClient": client,
            "setParams": [{"setTemperature": 1510}],
            "cookingData": None,
        }
        probe = base.status.probes[1]
        assert probe.target_temperature == 151
        assert (probe.cook_id, probe.cooking_mode) == ("ab" * 16, mode)
        assert probe.elapsed_seconds == 100

    _run(scenario())


def test_cook_replaced_unnoticed_is_not_changed():
    """The base refuses another cook's ID during a cook."""

    async def scenario():
        fake = _base("standby")
        base = await _running(fake)
        fake.probe("probe1")["cookUuid"] = "cd" * 16
        err = await _fails(base.change_target(1, 150), device_module.CommandRefused)
        assert err.error_code == 8 and err.reason == protocol.RECEIPT_ERRORS[8]
        assert fake.probe("probe1")["setParams"] == [{"setTemperature": 1400}]

    _run(scenario())


@pytest.mark.parametrize("state", ["standby", "charging", "lost", None])
def test_change_without_a_cook(state):
    async def scenario():
        fake = _base("standby")
        base = await _running(fake)
        fake.probe("probe1")["cookingState"] = state
        await _report(fake)
        await _fails(base.change_target(1, 150), device_module.NotCooking)
        assert _commands(fake) == []

    _run(scenario())


@pytest.mark.parametrize("target", [31.9, 212.1, float("nan")])
def test_change_to_a_target_out_of_range(target):
    async def scenario():
        fake = _base("standby")
        base = await _running(fake)
        await _fails(base.change_target(1, target), device_module.TargetNotAccepted)
        assert _commands(fake) == []

    _run(scenario())


def test_change_without_an_id():
    async def scenario():
        fake = _base("cooking")
        base = await _connected(fake)
        await _fails(base.change_target(1, 150), device_module.CookIdUnknown)
        assert _commands(fake) == []

    _run(scenario())


@pytest.mark.parametrize("field", ["cookingMode", "startClient"])
def test_change_does_not_guess(field):
    """A cook started elsewhere, with its mode or starting client left out."""

    async def scenario():
        fake = _base("standby")
        base = await _running(fake)
        del fake.probe("probe1")[field]
        await _report(fake)
        err = await _fails(base.change_target(1, 150), device_module.CookDetailsUnknown)
        assert "use the base station" in str(err)
        assert _commands(fake) == []

    _run(scenario())


@pytest.mark.parametrize(
    "omitted", [("cookUuid",), ("cookingMode",), ("startClient",),
                ("cookUuid", "cookingMode", "startClient")],
)
def test_change_a_cook_started_here(omitted):
    """What the base leaves out is remembered, and stays remembered."""

    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        await base.start_cook(1, "manual", 140)
        for field in omitted:
            del fake.probe("probe1")[field]
        fake.report_cook_ids = False
        await _report(fake)
        await base.change_target(1, 150)
        await base.stop_cook(1)
        start, change, stop = (m["cmdData"] for m in _commands(fake))
        assert change["cookUuid"] == stop["cookUuid"] == start["cookUuid"]
        assert (change["cookingMode"], change["startClient"]) == ("manual", "android")

    _run(scenario())


@pytest.mark.parametrize(
    "after",
    [
        {},  # "success", but the old target
        {"setParams": [{"setTemperature": 1500}], "cookUuid": "cd" * 16},
        {"setParams": [{"setTemperature": 1500}], "cookingMode": "manual"},
        {"setParams": [{"setTemperature": 1500}], "cookingState": "standby"},
    ],
    ids=["old target", "other cook", "other mode", "ended"],
)
def test_change_is_not_confirmed_by(after):
    class Other(FakeBase):
        def apply(self, data):
            self.probe(data["probeColor"]).update(after)

    async def scenario():
        fake = Other(owner=OWNER)
        base = await _running(fake)
        await _fails(base.change_target(1, 150), device_module.NoEffect)
        assert len(_commands(fake)) == 1

    _run(scenario())


def test_change_to_the_same_target():
    """There is nothing to change, so nothing is sent."""

    async def scenario():
        fake = _base("standby")
        base = await _running(fake)
        assert await base.change_target(1, 140) is False
        assert _commands(fake) == []
        assert await base.change_target(1, 150) is True

    _run(scenario())


def test_cook_without_an_id():
    async def scenario():
        fake = _base("cooking")
        base = await _connected(fake)
        err = await _fails(base.stop_cook(1), device_module.CookIdUnknown)
        assert "use the base station" in str(err)
        assert _commands(fake) == []

    _run(scenario())


async def _own_cook_without_reported_id(fake: FakeBase):
    fake.report_cook_ids = False
    base = await _connected(fake)
    await base.start_cook(1, "smart", 140)
    fake.probe("probe1")["curCookSec"] = 100
    await _report(fake)
    return base


def test_remembered_id_stops_the_cook_started_here():
    async def scenario():
        fake = _base("standby")
        base = await _own_cook_without_reported_id(fake)
        fake.probes[0].update(cookingState="resting", curCookSec=400)
        await _report(fake)
        await base.stop_cook(1)
        start, stop = (m["cmdData"] for m in _commands(fake))
        assert stop["cookUuid"] == start["cookUuid"]

    _run(scenario())


@pytest.mark.parametrize(
    "change",
    [
        "ended",
        "probe missing",
        "started on the base",
        "other mode",
        "time went back",
    ],
)
def test_remembered_id_is_not_used_for_another_cook(change):
    async def scenario():
        fake = _base("standby")
        base = await _own_cook_without_reported_id(fake)
        ours = dict(fake.probe("probe1"))
        if change == "ended":
            fake.probes[0]["cookingState"] = "standby"
            await _report(fake)
        elif change == "probe missing":
            del fake.probes[0]
            await _report(fake)
            fake.probes.insert(0, ours)
        elif change == "started on the base":
            fake.probes[0]["startClient"] = "device"
        elif change == "other mode":
            fake.probes[0]["cookingMode"] = "manual"
        else:
            fake.probes[0]["curCookSec"] = 5
        # Another cook now looks much like ours.
        if change == "ended":
            fake.probes[0].update(ours)
        await _report(fake)
        await _fails(base.stop_cook(1), device_module.CookIdUnknown)
        assert len(_commands(fake)) == 1

    _run(scenario())


def test_remembered_id_is_dropped_after_reconnecting():
    async def scenario():
        fake = _base("standby")
        base = await _own_cook_without_reported_id(fake)
        fake.drop()
        await base.connect()
        await _fails(base.stop_cook(1), device_module.CookIdUnknown)

    _run(scenario())


def test_remembered_id_is_dropped_after_a_long_silence(monkeypatch):
    async def scenario():
        fake = _base("standby")
        base = await _own_cook_without_reported_id(fake)
        monkeypatch.setattr(device_module, "_MAX_REPORT_GAP", 0.02)
        await asyncio.sleep(0.05)
        await _fails(base.stop_cook(1), device_module.CookIdUnknown)

    _run(scenario())


def test_cook_command_errors_and_log_mask_ids(caplog):
    class Leaky(FakeBase):
        def receipt(self, command, success, error=None, **extra):
            message = super().receipt(command, success, error, **extra)
            if command["cmdType"].endswith(":cooking:action"):
                message["cmdData"]["errorReason"] = f"busy with {command['cmdData']['cookUuid']}"
            return message

    async def scenario():
        fake = Leaky(owner=OWNER)
        fake.probes[0]["cookingState"] = "standby"
        fake.probes[0].pop("cookUuid")
        base = await _connected(fake)
        fake.refuse = 5
        err = await _fails(base.start_cook(1, "smart", 140), device_module.CommandRefused)
        cook_id = _commands(fake)[0]["cmdData"]["cookUuid"]
        assert cook_id not in str(err) and cook_id not in err.reason
        assert "busy with" in err.reason
        return cook_id

    with caplog.at_level("DEBUG", logger="typhur_ble"):
        cook_id = _run(scenario())
    assert cook_id not in caplog.text


def _cook_in(state: str, model: str = "WT04") -> FakeBase:
    """A base of this model with a cook on probe 1 that was started elsewhere."""
    fake = _base(state)
    fake.report["cmdType"] = f"{model}:status:report"
    fake.probe("probe1").update(cookUuid="ab" * 16, startClient="device", cookingMode="smart")
    return fake


def test_begin_resting():
    async def scenario():
        fake = _cook_in("cooking")
        base = await _connected(fake)
        fake.move("probe1", "remove")
        await asyncio.sleep(0.01)
        await base.begin_resting(1)
        (command,) = _commands(fake)
        assert command["cmdData"] == {
            "cookingAction": 4,
            "probeColor": "probe1",
            "cookUuid": "ab" * 16,
        }
        assert base.status.probes[1].cooking_state == "resting"

    _run(scenario())


@pytest.mark.parametrize("state", ["cooking", "resting", "ready", "lost"])
def test_begin_resting_refused_outside_remove(state):
    async def scenario():
        fake = _cook_in(state)
        base = await _connected(fake)
        await _fails(base.begin_resting(1), device_module.NotInRemove)
        assert _commands(fake) == []

    _run(scenario())


def test_begin_resting_without_a_cook():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        await _fails(base.begin_resting(1), device_module.NotCooking)
        assert _commands(fake) == []

    _run(scenario())


def test_begin_resting_is_only_confirmed_by_resting():
    async def scenario():
        fake = _cook_in("remove")
        base = await _connected(fake)
        fake.ignore = True
        operation = asyncio.ensure_future(base.begin_resting(1))
        await asyncio.sleep(0.05)
        fake.move("probe1", "ready")
        err = await _fails(operation, device_module.NoEffect)
        assert "firmware update" in str(err)

    _run(scenario())


@pytest.mark.parametrize("model", ["WT01", "WT03", "WT04", "WT05", "WT08", "WT10", "WT11", "WT13"])
@pytest.mark.parametrize("state", ["cooking", "remove", "resting", "ready"])
def test_stop_or_finish(model, state):
    async def scenario():
        fake = _cook_in(state, model)
        base = await _connected(fake)
        await base.stop_cook(1)
        (command,) = _commands(fake)
        finish = state == "ready" and model in ("WT01", "WT10", "WT11", "WT13")
        assert command["cmdData"] == {
            "cookingAction": 5 if finish else 2,
            "probeColor": "probe1",
            "cookUuid": "ab" * 16,
        }
        assert base.status.probes[1].cooking_state == "standby"

    _run(scenario())


def test_stop_or_finish_is_chosen_after_the_earlier_command():
    async def scenario():
        fake = _cook_in("resting", "WT01")
        fake.probes[1]["cookingState"] = "standby"
        base = await _connected(fake)
        fake.ignore = True
        start = asyncio.ensure_future(base.start_cook(2, "smart", 140))
        stop = asyncio.ensure_future(base.stop_cook(1))
        await asyncio.sleep(0.05)
        fake.move("probe1", "ready")
        await _fails(start, device_module.NoEffect)
        fake.ignore = False
        await stop
        assert _commands(fake)[1]["cmdData"]["cookingAction"] == 5

    _run(scenario())


@pytest.mark.parametrize(
    "state, operation", [("cooking", "stop_cook"), ("ready", "stop_cook"), ("remove", "begin_resting")]
)
def test_no_effect_suggests_a_firmware_update(state, operation):
    async def scenario():
        fake = _cook_in(state, "WT03")
        base = await _connected(fake)
        fake.ignore = True
        err = await _fails(getattr(base, operation)(1), device_module.NoEffect)
        assert "firmware update of the base station" in str(err)

    _run(scenario())


def test_start_without_effect_does_not_mention_firmware():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        fake.ignore = True
        err = await _fails(base.start_cook(1, "smart", 140), device_module.NoEffect)
        assert "firmware" not in str(err)

    _run(scenario())


class _ReportThenReceipt(FakeBase):
    """Acts on a command and reports it, then answers with this error."""

    late_error: int | None = 5
    drop_after_report = False

    def act_on(self, command, apply):
        apply(command["cmdData"])
        self.send_status()
        if self.drop_after_report:
            asyncio.get_running_loop().call_later(0.02, self.drop)
        else:
            self.send(self.receipt(command, False, self.late_error), delay=0.02)


def test_refusal_after_the_change_is_shown():
    async def scenario():
        fake = _ReportThenReceipt(owner=OWNER)
        fake.probes[0]["cookingState"] = "standby"
        base = await _connected(fake)
        err = await _fails(base.start_cook(1, "smart", 140), device_module.CommandRefused)
        assert err.error_code == 5

    _run(scenario())


@pytest.mark.parametrize("limit", [0.5, 0.05], ids=["within the limit", "limit ends first"])
def test_disconnect_after_the_change_is_shown(monkeypatch, limit):
    """The change was seen, so it succeeded."""

    async def scenario():
        monkeypatch.setattr(device_module, "_COMMAND_TIMEOUT", limit)
        fake = _ReportThenReceipt(owner=OWNER)
        fake.drop_after_report = True
        fake.probes[0]["cookingState"] = "standby"
        base = await _connected(fake)
        await base.start_cook(1, "smart", 140)

    _run(scenario())


def test_receipt_that_follows_the_report_is_received():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        fake.receipt_delay = 0.03
        before = base.last_receipt
        await base.start_cook(1, "smart", 140)
        assert base.last_receipt is not before and base.last_receipt.success

    _run(scenario())


def test_no_receipt_within_the_limit_of_a_seen_change(monkeypatch):
    async def scenario():
        monkeypatch.setattr(device_module, "_LATE_RECEIPT_WAIT", 30)
        fake = _base("standby")
        base = await _connected(fake)
        fake.answer_commands = False
        await asyncio.wait_for(base.start_cook(1, "smart", 140), 5)

    _run(scenario())


class _Rounding(FakeBase):
    """Takes a target but keeps another one, off by this many tenths."""

    off = 2

    def apply(self, data):
        error = super().apply(data)
        probe = self.probe(data["probeColor"])
        tenths = data["setParams"][0]["setTemperature"] if "setParams" in data else None
        if tenths is not None:
            probe["setParams"] = [{"setTemperature": tenths + self.off}]
        return error


@pytest.mark.parametrize("report_ids", [True, False])
@pytest.mark.parametrize("off", [2, -9])
def test_start_with_a_slightly_different_target(report_ids, off):
    async def scenario():
        fake = _Rounding(owner=OWNER)
        fake.off, fake.report_cook_ids = off, report_ids
        fake.probes[0]["cookingState"] = "standby"
        fake.probes[0].pop("cookUuid")
        base = await _connected(fake)
        err = await _fails(base.start_cook(1, "smart", 132.8), device_module.OtherTarget)
        assert "is running" in str(err) and err.target == (1330 + off) / 10
        assert f"{(1330 + off) / 10:.1f} \u00b0F" in str(err)
        # It can be stopped even if the base never names it.
        await base.stop_cook(1)
        start, stop = (m["cmdData"] for m in _commands(fake))
        assert stop["cookUuid"] == start["cookUuid"]

    _run(scenario())


@pytest.mark.parametrize(
    "after",
    [
        {"setParams": [{"setTemperature": 1410}]},  # a whole degree off
        {"setParams": [{"setTemperature": 1402}], "cookUuid": "cd" * 16},
        {"setParams": [{"setTemperature": 1402}], "cookingMode": "manual"},
        {"setParams": [{"setTemperature": 1402}], "startClient": "device"},
    ],
    ids=["too far off", "other cook", "other mode", "other client"],
)
def test_start_does_not_claim_another_cook(after):
    class Other(FakeBase):
        def apply(self, data):
            super().apply(data)
            self.probe(data["probeColor"]).update(after)

    async def scenario():
        fake = Other(owner=OWNER)
        fake.probes[0]["cookingState"] = "standby"
        base = await _connected(fake)
        err = await _fails(base.start_cook(1, "smart", 140), device_module.NoEffect)
        assert "is running" not in str(err)

    _run(scenario())


def test_change_to_a_slightly_different_target():
    async def scenario():
        fake = _Rounding(owner=OWNER)
        fake.probes[0]["cookingState"] = "standby"
        base = await _running(fake)
        err = await _fails(base.change_target(1, 150), device_module.OtherTarget)
        assert err.target == 150.2 and "150.2 \u00b0F" in str(err)

    _run(scenario())


@pytest.mark.parametrize("times", [1, 2], ids=["cancelled", "cancelled twice"])
def test_cancelled_command_with_a_hung_write(monkeypatch, times):
    async def scenario():
        monkeypatch.setattr(device_module, "_COMMAND_TIMEOUT", 30)
        fake = _base("standby")
        base = await _connected(fake)
        fake.client.hang = True
        task = asyncio.ensure_future(base.start_cook(1, "smart", 140))
        for _ in range(times):
            await asyncio.sleep(0.02)
            task.cancel()
        done, _ = await asyncio.wait([task], timeout=2)
        assert done and task.cancelled()
        # Half a message was sent, so the link can't be used any more.
        assert not base.connected and not fake.client.connected
        fake.client.hang = False
        await base.connect()
        await asyncio.wait_for(base.start_cook(1, "smart", 140), 5)

    _run(scenario())


def test_timed_out_command_with_a_hung_write():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        fake.client.hang = True
        await _fails(base.start_cook(1, "smart", 140), device_module.ConnectionLost)
        assert not base.connected and not fake.client.connected
        fake.client.hang = False
        await base.connect()
        await asyncio.wait_for(base.start_cook(1, "smart", 140), 5)

    _run(scenario())


def test_hung_write_and_hung_disconnect(monkeypatch):
    async def scenario():
        monkeypatch.setattr(device_module, "_DROP_TIMEOUT", 0.1)
        fake = _base("standby")
        base = await _connected(fake)
        fake.client.hang = True
        fake.client.disconnect = asyncio.Event().wait
        await _fails(base.start_cook(1, "smart", 140), device_module.ConnectionLost)

    _run(scenario())


def _last_cook(base):
    return base.last_commands[protocol.COOKING_ACTION_SUFFIX]


def test_last_command_and_reply_are_kept_for_diagnostics():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        assert base.last_commands == {}
        await base.start_cook(1, "smart", 130)
        assert _last_cook(base).message["cmdData"]["cookingAction"] == 1
        assert _last_cook(base).receipt.success
        # Neither a status request nor a command that was never sent replaces them.
        await base.request_status()
        with pytest.raises(device_module.CookAlreadyActive):
            await base.start_cook(1, "smart", 140)
        assert _last_cook(base).message["cmdData"]["setParams"] == [{"setTemperature": 1300}]
        assert _last_cook(base).receipt.cmd_type == "WT04:cooking:action"
        fake.refuse = 2
        with pytest.raises(device_module.TargetNotAccepted):
            await base.change_target(1, 140)
        assert _last_cook(base).message["cmdData"]["setParams"] == [{"setTemperature": 1400}]
        assert _last_cook(base).receipt.error_code == 2

    _run(scenario())


def test_a_reply_is_never_shown_for_another_command():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        await base.start_cook(1, "smart", 130)
        fake.answer_commands = False
        await base.change_target(1, 140)
        assert _last_cook(base).message["cmdData"]["setParams"] == [{"setTemperature": 1400}]
        assert _last_cook(base).receipt is None

    _run(scenario())


def test_a_reply_after_the_timeout_is_still_kept():
    async def scenario():
        fake = _base("standby")
        base = await _connected(fake)
        fake.report_changes = False
        fake.ignore = True
        fake.receipt_delay = 0.6
        with pytest.raises(device_module.NoAnswer):
            await base.start_cook(1, "smart", 130)
        assert _last_cook(base).receipt is None
        await asyncio.sleep(0.3)
        assert _last_cook(base).receipt.success

    _run(scenario())
