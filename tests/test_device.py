"""Session tests for device.py against a simulated base station.

bleak and bleak-retry-connector are replaced with small stubs, so this runs
without Home Assistant or a Bluetooth adapter.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import logging
import sys
import types

from conftest import FIXTURES, PACKAGE, protocol

# --- bleak stubs -------------------------------------------------------------


class BleakError(Exception):
    pass


def _install_stubs() -> None:
    if "bleak" in sys.modules and hasattr(sys.modules["bleak"], "_typhur_stub"):
        return
    bleak = types.ModuleType("bleak")
    bleak._typhur_stub = True
    bleak.BleakClient = object
    exc = types.ModuleType("bleak.exc")
    exc.BleakError = BleakError
    backends = types.ModuleType("bleak.backends")
    characteristic = types.ModuleType("bleak.backends.characteristic")
    characteristic.BleakGATTCharacteristic = object
    device = types.ModuleType("bleak.backends.device")
    device.BLEDevice = object
    retry = types.ModuleType("bleak_retry_connector")
    retry.BleakClientWithServiceCache = object

    async def establish_connection(_cls, ble_device, _name, **kwargs):
        ble_device.disconnected_callback = kwargs.get("disconnected_callback")
        ble_device.client.connected = True
        return ble_device.client

    retry.establish_connection = establish_connection
    sys.modules.update(
        {
            "bleak": bleak,
            "bleak.exc": exc,
            "bleak.backends": backends,
            "bleak.backends.characteristic": characteristic,
            "bleak.backends.device": device,
            "bleak_retry_connector": retry,
        }
    )


_install_stubs()


def _load_device():
    package = types.ModuleType("typhur_ble")
    package.__path__ = [str(PACKAGE)]
    sys.modules["typhur_ble"] = package
    for name in ("zstd", "protocol", "mask", "device"):
        spec = importlib.util.spec_from_file_location(f"typhur_ble.{name}", PACKAGE / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"typhur_ble.{name}"] = module
        spec.loader.exec_module(module)
    return sys.modules["typhur_ble.device"]


device_module = _load_device()

# --- simulated base ----------------------------------------------------------

# What a base only reports about a probe with a cook.
COOK_FIELDS = (
    "cookingMode", "cookUuid", "startClient", "setParams",
    "totalCookSec", "curCookSec", "curRemainedSec",
)


class FakeChar:
    uuid = protocol.WRITE_CHAR_UUID
    properties = ["write", "write-without-response"]


class FakeServices:
    def get_characteristic(self, _uuid):
        return FakeChar()


class FakeBase:
    """Behaves like a base, based on a factory-fresh WT10 and the official app.

    owner: the user ID the base is paired with (None when factory fresh).
    app_owner: the owner is a Typhur app account, so a refused direct session
        names it (as ha-typhur-sync-gold-ble saw).
    confirm: whether someone taps OK on the pairing prompt. If nobody does,
        the base sends a failure (error 11) when the prompt times out, as the
        WT10 did.
    """

    def __init__(
        self,
        *,
        owner: str | None = None,
        app_owner: bool = False,
        confirm: bool = True,
        answer_status: str = "device:status:request",
    ) -> None:
        self.owner = owner
        self.app_owner = app_owner
        self.confirm = confirm
        self.answer_status = answer_status
        self.trusted = False
        self.client = FakeClient(self)
        self.disconnected_callback = None
        self.received: list[dict] = []
        # What it reports about itself and its probes; tests change it.
        self.report = json.loads((FIXTURES / "status_report.json").read_text())
        self.probes: list[dict] = self.report["cmdData"]["probes"]
        self.frames_in: list[bytes] = []
        # How it treats cook commands; tests change these.
        self.ignore = False  # answer "success" but do nothing
        self.refuse: int | None = None  # fail with this error code
        self.answer_commands = True  # send receipts
        self.receipt_delay = 0.0  # so that the report overtakes the receipt
        self.report_changes = True  # send a report when a cook changes
        self.report_cook_ids = True
        self.drop_on_command = False  # disconnect instead of handling it
        self.echoed_id_length = 20  # a WT10 shortens the cmdId in its receipts
        self.receipt_fields: dict = {}
        # The settings it names when it accepts a session; its reports may have them too.
        self.settings: dict = {}
        self.failure_fields: dict = {}
        # IDs of cooks it started, which it may leave out of its reports.
        self.cook_ids: dict[str, str] = {}
        self._assembler = protocol.FrameAssembler()
        self._seq = 0

    @classmethod
    def wt03(cls, report: dict) -> FakeBase:
        """A WT03 in the state of this recorded status report."""
        fake = cls(owner=OWNER)
        fake.report = copy.deepcopy(report)
        fake.probes = fake.report["cmdData"]["probes"]
        fake.echoed_id_length = 32
        fake.receipt_fields = {"deviceStatus": "normal"}
        fake.failure_fields = {"errorCode": 0}
        # Of these, its reports only have the volume.
        fake.settings = {
            "screenSleepTime": 300,
            "screenBrightness": "high",
            "readyNotification": 3,
            "volume": "high",
        }
        return fake

    def on_write(self, frame: bytes) -> None:
        self.frames_in.append(frame)
        for _type, payload in self._assembler.feed(frame):
            message = protocol.decode_message(payload)
            self.received.append(message)
            self.respond(message)

    def send(self, message: dict, delay: float = 0) -> None:
        payload = protocol.pack_envelope(json.dumps(message).encode())
        loop = asyncio.get_running_loop()
        for frame in protocol.build_frames(payload, self._seq, 64):
            self._seq += 1
            # Deliver later, as a real notification would arrive.
            loop.call_later(delay, self.client.notify, frame)

    def send_status(self) -> None:
        self.send({**self.report, "userId": self.owner})

    def receipt(self, command: dict, success: bool, error: int | None = None, **extra) -> dict:
        data = {
            "cmdId": command["cmdId"][: self.echoed_id_length],
            "cmdType": command["cmdType"],
            "executeResult": "success" if success else "failure",
            **self.receipt_fields,
        }
        if error is not None:
            data.update(self.failure_fields, cmdError=error)
        return {
            "cmdId": "dev" + command["cmdId"][:10],
            "cmdSeqNo": 1,
            "cmdType": "device:cmd:receipt",
            "deviceTimeSecond": 1,
            "appVersion": "1.3.7",
            "controlBoardVersion": "2.1.0",
            "protocol": "BT",
            **extra,
            "cmdData": data,
        }

    def respond(self, command: dict) -> None:
        cmd_type = command["cmdType"]
        if cmd_type == "BT:apply:trust":
            user = command["cmdData"]["userId"]
            mode = command["cmdData"]["mode"]
            if mode == "direct":
                if self.owner is not None and user == self.owner:
                    self.trusted = True
                    receipt = self.receipt(command, True)
                    receipt["cmdData"].update(self.settings)
                    self.send(receipt)
                elif self.owner is not None and self.app_owner:
                    self.send(self.receipt(command, False, 11, userId=self.owner))
                else:
                    self.send(self.receipt(command, False, 11))
            else:  # pair: prompt on the screen, answer again after OK
                self.send(self.receipt(command, False, 10))
                if self.confirm:
                    self.owner, self.app_owner, self.trusted = user, False, True
                    self.send(self.receipt(command, True), delay=0.05)
                else:
                    self.send(self.receipt(command, False, 11), delay=0.1)
        elif cmd_type == self.answer_status and self.trusted:
            self.send_status()
        elif cmd_type.endswith(":cooking:action") and self.trusted:
            self.act_on(command, self.apply)
        elif cmd_type.endswith(":setting:modify") and self.trusted:
            self.act_on(command, self.change_settings)

    def probe(self, color: str) -> dict:
        return next(p for p in self.probes if p["probeColor"] == color)

    def act_on(self, command: dict, apply) -> None:
        if self.drop_on_command:
            self.drop()
            return
        error = self.refuse
        if error is None and not self.ignore:
            error = apply(command["cmdData"])
        if self.answer_commands:
            self.send(self.receipt(command, error is None, error), delay=self.receipt_delay)
        if error is None and not self.ignore and self.report_changes:
            self.send_status()

    def apply(self, data: dict) -> int | None:
        """Act on a cook command; returns the error code if it can't.

        Does what the WT03 in fixtures/wt03_cook.json did.
        """
        color = data["probeColor"]
        probe = self.probe(color)
        running = probe.get("cookingState") in protocol.ACTIVE_COOKING_STATES
        if data["cookingAction"] == 1 and probe.get("cookingState") in ("charging", "charged"):
            return 3
        if "setParams" in data:  # it only keeps whole degrees F, rounding down
            tenths = data["setParams"][0]["setTemperature"] // 10 * 10
            data = {**data, "setParams": [{"setTemperature": tenths}]}
            self.report["cmdData"]["lastSetTemperature"] = tenths
        if data["cookingAction"] == 1 and running:
            # The running cook gets a new target; another cook can't replace it.
            if data["cookUuid"] != probe.get("cookUuid", self.cook_ids.get(color)):
                return 8
            probe["setParams"] = data["setParams"]
        elif data["cookingAction"] == 1:
            self.cook_ids[color] = data["cookUuid"]
            probe.update(
                cookingState="cooking",
                cookingMode=data["cookingMode"],
                setParams=data["setParams"],
                cookUuid=data["cookUuid"],
                startClient=data["startClient"],
                totalCookSec=0,
                curCookSec=0,
                curRemainedSec=None,
            )
            probe.pop("standbySec", None)
            if not self.report_cook_ids:
                del probe["cookUuid"]
        elif data["cookingAction"] == 4:
            probe["cookingState"] = "resting"
        elif data["cookingAction"] in (2, 5):  # stop, finish
            probe.update(cookingState="standby", standbySec=0)
            for key in COOK_FIELDS:
                probe.pop(key, None)

    def change_settings(self, data: dict) -> None:
        for place in (self.settings, self.report["cmdData"]):
            place.update({k: v for k, v in data.items() if k in place})

    def move(self, color: str, state: str) -> None:
        """Move a probe's cook to another state, as the base does on its own."""
        self.probe(color)["cookingState"] = state
        self.send_status()

    def drop(self) -> None:
        self.client.connected = False
        self.disconnected_callback(self.client)


