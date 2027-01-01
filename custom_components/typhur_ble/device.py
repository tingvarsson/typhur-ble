"""BLE connection handling for a Typhur base station."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping
import contextlib
from dataclasses import dataclass
import json
import logging
import secrets
import time
from types import MappingProxyType
from typing import Any
import uuid

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from .mask import Masker
from .protocol import (
    ACTIVE_COOKING_STATES,
    CMD_APPLY_TRUST,
    CMD_PAIR_RESULT,
    CMD_RECEIPT,
    CMD_STATUS_REQUEST,
    COOK_BEGIN_RESTING,
    COOK_FINISH,
    COOK_STOP,
    COOKING_ACTION_SUFFIX,
    COOKING_MODES,
    DEFAULT_COOKING_MODE,
    ERROR_CONFIRM_ON_BASE,
    FINISH_MODELS,
    FRAME_TYPE_CUSTOM_DATA,
    MAX_TARGET,
    MIN_TARGET,
    MODE_DIRECT,
    MODE_PAIR,
    NOTIFY_CHAR_UUID,
    PLACEHOLDER_USER_ID,
    PROBE_SEARCH_SUFFIX,
    SETTING_MODIFY_SUFFIX,
    SETTINGS,
    START_CLIENT,
    WRITE_CHAR_UUID,
    Advertisement,
    BaseStatus,
    FrameAssembler,
    ProbeStatus,
    ProtocolError,
    Receipt,
    action_data,
    build_command,
    build_frames,
    cmd_ids_match,
    decode_message,
    device_id_from_address,
    encode_command,
    is_status_report,
    parse_receipt,
    parse_status,
    start_data,
    target_data,
    trust_data,
)

_LOGGER = logging.getLogger(__name__)

# Seconds to wait for a receipt to a command.
_RECEIPT_TIMEOUT = 10.0
# Seconds to wait for someone to tap OK on the base. The base shows the
# pairing prompt for about 29 seconds; the app waits 35.
_CONFIRM_TIMEOUT = 35.0
# Seconds to wait for the first status report after asking for one.
_STATUS_TIMEOUT = 10.0
# Seconds for a cook or settings command, from sending it to seeing the change.
_COMMAND_TIMEOUT = 10.0
# Ask for a status report if the change hasn't shown up after this long.
_REPORT_WAIT = 2.0
# The report that shows a change can overtake the receipt; wait this long for it,
# since it may still be a refusal.
_LATE_RECEIPT_WAIT = 2.0
# A cancelled or timed-out caller gives a write this long to finish, then drops
# the link: a message that stops halfway would garble the next one.
_HUNG_WRITE_WAIT = 2.0
# Don't wait longer than this for such a link to close.
_DROP_TIMEOUT = 5.0
# After this long without a report, a remembered cook ID can't be trusted: the
# cook may have been replaced by another.
_MAX_REPORT_GAP = 180.0
# Pause between writing fragments of one message.
_FRAGMENT_DELAY = 0.05
# Used when the link doesn't report its MTU: the BLE minimum of 23, minus 3.
_DEFAULT_MAX_FRAME = 20
# The app negotiates an MTU of 251; larger frames gain nothing.
_MAX_FRAME = 247
# The app blocks some commands on old WT03 base firmware; we send them anyway and
# say this if nothing changes.
_FIRMWARE_HINT = "; a firmware update of the base station may help"
# Bytes of undecodable data to log: enough for the frame or envelope header,
# too few to hold an ID, which couldn't be masked there.
_LOGGED_BYTES = 6


class PairingRequired(BleakError):
    """The base must be paired, and this connection wasn't allowed to pair."""


class PairingNotConfirmed(BleakError):
    """Nobody tapped OK on the base's pairing prompt in time."""


class TrustRefused(BleakError):
    """The base refused to start a session."""