class FakeClient:
    def __init__(self, base: FakeBase) -> None:
        self.base = base
        self.connected = False
        self.services = FakeServices()
        self.mtu_size = 100
        self._callback = None
        self.hang = False  # writes never finish, as on a stuck link

    @property
    def is_connected(self) -> bool:
        return self.connected

    async def start_notify(self, _uuid, callback) -> None:
        self._callback = callback

    async def write_gatt_char(self, _char, data, response=True) -> None:
        assert len(data) <= self.mtu_size - 3
        if self.hang:
            await asyncio.Event().wait()
        self.base.on_write(bytes(data))

    def notify(self, frame: bytes) -> None:
        if self._callback:
            self._callback(None, bytearray(frame))

    async def disconnect(self) -> None:
        self.connected = False


def _run(coro):
    return asyncio.run(coro)


def _make(fake: FakeBase, *, has_user: bool | None = None, **kwargs):
    base = device_module.TyphurBase("AA:BB:CC:DD:EE:FF", "Typhur test", **kwargs)
    saved: dict = {}
    base.set_save_callback(saved.update)
    base.set_ble_device(fake)
    if has_user is not None:
        base.set_advertisement(
            protocol_adv(has_user=has_user)
        )
    return base, saved


def protocol_adv(*, has_user: bool):
    adv_cls = sys.modules["typhur_ble.protocol"].Advertisement
    return adv_cls(
        device_type=12, model="WT10", serial=None, version=3, charging=False,
        low_battery=False, has_user=has_user, connected_to_phone=False, pairing=False,
        base_state=0, probe_states=(0, 0, 0, 0),
    )


def _trust(fake: FakeBase) -> list[tuple[str, str]]:
    return [
        (m["cmdData"]["mode"], m["cmdData"]["userId"])
        for m in fake.received
        if m["cmdType"] == "BT:apply:trust"
    ]


def test_factory_fresh_base_pairs():
    """The WT10 case: no owner, advertisement says no user. Pair straight away."""
    async def scenario():
        fake = FakeBase()
        base, saved = _make(fake, has_user=False)
        await base.connect(pair=True)
        trust = _trust(fake)
        assert [mode for mode, _ in trust] == ["pair"]
        user = trust[0][1]
        assert len(user) == 18 and user.isdigit() and user != protocol.PLACEHOLDER_USER_ID
        assert saved["user_id"] == user and saved["paired"] is True
        assert base.trusted and base.paired
        assert "BT:Pair:Result" in [m["cmdType"] for m in fake.received]
        assert base.status is not None and base.status.probes[1].temperature == 134.27
        trust_cmd = next(m for m in fake.received if m["cmdType"] == "BT:apply:trust")
        assert trust_cmd["cmdData"]["deviceModel"] == "Home Assistant"
        # Messages longer than one frame were fragmented and reassembled.
        assert any(f[1] & protocol.FC_FRAGMENT for f in fake.frames_in)

    _run(scenario())