class CommandError(Exception):
    """A command to the base failed.

    error_code and reason are what the base's receipt said, if it refused.
    """

    def __init__(
        self, message: str, *, error_code: int | None = None, reason: str | None = None
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.reason = reason


class ProbeNotReady(CommandError):
    """The probe can't take a command, for instance while it is charging."""


class TargetNotAccepted(CommandError):
    """The target temperature is out of range or the base refused it."""


class NoTargetChosen(CommandError):
    """There is no target for the next cook yet."""


class ModeFixed(CommandError):
    """The mode of a running cook can't be changed."""


class CookStateUnknown(CommandError):
    """The base doesn't say whether the probe has a cook."""


class CookAlreadyActive(CommandError):
    """The probe already has a cook."""


class NotCooking(CommandError):
    """The probe has no cook."""


class NotInRemove(CommandError):
    """The base isn't asking for the food to be taken off the heat."""


class CookIdUnknown(CommandError):
    """The cook can only be controlled from the base station."""


class CookDetailsUnknown(CommandError):
    """The base leaves out what the command needs; use the base station."""


class SettingNotReported(CommandError):
    """The base doesn't have this setting, or doesn't say so."""


class CommandRefused(CommandError):
    """The base refused for another reason."""


class NoEffect(CommandError):
    """The base answered "success", but its status didn't change."""


class OtherTarget(NoEffect):
    """The cook runs, but the base set another target (in degrees F) for it."""

    def __init__(self, message: str, target: float) -> None:
        super().__init__(message)
        self.target = target


class NoAnswer(CommandError):
    """Neither a receipt nor the change arrived in time."""


class ConnectionLost(CommandError):
    """There is no connection, so the outcome is unknown."""


_COOK_REFUSALS: dict[int, type[CommandError]] = {
    2: TargetNotAccepted,
    3: ProbeNotReady,
    4: NotCooking,
}
# 8 is "probe is cooking and cannot do that", which only explains a refused start.
_START_REFUSALS = {**_COOK_REFUSALS, 8: CookAlreadyActive}


@dataclass(slots=True)
class SentCommand:
    """A command as it was sent, and the base's reply to it."""

    message: dict[str, Any]
    receipt: Receipt | None = None


@dataclass(slots=True)
class NextCook:
    """What was chosen for a probe's next cook. The target is in degrees F."""

    target: float | None = None
    mode: str = DEFAULT_COOKING_MODE


@dataclass(slots=True)
class _OwnCook:
    """A cook started here, kept in case the base doesn't report its ID."""

    cook_id: str
    mode: str
    elapsed: int | None
    seen: float

    def still_on(self, probe: ProbeStatus | None) -> bool:
        """False unless this report can only be about the same cook.

        A probe or state that is missing doesn't end a cook, but another
        could start unnoticed, so the ID is dropped then too.
        """
        return (
            probe is not None
            and probe.cooking_state in ACTIVE_COOKING_STATES
            and probe.cook_id in (None, self.cook_id)
            and probe.cooking_mode in (None, self.mode)
            and probe.start_client in (None, START_CLIENT)
            # The elapsed time of one cook never goes backwards.
            and not (
                probe.elapsed_seconds is not None
                and self.elapsed is not None
                and probe.elapsed_seconds < self.elapsed
            )
            and time.monotonic() - self.seen <= _MAX_REPORT_GAP
        )


def _target_tenths(target_temperature: float) -> int:
    """A target in degrees F as the base takes it, if it is in range.

    In whole degrees: a WT03 drops the fraction, so 132.8 (56 C) became 132.
    """
    if not MIN_TARGET <= target_temperature <= MAX_TARGET:
        raise TargetNotAccepted(f"the target must be {MIN_TARGET}\u2013{MAX_TARGET} \u00b0F")
    return round(target_temperature) * 10


def _has_target(probe: ProbeStatus, tenths: int) -> bool:
    target = probe.target_temperature
    return target is not None and round(target * 10) == tenths


def _near_target(probe: ProbeStatus, tenths: int) -> bool:
    """Less than a degree F off, as a base that rounds would show it."""
    target = probe.target_temperature
    return target is not None and abs(round(target * 10) - tenths) < 10


# What a cook command is made of: its cmdData (None if there is nothing to send),
# and a test of whether a probe's status shows that it took effect.
_Plan = tuple[dict[str, Any] | None, Callable[[ProbeStatus], bool]]


def new_user_id() -> str:
    """A random 18-digit ID, shaped like a Typhur account ID, to pair with."""
    return str(secrets.randbelow(9 * 10**17) + 10**17)


def _head(data: bytes) -> str:
    return f"{len(data)} bytes starting {data[:_LOGGED_BYTES].hex(' ')}"


class TyphurBase:
    """A connection to one Typhur base and its latest readings."""

    def __init__(
        self,
        address: str,
        name: str,
        *,
        user_id: str | None = None,
        paired: bool = False,
        model: str | None = None,
        temperature_unit: str = "F",
    ) -> None:
        self.address = address
        self.name = name
        # The ID the base knows us by. Either generated here and confirmed by
        # pairing, or the Typhur account ID of a base set up in the app.
        self.user_id = user_id
        self.paired = paired
        self.model = model
        self.temperature_unit = temperature_unit
        self._on_save: Callable[[dict[str, Any]], None] | None = None

        self.status: BaseStatus | None = None
        # The latest option of each setting the base has named, None if unknown.
        self.settings: dict[str, str | None] = {}
        self.advertisement: Advertisement | None = None
        self.last_message_monotonic: float | None = None
        self.last_status_monotonic: float | None = None
        self.last_receipt: Receipt | None = None
        self.last_unknown_message: dict[str, Any] | None = None
        # The last cook and settings commands, by cmdType suffix, for diagnostics.
        self.last_commands: dict[str, SentCommand] = {}
        self.trusted: bool | None = None

        self._ble_device: BLEDevice | None = None
        self._client: BleakClient | None = None
        self._connect_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._assembler = FrameAssembler()
        self._sequence = 0
        self._cmd_seq_no = 0
        self._pending: dict[str, asyncio.Queue[Any]] = {}
        self._status_event = asyncio.Event()
        # Cook and settings commands run one at a time; this gets the reports meanwhile.
        self._command_lock = asyncio.Lock()
        self._command_events: asyncio.Queue[Receipt | BaseStatus | None] | None = None
        self._own_cooks: dict[int, _OwnCook] = {}
        self._next_cooks: dict[int, NextCook] = {}
        # The last target asked for on each probe, before the base rounded it.
        self._asked_targets: dict[int, float | None] = {}
        self._listeners: list[Callable[[], None]] = []
        self._masker = Masker()
        self._masker.learn("address", address)
        self._masker.learn("device", device_id_from_address(address))
        if user_id:
            self._masker.learn("account", user_id)

    def mask(self, value: Any) -> Any:
        """A copy of a message or text that is safe to log or share."""
        return self._masker.mask(value)

    def _masked_json(self, message: dict[str, Any]) -> str:
        return json.dumps(self.mask(message), separators=(",", ":"))

    # -- state / listeners -------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    @property
    def busy(self) -> bool:
        """True while a connection is being set up."""
        return self._connect_lock.locked()

    def set_save_callback(self, on_save: Callable[[dict[str, Any]], None] | None) -> None:
        """Persist what the base teaches us (user_id, paired, model)."""
        self._on_save = on_save

    def set_ble_device(self, ble_device: BLEDevice) -> None:
        self._ble_device = ble_device

    def set_advertisement(self, advertisement: Advertisement | None) -> None:
        if advertisement is None:
            return
        self.advertisement = advertisement
        if advertisement.serial:
            self._masker.learn("serial", advertisement.serial)
        if advertisement.model and not self.model:
            self.model = advertisement.model
            self._save(model=advertisement.model)

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Register a callback for state changes; returns an unsubscribe function."""
        self._listeners.append(listener)

        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    def _notify_listeners(self) -> None:
        for listener in list(self._listeners):
            listener()

    def _save(self, **values: Any) -> None:
        if self._on_save is not None:
            self._on_save(values)

    # -- connection --------------------------------------------------------

    async def connect(self, *, pair: bool = False) -> None:
        """Connect, start a trusted session, and ask for the first status report.

        pair: allow pairing, which needs someone at the base to tap OK.
        Without it, a base that needs pairing raises PairingRequired.
        """
        async with self._connect_lock:
            if self.connected:
                return
            if self._ble_device is None:
                raise BleakError(f"{self.address} has not been seen by any Bluetooth adapter")

            _LOGGER.debug("%s: connecting", self.address)
            client = await establish_connection(
                BleakClientWithServiceCache,
                self._ble_device,
                self.name,
                disconnected_callback=self._handle_disconnect,
                ble_device_callback=lambda: self._ble_device,
                max_attempts=3,
            )
            self._assembler.reset()
            self._sequence = 0
            self._status_event.clear()
            # Readings from an earlier connection aren't current any more.
            self.status = None
            self.last_status_monotonic = None
            # A cook may have been replaced while we weren't watching.
            self._own_cooks.clear()
            self.last_message_monotonic = time.monotonic()
            self._client = client
            try:
                await self._acquire_mtu(client)
                await client.start_notify(NOTIFY_CHAR_UUID, self._handle_notification)
                await self._start_session(pair)
                if not await self.request_status():
                    _LOGGER.warning(
                        "%s: connected, but the base sent no status report", self.address
                    )
            except BaseException:  # cancellation too: never leave the link open
                self._client = None
                self._cancel_pending()
                await self._disconnect_client(client)
                raise
            _LOGGER.info("%s: connected", self.address)
            self._notify_listeners()

    async def _acquire_mtu(self, client: BleakClient) -> None:
        """Learn the negotiated MTU so messages go out in as few frames as possible.

        On BlueZ, bleak reports the 23-byte default until its private
        _acquire_mtu() is called; ESPHome proxies report the real value
        already. Failing here only means smaller frames.
        """
        backend = getattr(client, "_backend", None)
        acquire = getattr(backend, "_acquire_mtu", None)
        if acquire is None:  # only the BlueZ backend has it
            return
        try:
            await acquire()
        except Exception as err:  # noqa: BLE001 - best effort
            _LOGGER.debug("%s: couldn't read the MTU: %r", self.address, err)
        _LOGGER.debug("%s: MTU %s", self.address, getattr(client, "mtu_size", None))

    async def _start_session(self, pair: bool) -> None:
        """Send BT:apply:trust the way the official app does.

        The app uses mode "direct" for a base already in the user's device
        list and mode "pair" to add a new one. In pair mode the base answers
        with error 10, shows "<name> would like to pair with your device", and
        sends a second receipt once someone taps OK. A base refuses direct
        sessions (error 11) until it has been paired.

        A base set up in the Typhur app names its owner's account ID when it
        refuses a direct session; ha-typhur-sync-gold-ble found that a direct
        session with that ID works, so that is tried before pairing.
        """
        unpaired = self.advertisement is not None and not self.advertisement.has_user
        if self.paired or not unpaired:
            if await self._try_direct(self.user_id or PLACEHOLDER_USER_ID):
                return
        if not pair:
            self.trusted = False
            raise PairingRequired("the base needs to be paired with Home Assistant")
        await self._pair()

    async def _try_direct(self, user_id: str) -> bool:
        for attempt in range(2):
            receipt = await self._trust(user_id, MODE_DIRECT)
            if receipt is None:
                # Some firmware may not answer at all; carry on and see
                # whether readings arrive.
                _LOGGER.debug("%s: no reply to %s", self.address, CMD_APPLY_TRUST)
                self.trusted = None
                return True
            if receipt.success:
                self._trusted(user_id)
                return True
            _LOGGER.debug(
                "%s: direct session refused (%s)", self.address, self.mask(receipt.error_text)
            )
            if attempt == 0 and receipt.user_id and receipt.user_id != user_id:
                user_id = receipt.user_id
                continue
            return False
        return False

    async def _pair(self) -> None:
        if not self.user_id or self.user_id == PLACEHOLDER_USER_ID:
            self.user_id = new_user_id()
            self._masker.learn("account", self.user_id)
            self._save(user_id=self.user_id, paired=False)
        _LOGGER.info("%s: asking the base to pair with Home Assistant", self.address)
        cmd_id, queue = await self._send_tracked(
            CMD_APPLY_TRUST, trust_data(self.user_id, self.temperature_unit, MODE_PAIR)
        )
        try:
            receipt = await self._next_receipt(queue, _RECEIPT_TIMEOUT)
            if receipt is not None and receipt.error_code == ERROR_CONFIRM_ON_BASE:
                # The base's Bluetooth symbol blinks quickly while it waits.
                _LOGGER.info("%s: waiting for OK to be tapped on the base", self.address)
                receipt = await self._next_receipt(queue, _CONFIRM_TIMEOUT)
                # When the prompt times out the base sends a failure (error 11).
                if receipt is None or not receipt.success:
                    self.trusted = False
                    raise PairingNotConfirmed("OK wasn't tapped on the base in time")
        finally:
            self._pending.pop(cmd_id, None)

        if receipt is None:
            self.trusted = None
            raise TrustRefused("the base didn't answer the pairing request")
        if not receipt.success:
            self.trusted = False
            raise TrustRefused(f"the base refused to pair ({self.mask(receipt.error_text)})")
        _LOGGER.info("%s: paired with Home Assistant", self.address)
        self._trusted(self.user_id)
        # The app tells the base the pairing is complete once the base is
        # registered with Typhur's servers; there is no server here.
        await self._send(CMD_PAIR_RESULT, {"result": "success"})

    def _trusted(self, user_id: str) -> None:
        self.trusted = True
        changes: dict[str, Any] = {}
        if user_id != PLACEHOLDER_USER_ID and user_id != self.user_id:
            self.user_id = user_id
            changes["user_id"] = user_id
        if not self.paired:
            self.paired = True
            changes["paired"] = True
            if self.user_id and "user_id" not in changes:
                changes["user_id"] = self.user_id
        if changes:
            self._save(**changes)

    async def _trust(self, user_id: str, mode: str) -> Receipt | None:
        cmd_id, queue = await self._send_tracked(
            CMD_APPLY_TRUST, trust_data(user_id, self.temperature_unit, mode)
        )
        try:
            return await self._next_receipt(queue, _RECEIPT_TIMEOUT)
        finally:
            self._pending.pop(cmd_id, None)

    async def request_status(self) -> bool:
        """Ask for a status report; returns True once one arrives.

        The app sends device:status:request; ha-typhur-sync-gold-ble found
        <MODEL>:status:request works too, so that is tried second.
        """
        cmd_types = [CMD_STATUS_REQUEST]
        if self.model:
            cmd_types.append(f"{self.model}:status:request")
        for cmd_type in cmd_types:
            self._status_event.clear()
            await self._send(cmd_type, {})
            try:
                await asyncio.wait_for(self._status_event.wait(), _STATUS_TIMEOUT)
            except TimeoutError:
                _LOGGER.debug("%s: no status report after %s", self.address, cmd_type)
                continue
            return True
        return False

    async def reconnect_probe(self, color: str) -> None:
        """Ask the base to re-scan for and reconnect to a probe (<MODEL>:probe:search)."""
        if not self.model:
            raise BleakError("the base's model isn't known yet")
        if not self.connected:
            await self.connect()
        await self._send(f"{self.model}{PROBE_SEARCH_SUFFIX}", {"probeColor": color})

    # -- the next cook -----------------------------------------------------

    def next_cook(self, slot: int) -> NextCook:
        return self._next_cooks.setdefault(slot, NextCook())

    def _reported(self, slot: int) -> ProbeStatus | None:
        """The probe as the latest report has it."""
        return self.status.probes.get(slot) if self.status else None

    def _running(self, slot: int) -> ProbeStatus | None:
        """The probe's status if it has a cook."""
        probe = self._reported(slot)
        return probe if probe and probe.cooking_state in ACTIVE_COOKING_STATES else None

    def shown_target(self, slot: int) -> float | None:
        """The running cook's target, otherwise the next cook's. Degrees F.

        The base keeps whole degrees. While it has what it made of a target
        asked for here, this is the target as asked for.
        """
        target = self.next_cook(slot).target
        if probe := self._running(slot):
            for asked in (self._asked_targets.get(slot), target):
                if asked is not None and _has_target(probe, round(asked) * 10):
                    target = asked
                    break
            else:
                target = probe.target_temperature
        # No noise from converting units, so that 55.1 C stays 55.1 C.
        return None if target is None else round(target, 2)

    def shown_mode(self, slot: int) -> str | None:
        """The running cook's mode, otherwise the next cook's."""
        probe = self._running(slot)
        return probe.cooking_mode if probe else self.next_cook(slot).mode

    def _check_idle(self, slot: int) -> None:
        """A choice for the next cook mustn't look like a change to this one."""
        probe = self._reported(slot)
        if probe and not probe.is_idle:
            raise CookStateUnknown(
                f"the base doesn't say whether probe {slot} has a cook "
                f"(it is {probe.cooking_state or 'in an unknown state'})"
            )

    async def set_target(self, slot: int, target_temperature: float) -> None:
        """Change the running cook's target, otherwise choose the next cook's."""
        if self._running(slot):
            await self.change_target(slot, target_temperature)
        else:
            self._check_idle(slot)
            _target_tenths(target_temperature)  # raises if it is out of range
            self.next_cook(slot).target = target_temperature
        self._notify_listeners()

    def set_mode(self, slot: int, mode: str) -> None:
        """Choose the next cook's mode. A running cook keeps its own."""
        if self._running(slot):
            if mode != self.shown_mode(slot):
                raise ModeFixed(f"the mode of the cook on probe {slot} can't be changed")
            return
        self._check_idle(slot)
        self.next_cook(slot).mode = mode
        self._notify_listeners()

    async def start_next_cook(self, slot: int) -> None:
        """Start a cook with the chosen target and mode."""
        chosen = self.next_cook(slot)
        if self._running(slot):
            raise CookAlreadyActive(f"probe {slot} already has a cook")
        if chosen.target is None:
            raise NoTargetChosen(f"no target has been chosen for probe {slot}")
        await self.start_cook(slot, chosen.mode, chosen.target)

    @contextlib.contextmanager
    def _asking_for(self, slot: int, target_temperature: float) -> Iterator[None]:
        """Remember the target as it was asked for, unless the command fails."""
        before = self._asked_targets.get(slot)
        self._asked_targets[slot] = target_temperature
        try:
            yield
        except BaseException:
            self._asked_targets[slot] = before
            raise

    # -- cooking -----------------------------------------------------------

    async def start_cook(self, slot: int, mode: str, target_temperature: float) -> None:
        """Start a "smart" or "manual" cook on a probe. The target is in degrees F.

        Returns once the status shows the cook; raises CommandError otherwise.
        """
        if mode not in COOKING_MODES:
            raise ValueError(f"unknown cooking mode {mode!r}")
        tenths = _target_tenths(target_temperature)
        cook_id = uuid.uuid4().hex

        def plan(probe: ProbeStatus) -> _Plan:
            if probe.cooking_state in ACTIVE_COOKING_STATES:
                raise CookAlreadyActive(f"probe {slot} already has a cook")
            self._own_cooks.pop(slot, None)

            def started(now: ProbeStatus) -> bool:
                return (
                    now.cooking_state in ACTIVE_COOKING_STATES
                    and now.cooking_mode == mode
                    and _has_target(now, tenths)
                )

            return start_data(probe.color, mode, cook_id, tenths), started

        def remember(probe: ProbeStatus) -> None:
            own = _OwnCook(cook_id, mode, probe.elapsed_seconds, time.monotonic())
            # Another cook with the same target must not be given our ID.
            if own.still_on(probe):
                self._own_cooks[slot] = own
                self._follow_cooks()

        try:
            with self._asking_for(slot, target_temperature):
                probe = await self._cook_command(slot, plan, refusals=_START_REFUSALS)
        except NoEffect:
            probe = self._reported(slot)
            if not (
                probe is not None
                and probe.cooking_state in ACTIVE_COOKING_STATES
                and probe.cooking_mode == mode
                and probe.cook_id in (None, cook_id)
                and probe.start_client in (None, START_CLIENT)
                and _near_target(probe, tenths)
            ):
                raise
            # It is our cook all the same, and has to be stoppable.
            remember(probe)
            raise self._other_target(slot, probe) from None
        remember(probe)

    async def change_target(self, slot: int, target_temperature: float) -> bool:
        """Change the target of a probe's cook, wherever it was started. Degrees F.

        It stays the same cook. Returns once the status shows the new target;
        raises CommandError otherwise. False if nothing was sent, because the cook
        already has that target.
        """
        tenths = _target_tenths(target_temperature)
        same_cook: Callable[[ProbeStatus], bool] | None = None
        sent = False

        def plan(probe: ProbeStatus) -> _Plan:
            nonlocal same_cook, sent
            if probe.cooking_state not in ACTIVE_COOKING_STATES:
                state = probe.cooking_state or "in an unknown state"
                raise NotCooking(f"probe {slot} has no active cook (it is {state})")
            cook_id = self._cook_id(slot, probe)
            own = self._own_cook(slot, probe)
            mode = probe.cooking_mode or (own and own.mode)
            client = probe.start_client or (own and START_CLIENT)
            if not mode or not client:
                raise CookDetailsUnknown(
                    "the base doesn't report the mode or starting client of the "
                    f"cook on probe {slot}; use the base station"
                )

            def same_cook(now: ProbeStatus) -> bool:
                return (
                    now.cooking_state in ACTIVE_COOKING_STATES
                    and now.cook_id in (None, cook_id)
                    and now.cooking_mode in (None, mode)
                )

            def changed(now: ProbeStatus) -> bool:
                # The new target on another cook confirms nothing.
                return same_cook(now) and _has_target(now, tenths)

            # Any report would seem to confirm a target the cook already has,
            # so nothing is sent for one.
            data = None
            if not _has_target(probe, tenths):
                data = target_data(probe.color, mode, cook_id, client, tenths)
                sent = True
            return data, changed

        try:
            with self._asking_for(slot, target_temperature):
                await self._cook_command(slot, plan)
        except NoEffect:
            probe = self._reported(slot)
            if probe is None or not (same_cook(probe) and _near_target(probe, tenths)):
                raise
            raise self._other_target(slot, probe) from None
        return sent

    async def begin_resting(self, slot: int) -> None:
        """Tell a cook in "remove" that the food is off the heat.

        Returns once the status shows "resting"; raises CommandError otherwise.
        """

        def plan(probe: ProbeStatus) -> _Plan:
            if probe.is_idle:
                raise NotCooking(f"probe {slot} has no cook (it is {probe.cooking_state})")
            if probe.cooking_state != "remove":
                raise NotInRemove(
                    f"probe {slot} isn't waiting to be taken off the heat "
                    f"(it is {probe.cooking_state})"
                )
            data = action_data(COOK_BEGIN_RESTING, probe.color, self._cook_id(slot, probe))
            return data, lambda now: now.cooking_state == "resting"

        await self._cook_command(slot, plan, hint=_FIRMWARE_HINT)

    async def stop_cook(self, slot: int) -> None:
        """Stop the cook on a probe, wherever it was started.

        Returns once the status shows that it ended; raises CommandError otherwise.
        """

        def plan(probe: ProbeStatus) -> _Plan:
            if probe.is_idle:
                raise NotCooking(f"probe {slot} has no cook (it is {probe.cooking_state})")
            action = COOK_STOP
            if probe.cooking_state == "ready" and self.model in FINISH_MODELS:
                action = COOK_FINISH
            data = action_data(action, probe.color, self._cook_id(slot, probe))
            return data, lambda now: now.is_idle

        await self._cook_command(slot, plan, hint=_FIRMWARE_HINT)

    def _other_target(self, slot: int, probe: ProbeStatus) -> OtherTarget:
        fahrenheit = probe.target_temperature
        return OtherTarget(
            f"the cook on probe {slot} is running, but its target is "
            f"{fahrenheit:.1f} \u00b0F ({(fahrenheit - 32) / 1.8:.1f} \u00b0C), "
            "not the one asked for",
            fahrenheit,
        )

    def _cook_id(self, slot: int, probe: ProbeStatus) -> str:
        """The ID of the probe's cook: reported, or remembered. Never invented."""
        if probe.cook_id:
            return probe.cook_id
        own = self._own_cook(slot, probe)
        if own is not None:
            return own.cook_id
        raise CookIdUnknown(
            f"the base doesn't report the ID of the cook on probe {slot}; "
            "use the base station"
        )

    def _own_cook(self, slot: int, probe: ProbeStatus) -> _OwnCook | None:
        """The remembered cook, if this report can only be about it."""
        own = self._own_cooks.get(slot)
        return own if own is not None and own.still_on(probe) else None

    def _follow_cooks(self) -> None:
        """Forget remembered cooks that the latest report may not be about."""
        for slot, own in list(self._own_cooks.items()):
            probe = self._reported(slot)
            if not own.still_on(probe):
                del self._own_cooks[slot]
                continue
            own.seen = time.monotonic()
            if probe.elapsed_seconds is not None:
                own.elapsed = probe.elapsed_seconds

    async def _cook_command(
        self,
        slot: int,
        plan: Callable[[ProbeStatus], _Plan],
        *,
        refusals: Mapping[int, type[CommandError]] = _COOK_REFUSALS,
        hint: str = "",
    ) -> ProbeStatus:
        """Send one cook command and wait until the status shows its effect.

        plan gets the probe's latest status, checks the rules and says what to
        send. It runs after any earlier command has finished. The command is
        sent once. Returns the status that showed the effect.
        """
        async with self._command_lock:
            if not self.connected:
                raise ConnectionLost("not connected to the base station")
            probe = self._reported(slot)
            if probe is None or probe.color is None or not self.model:
                raise ProbeNotReady(f"the base hasn't reported probe {slot}")
            data, confirmed = plan(probe)
            if data is None:
                return probe
            status = await self._send_confirmed(
                COOKING_ACTION_SUFFIX,
                data,
                lambda event: isinstance(event, BaseStatus)
                and (now := event.probes.get(slot)) is not None
                and confirmed(now),
                refusals=refusals,
                hint=hint,
            )
            return status.probes[slot]

    # -- settings ----------------------------------------------------------

    async def change_setting(self, key: str, option: str) -> bool:
        """Change one of the SETTINGS. Raises CommandError if it fails.

        True once the base has shown the change. A WT03 leaves most settings out
        of its status reports, and names them only when a session starts. For
        those its "success" has to do, and this returns False.
        """
        setting = SETTINGS[key]
        value = setting.options[option]
        async with self._command_lock:
            if not self.connected:
                raise ConnectionLost("not connected to the base station")
            if key not in self.settings or not self.model:
                raise SettingNotReported(f"the base station doesn't report {key}")
            in_reports = self.status is not None and key in self.status.settings

            def confirmed(event: Receipt | BaseStatus) -> bool:
                if in_reports and isinstance(event, Receipt):
                    return False
                if key in event.settings:
                    return event.settings[key] == option
                return isinstance(event, Receipt)

            event = await self._send_confirmed(
                SETTING_MODIFY_SUFFIX, {setting.field: value}, confirmed
            )
            if key in event.settings:
                return True
            self.settings[key] = option
        self._notify_listeners()
        return False

    # -- commands that are checked -----------------------------------------

    async def _send_confirmed(
        self,
        cmd_suffix: str,
        data: dict[str, Any],
        confirmed: Callable[[Receipt | BaseStatus], bool],
        *,
        refusals: Mapping[int, type[CommandError]] = MappingProxyType({}),
        hint: str = "",
    ) -> Receipt | BaseStatus:
        """Send a command once and return the message that confirms its effect.

        The caller holds the command lock. confirmed gets every status report
        and successful receipt. refusals says what the base's error codes mean
        for this command. hint is added to the error if the base accepts the
        command but nothing changes.
        """
        command = self._command(f"{self.model}{cmd_suffix}", data)
        self.last_commands[cmd_suffix] = SentCommand(command)
        events: asyncio.Queue[Receipt | BaseStatus | None] = asyncio.Queue()
        self._pending[command["cmdId"]] = events
        self._command_events = events
        receipt: Receipt | None = None
        shown: Receipt | BaseStatus | None = None
        try:
            async with asyncio.timeout(_COMMAND_TIMEOUT):
                await self._write_message(command)
                loop = asyncio.get_running_loop()
                ask_at = loop.time() + _REPORT_WAIT
                requests = 0
                while True:
                    try:
                        event = await asyncio.wait_for(events.get(), ask_at - loop.time())
                    except TimeoutError:
                        # Alternate, as request_status does.
                        cmd_type = CMD_STATUS_REQUEST
                        if requests % 2:
                            cmd_type = f"{self.model}:status:request"
                        requests += 1
                        await self._send(cmd_type, {})
                        ask_at = loop.time() + _REPORT_WAIT
                        continue
                    if event is None:
                        raise BleakError("disconnected while waiting for a reply")
                    if isinstance(event, Receipt):
                        receipt = event
                        if not receipt.success:
                            raise self._refusal(receipt, refusals)
                    if confirmed(event):
                        shown = event
                        if receipt is None:
                            late = await self._late_receipt(events)
                            if late is not None and not late.success:
                                raise self._refusal(late, refusals)
                        return shown
        except TimeoutError:
            if shown is not None:  # only the receipt was still missing
                return shown
            if not self.connected:
                raise ConnectionLost("lost the connection to the base station") from None
            if receipt is None:
                raise NoAnswer("the base station didn't answer") from None
            raise NoEffect(
                f"the base station accepted the command, but nothing changed{hint}"
            ) from None
        except BleakError as err:
            raise ConnectionLost(
                f"lost the connection to the base station: {self.mask(str(err))}"
            ) from err
        finally:
            self._pending.pop(command["cmdId"], None)
            self._command_events = None

    async def _late_receipt(
        self, events: asyncio.Queue[Receipt | BaseStatus | None]
    ) -> Receipt | None:
        """The receipt that follows a report which already showed the change.

        It may still be a refusal. No receipt, or a dropped link, leaves the
        command a success: the change was seen.
        """
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_LATE_RECEIPT_WAIT):
                while (event := await events.get()) is not None:
                    if isinstance(event, Receipt):
                        return event
        return None

    def _refusal(
        self, receipt: Receipt, refusals: Mapping[int, type[CommandError]]
    ) -> CommandError:
        reason = self.mask(receipt.error_text)
        _LOGGER.debug("%s: command refused (%s)", self.address, reason)
        error = refusals.get(receipt.error_code, CommandRefused)
        return error(
            f"the base station refused: {reason or 'no reason given'}",
            error_code=receipt.error_code,
            reason=reason,
        )

    async def _disconnect_client(self, client: BleakClient) -> None:
        try:
            await client.disconnect()
        except BleakError as err:
            _LOGGER.debug("%s: error while disconnecting: %s", self.address, err)

    async def disconnect(self) -> None:
        client, self._client = self._client, None
        self._cancel_pending()
        if client is not None:
            await self._disconnect_client(client)
        self._notify_listeners()

    def _handle_disconnect(self, client: BleakClient) -> None:
        if client is not self._client:
            return
        _LOGGER.info("%s: disconnected", self.address)
        self._client = None
        self._cancel_pending()
        self._notify_listeners()

    def _cancel_pending(self) -> None:
        # None in a receipt queue means "disconnected".
        for queue in self._pending.values():
            queue.put_nowait(None)
        self._pending.clear()

    # -- sending -----------------------------------------------------------

    def _command(self, cmd_type: str, cmd_data: dict[str, Any]) -> dict[str, Any]:
        self._cmd_seq_no += 1
        return build_command(
            cmd_type,
            cmd_data,
            seq_no=self._cmd_seq_no,
            device_id=device_id_from_address(self.address),
            device_type=self.model or "thermometer",
        )

    async def _send(self, cmd_type: str, cmd_data: dict[str, Any]) -> str:
        command = self._command(cmd_type, cmd_data)
        await self._write_message(command)
        return command["cmdId"]

    async def _send_tracked(
        self, cmd_type: str, cmd_data: dict[str, Any]
    ) -> tuple[str, asyncio.Queue[Receipt | None]]:
        """Send a command whose receipts arrive on the returned queue.

        The caller must remove the cmd_id from self._pending when done.
        """
        command = self._command(cmd_type, cmd_data)
        queue: asyncio.Queue[Receipt | None] = asyncio.Queue()
        self._pending[command["cmdId"]] = queue
        try:
            await self._write_message(command)
        except BaseException:
            self._pending.pop(command["cmdId"], None)
            raise
        return command["cmdId"], queue

    async def _next_receipt(
        self, queue: asyncio.Queue[Receipt | None], timeout: float
    ) -> Receipt | None:
        """The next receipt, or None on timeout. Raises if the link drops."""
        try:
            receipt = await asyncio.wait_for(queue.get(), timeout)
        except TimeoutError:
            return None
        if receipt is None:
            raise BleakError("disconnected while waiting for a reply")
        return receipt

    async def _write_message(self, command: dict[str, Any]) -> None:
        client = self._client
        if client is None or not client.is_connected:
            raise BleakError("not connected")
        payload = encode_command(command)
        char = client.services.get_characteristic(WRITE_CHAR_UUID)
        if char is None:
            raise BleakError(f"characteristic {WRITE_CHAR_UUID} not found on {self.address}")
        response = "write" in char.properties
        mtu = getattr(client, "mtu_size", 0) or 0
        max_frame = min(mtu - 3, _MAX_FRAME) if mtu > 23 else _DEFAULT_MAX_FRAME
        async with self._write_lock:
            frames = build_frames(payload, self._sequence, max_frame)
            self._sequence = (self._sequence + len(frames)) & 0xFF
            _LOGGER.debug(
                "%s: sending %s in %d frame(s): %s",
                self.address,
                command["cmdType"],
                len(frames),
                self._masked_json(command),
            )
            # A message that stops halfway would garble the next one, so
            # try to finish it even if the caller is cancelled.
            writing = asyncio.ensure_future(self._write_frames(client, char, frames, response))
            try:
                await asyncio.shield(writing)
            except asyncio.CancelledError:
                try:
                    await asyncio.wait([writing], timeout=_HUNG_WRITE_WAIT)
                finally:  # a second cancellation must not leave it hanging
                    if not writing.done():
                        writing.cancel()
                        await self._drop_link(client)
                    elif not writing.cancelled():
                        writing.exception()  # the cancellation matters more
                raise

    async def _drop_link(self, client: BleakClient) -> None:
        _LOGGER.warning("%s: a Bluetooth write hung; disconnecting", self.address)
        if client is self._client:
            self._client = None
            self._cancel_pending()
            self._notify_listeners()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_DROP_TIMEOUT):
                await self._disconnect_client(client)

    async def _write_frames(
        self,
        client: BleakClient,
        char: BleakGATTCharacteristic,
        frames: list[bytes],
        response: bool,
    ) -> None:
        for index, frame in enumerate(frames):
            if index:
                await asyncio.sleep(_FRAGMENT_DELAY)
            await client.write_gatt_char(char, frame, response=response)

    # -- receiving ---------------------------------------------------------

    def _handle_notification(self, _char: BleakGATTCharacteristic, data: bytearray) -> None:
        try:
            payloads = self._assembler.feed(bytes(data))
        except ProtocolError as err:
            _LOGGER.debug("%s: bad frame (%s): %s", self.address, _head(bytes(data)), err)
            self._assembler.reset()
            return
        changed = False
        for frame_type, payload in payloads:
            if frame_type != FRAME_TYPE_CUSTOM_DATA:
                _LOGGER.debug(
                    "%s: ignoring BluFi frame 0x%02X (%s)", self.address, frame_type, _head(payload)
                )
                continue
            try:
                message = decode_message(payload)
            except (ProtocolError, ValueError) as err:
                _LOGGER.debug(
                    "%s: undecodable payload (%s): %s", self.address, _head(payload), err
                )
                continue
            # Only a decoded message counts as a sign of life, so the watchdog
            # reconnects when a link delivers nothing but garbage.
            self.last_message_monotonic = time.monotonic()
            _LOGGER.debug("%s: received %s", self.address, self._masked_json(message))
            changed |= self._handle_message(message)
        if changed:
            self._notify_listeners()

    def _handle_message(self, message: dict[str, Any]) -> bool:
        cmd_type = message.get("cmdType")
        if cmd_type == CMD_RECEIPT:
            receipt = parse_receipt(message)
            self.last_receipt = receipt

            def answers(cmd_id: str) -> bool:
                return cmd_ids_match(cmd_id, receipt.cmd_id) or cmd_ids_match(
                    cmd_id, message.get("cmdId")
                )

            for sent in self.last_commands.values():
                if answers(sent.message["cmdId"]):
                    sent.receipt = receipt
            for cmd_id, queue in self._pending.items():
                if answers(cmd_id):
                    queue.put_nowait(receipt)
                    break
            if receipt.success and receipt.settings:
                self.settings.update(receipt.settings)
                return True
            return False
        if is_status_report(message):
            status = parse_status(message)
            self.status = status
            self.settings.update(status.settings)
            self.last_status_monotonic = time.monotonic()
            self._status_event.set()
            self._follow_cooks()
            if self._command_events is not None:
                self._command_events.put_nowait(status)
            if status.model and status.model != self.model:
                self.model = status.model
                self._save(model=status.model)
            return True
        self.last_unknown_message = message
        return False