def test_background_connection_never_pairs():
    """Without pair=True, a base that needs pairing raises instead of prompting."""
    async def scenario():
        fake = FakeBase()
        base, saved = _make(fake, has_user=False)
        try:
            await base.connect()
        except device_module.PairingRequired:
            pass
        else:
            raise AssertionError("expected PairingRequired")
        # The advertisement already said it's unpaired: nothing was sent.
        assert _trust(fake) == []
        assert not base.connected and not fake.client.connected
        assert "paired" not in saved and "user_id" not in saved

    _run(scenario())


def test_paired_entry_on_reset_base_requires_pairing():
    """A base reset after pairing refuses the saved ID; that also needs the dialog."""
    async def scenario():
        fake = FakeBase()
        base, _ = _make(fake, has_user=False, user_id="111111111111111111", paired=True)
        try:
            await base.connect()
        except device_module.PairingRequired:
            pass
        else:
            raise AssertionError("expected PairingRequired")
        assert _trust(fake) == [("direct", "111111111111111111")]

    _run(scenario())


def test_fresh_base_unknown_advertisement_falls_back_to_pairing():
    """Without an advertisement, a direct session is tried first; error 11 leads to pairing."""
    async def scenario():
        fake = FakeBase()
        base, saved = _make(fake)
        await base.connect(pair=True)
        assert [mode for mode, _ in _trust(fake)] == ["direct", "pair"]
        assert base.paired and saved["paired"] is True

    _run(scenario())


def test_paired_base_uses_direct_session():
    async def scenario():
        fake = FakeBase(owner="111111111111111111")
        base, saved = _make(
            fake, has_user=True, user_id="111111111111111111", paired=True
        )
        await base.connect()
        assert _trust(fake) == [("direct", "111111111111111111")]
        assert base.status is not None
        assert "user_id" not in saved and "paired" not in saved

    _run(scenario())


def test_notifications_delivered_twice():
    async def scenario():
        fake = FakeBase(owner="111111111111111111")
        notify = fake.client.notify

        def notify_twice(frame: bytes) -> None:
            notify(frame)
            notify(frame)

        fake.client.notify = notify_twice
        base, _ = _make(fake, has_user=True, user_id="111111111111111111", paired=True)
        await base.connect()
        assert _trust(fake) == [("direct", "111111111111111111")]
        assert base.status is not None

    _run(scenario())


def test_reconnect_after_pairing_is_direct():
    async def scenario():
        fake = FakeBase()
        base, _ = _make(fake, has_user=False)
        await base.connect(pair=True)
        await base.disconnect()
        fake.trusted = False
        fake.client.connected = False
        fake.received.clear()
        await base.connect()
        assert [mode for mode, _ in _trust(fake)] == ["direct"]

    _run(scenario())


def test_app_paired_base_adopts_owner():
    """A base set up in the Typhur app names its owner when refusing a direct session."""
    async def scenario():
        fake = FakeBase(owner="987654321098765432", app_owner=True)
        base, saved = _make(fake, has_user=True)
        await base.connect()
        assert _trust(fake) == [
            ("direct", protocol.PLACEHOLDER_USER_ID),
            ("direct", "987654321098765432"),
        ]
        assert saved["user_id"] == "987654321098765432" and saved["paired"] is True
        assert base.status is not None

    _run(scenario())


def test_pairing_not_confirmed():
    """The prompt timed out: the base's error-11 receipt ends the wait."""
    async def scenario():
        fake = FakeBase(confirm=False)
        base, saved = _make(fake, has_user=False)
        try:
            await asyncio.wait_for(base.connect(pair=True), 5)
        except device_module.PairingNotConfirmed:
            pass
        else:
            raise AssertionError("expected PairingNotConfirmed")
        assert not base.connected and not fake.client.connected and not base.paired
        # The generated ID is kept, so the next attempt pairs with the same one.
        assert saved["paired"] is False and len(saved["user_id"]) == 18

    _run(scenario())


def test_closing_the_dialog_drops_the_link():
    """Cancelling a pairing connect (the setup dialog was closed) disconnects."""
    async def scenario():
        device_module._CONFIRM_TIMEOUT = 30
        fake = FakeBase(confirm=False)
        base, _ = _make(fake, has_user=False)
        task = asyncio.ensure_future(base.connect(pair=True))
        await asyncio.sleep(0.05)  # waiting for OK by now
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert not base.connected and not fake.client.connected

    _run(scenario())


def test_model_specific_status_request_fallback():
    async def scenario():
        device_module._STATUS_TIMEOUT = 0.2
        fake = FakeBase(answer_status="WT04:status:request")
        base, _ = _make(fake, model="WT04")
        await base.connect(pair=True)
        types_sent = [m["cmdType"] for m in fake.received]
        assert types_sent[-2:] == ["device:status:request", "WT04:status:request"]
        assert base.status is not None

    _run(scenario())


def test_only_decoded_messages_count_as_activity():
    async def scenario():
        fake = FakeBase()
        base, _ = _make(fake, has_user=False)
        await base.connect(pair=True)
        payload = protocol.pack_envelope(b'{"cmdType": "test"}')
        (good,) = protocol.build_frames(payload, 0, 200)
        (corrupt,) = protocol.build_frames(payload[:-1], 1, 200)
        encrypted = bytes([protocol.FRAME_TYPE_CUSTOM_DATA, protocol.FC_ENCRYPTED, 2, 1, 0])

        base.last_message_monotonic = 0.0
        fake.client.notify(corrupt)
        fake.client.notify(encrypted)
        assert base.last_message_monotonic == 0.0
        fake.client.notify(good)
        assert base.last_message_monotonic > 0.0

    _run(scenario())


def test_command_fields():
    async def scenario():
        fake = FakeBase()
        base, _ = _make(fake, has_user=False, model="WT05", temperature_unit="C")
        await base.connect(pair=True)
        trust = fake.received[0]
        assert trust["deviceId"] == "AABBCCDDEEFF"
        assert trust["deviceType"] == "WT05"
        assert trust["protocol"] == "BT"
        assert trust["cmdData"]["temperatureUnit"] == "C"
        assert [m["cmdSeqNo"] for m in fake.received] == list(range(1, len(fake.received) + 1))

    _run(scenario())


OWNER = "111111111111111111"


async def _connected(fake: FakeBase, **kwargs):
    base, _ = _make(fake, has_user=True, user_id=OWNER, paired=True, **kwargs)
    await base.connect()
    return base


def test_cooking_mode_cook_id_and_starting_client():
    async def scenario():
        fake = FakeBase(owner=OWNER)
        fake.probes[0]["cookingMode"] = "smart"
        base = await _connected(fake)
        probe = base.status.probes[1]
        assert probe.cooking_mode == "smart"
        assert probe.cook_id == "aa11bb22cc33dd44ee55ff6600778899"
        assert probe.start_client == "android"
        # The probe in the charger reports none of them.
        idle = base.status.probes[2]
        assert (idle.cooking_mode, idle.cook_id, idle.start_client) == (None, None, None)

    _run(scenario())


def test_base_that_leaves_out_the_cook_id():
    async def scenario():
        fake = FakeBase(owner=OWNER)
        fake.probes[0]["cookingMode"] = "manual"
        del fake.probes[0]["cookUuid"]
        base = await _connected(fake)
        probe = base.status.probes[1]
        assert probe.cook_id is None
        assert probe.cooking_mode == "manual"

    _run(scenario())


SERIALS = [f"WTG000123456{n}" for n in (7, 8, 9)] + ["WTG0001234570"]
COOK_ID = "aa11bb22cc33dd44ee55ff6600778899"


def test_logged_messages_mask_ids(caplog):
    """Including the owner's account ID, which the base names when it refuses."""
    owner = "987654321098765432"

    async def scenario():
        fake = FakeBase(owner=owner, app_owner=True)
        base, _ = _make(fake, has_user=True)
        await base.connect()
        return base

    with caplog.at_level(logging.DEBUG, logger="typhur_ble"):
        base = _run(scenario())
    for secret in [owner, COOK_ID, "AABBCCDDEEFF", *SERIALS]:
        assert secret not in caplog.text
    # Every message is still there, in both directions.
    assert "BT:apply:trust" in caplog.text and "WT04:status:report" in caplog.text
    assert base.mask(COOK_ID) in caplog.text
    # Masking is only for the log: the readings keep the real IDs.
    assert base.status.probes[1].cook_id == COOK_ID


def test_variants_of_id_fields_are_masked():
    base, _ = _make(FakeBase())
    masked = base.mask(
        {
            "lastCookUuid": "ef" * 16,
            "ownerUserId": "222222222222222",
            "cmdId": "1a" * 16,
            "cmdData": {"cmdId": "3b" * 16},
        }
    )
    assert masked["lastCookUuid"].startswith("<cook:")
    assert masked["ownerUserId"].startswith("<account:")
    # Command IDs tie receipts to commands in a log.
    assert (masked["cmdId"], masked["cmdData"]["cmdId"]) == ("1a" * 16, "3b" * 16)


def test_address_is_masked_in_bluez_paths():
    base, _ = _make(FakeBase())
    path = "dev_" + base.address.replace(":", "_")
    masked = base.mask(f"device '{path}' not found")
    assert masked == f"device 'dev_{base.mask(base.address)}' not found"


def test_same_id_same_mask():
    async def scenario():
        fake = FakeBase(owner=OWNER)
        first, second = await _connected(fake), await _connected(FakeBase(owner=OWNER))
        other = "00" * 16
        assert first.mask(COOK_ID) == second.mask(COOK_ID) != COOK_ID
        assert first.mask({"cookUuid": other}) != first.mask({"cookUuid": COOK_ID})
        assert first.mask({"cookUuid": COOK_ID})["cookUuid"] == first.mask(COOK_ID)
        # Some firmware sends cmdData as a JSON string.
        packed = first.mask({"cmdData": json.dumps({"deviceSn": "WTG9999999999"})})
        assert "WTG9999999999" not in packed["cmdData"]

    _run(scenario())


def test_undecodable_data_is_not_dumped_to_the_log(caplog):
    """Bytes that can't be decoded can't be masked either."""
    secret = b'{"deviceSn":"WTG0001234567"'

    async def scenario():
        fake = FakeBase(owner=OWNER)
        await _connected(fake)
        payload = protocol.pack_envelope(secret)
        for frame in (
            protocol.build_frames(payload[:-1], 100, 200)[0],  # bad envelope
            protocol.build_frames(payload, 101, 200)[0],  # not JSON
            bytes([0x49, 0, 102, len(secret)]) + secret,  # not custom data
            bytes([protocol.FRAME_TYPE_CUSTOM_DATA, protocol.FC_ENCRYPTED, 103, len(secret)])
            + secret,
        ):
            fake.client.notify(frame)

    with caplog.at_level(logging.DEBUG, logger="typhur_ble"):
        _run(scenario())
    assert secret[2:10].hex(" ") not in caplog.text
    assert b"WTG0001".hex(" ") not in caplog.text
    for line in ("undecodable payload", "ignoring BluFi frame", "bad frame"):
        assert line in caplog.text


def test_error_messages_mask_ids(caplog):
    cook_id = "0123456789abcdef0123456789abcdef"

    class Refusing(FakeBase):
        def respond(self, command):
            receipt = self.receipt(command, False, 5)
            receipt["cmdData"]["errorReason"] = f"account 222222222222222222 busy with {cook_id}"
            receipt["cmdData"]["cookUuid"] = cook_id
            self.send(receipt)

    async def scenario():
        base, _ = _make(Refusing(), has_user=False)
        try:
            await base.connect(pair=True)
        except device_module.TrustRefused as err:
            return str(err)
        raise AssertionError("expected TrustRefused")

    with caplog.at_level(logging.DEBUG, logger="typhur_ble"):
        message = _run(scenario())
    for text in (message, caplog.text):
        assert "222222222222222222" not in text and cook_id not in text
    assert "busy with" in message
