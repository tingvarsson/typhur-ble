# /// script
# requires-python = ">=3.12"
# dependencies = ["bleak", "bleak-retry-connector"]
# ///
"""Watch and control a Typhur base station over Bluetooth, without Home Assistant.

It uses the integration's own session class, and never pairs.

For a whole cook, use "session": one connection that shows the status live and
takes the commands below as typed lines. A cook ID that the base leaves out of
its reports is only remembered while the tool runs, so separate commands can't
change or stop such a cook.

    uv run tools/cook.py session

Run it from the repository, on a computer near the base. One command at a time:

    uv run tools/cook.py status
    uv run tools/cook.py start 56 --probe 1 --mode smart
    uv run tools/cook.py target 60 --probe 1
    uv run tools/cook.py rest --probe 1 --wait
    uv run tools/cook.py stop --probe 1
    uv run tools/cook.py set screen_brightness low

"rest" says that the food is off the heat. A base may ask for that for only a
few seconds ("remove"), so --wait stays connected and sends it at once. Add
--stop-after 30 to also stop the cook 30 seconds into the resting, on the same
connection.

uv installs the requirements, bleak and bleak-retry-connector. Without uv,
install them with pip and use python3 instead of "uv run".

The base accepts one Bluetooth connection: first disable the base's entry in
Home Assistant and turn off Bluetooth on your phone. Stop with Ctrl+C.

Every message is added to a log file, with account IDs, serial numbers and
cook IDs masked. A base that was paired with Home Assistant (not set up in the
Typhur app) only accepts the ID it was paired with: put it in the environment
variable TYPHUR_USER_ID.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import logging
import os
import pathlib
import shlex
import signal
import sys
import threading
import time
import types

PACKAGE = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "typhur_ble"

# Seconds to look for the base.
SCAN_SECONDS = 10.0
# Rounds of connection attempts, with a wait for the base to be seen in between.
CONNECT_ROUNDS = 2
# Ask for a status report if none has arrived for this long.
QUIET_SECONDS = 30.0
# The same while waiting for "remove", which may only last a few seconds.
WAIT_QUIET_SECONDS = 2.0
# Don't let a stuck link keep the tool from exiting.
DISCONNECT_TIMEOUT = 10.0

_LOGGER = logging.getLogger("typhur_ble.tool")

SESSION_HELP = """\
Commands, with temperatures in the --unit unit and probe 1 unless said otherwise:
  start 56 [--mode manual] [--probe 2]   start a cook (default: smart)
  target 60 [--probe 2]                  change the running cook's target
  rest [--probe 2]                       say that the food is off the heat
  rest --wait [--probe 2]                the same, as soon as the base asks for it;
                                         an empty line gives up waiting
  stop [--probe 2]                       stop the cook
  set volume high|low|mute               change a setting of the base station
  set screen_brightness low|medium|high
  set screen_sleep 5_minutes|10_minutes|30_minutes
  set ready_alarm three_times|1_minute|5_minutes|continuous
  status                                 show the status
  help                                   show this
  quit                                   disconnect (also Ctrl+D or Ctrl+C)"""


class Failure(Exception):
    """Something the user has to sort out; the message says what."""


def load(name: str):
    """A module of the integration, without its __init__.py, which needs Home Assistant."""
    if "typhur_ble" not in sys.modules:
        package = types.ModuleType("typhur_ble")
        package.__path__ = [str(PACKAGE)]
        sys.modules["typhur_ble"] = package
    return importlib.import_module(f"typhur_ble.{name}")


def new_scanner():
    from bleak import BleakScanner

    return BleakScanner()


async def find_base(scanner, address: str | None):
    """Start scanning for the base; returns (BLEDevice, name, Advertisement or None).

    Leaves the scanner running, see connect().
    """
    const, protocol = load("const"), load("protocol")
    print("Looking for the base station...", flush=True)
    await scanner.start()
    await asyncio.sleep(SCAN_SECONDS)
    bases = []
    for device, data in scanner.discovered_devices_and_advertisement_data.values():
        name = data.local_name or device.name or ""
        advertisement = protocol.parse_advertisement(data.manufacturer_data)
        if address:
            if device.address.upper() != address.upper():
                continue
        elif not (
            name.startswith(const.LOCAL_NAME_PREFIXES)
            or (
                name.startswith(const.GENERIC_NAME_PREFIXES)
                and const.ADVERTISED_SERVICE_UUID in data.service_uuids
            )
        ) or (advertisement and advertisement.device_type in protocol.APPLIANCE_TYPES):
            continue
        bases.append((device, name or device.address, advertisement, data.rssi))
    if not bases:
        raise Failure(
            "No base station found. Is it on and near, and are Home Assistant "
            "and the phone app disconnected from it?"
        )
    if len(bases) > 1:
        found = "\n".join(f"  --address {device.address}  ({name})" for device, name, *_ in bases)
        raise Failure(f"Found several base stations. Pick one:\n{found}")
    device, name, advertisement, rssi = bases[0]
    print(f"Found {name}, signal {rssi} dBm.", flush=True)
    return device, name, advertisement


async def connect(base, scanner) -> None:
    """Connect while the scanner runs, then stop it.

    BlueZ forgets a device soon after the last scan stops, or when connecting to
    it fails. Without a scan to find it again, every retry would fail too.
    """
    from bleak_retry_connector import BleakNotFoundError

    for rounds_left in reversed(range(CONNECT_ROUNDS)):
        try:
            await base.connect()  # never with pair=True
            break
        except BleakNotFoundError as err:  # also raised if the attempts timed out
            if not rounds_left:
                raise
            _LOGGER.debug("no connection yet: %s", err)
        print("No connection yet. Waiting to see the base station again...", flush=True)
        try:
            async with (
                asyncio.timeout(SCAN_SECONDS),
                contextlib.aclosing(scanner.advertisement_data()) as sightings,
            ):
                async for device, _ in sightings:
                    if device.address == base.address:
                        base.set_ble_device(device)
                        break
        except TimeoutError:
            raise Failure(
                "The base station was found but couldn't be connected to, and now it "
                "can't be seen any more. Is something else connecting to it?"
            ) from None
    await stop_scanning(scanner)


async def stop_scanning(scanner) -> None:
    """A scan that won't stop ends with the tool, so it is no reason to fail."""
    try:
        async with asyncio.timeout(DISCONNECT_TIMEOUT):
            await scanner.stop()
    except Exception:
        _LOGGER.debug("couldn't stop the scan", exc_info=True)


def set_up_logging(base, path: pathlib.Path) -> None:
    """Every message to the file, warnings also to the terminal, all masked."""

    class MaskingFormatter(logging.Formatter):
        def format(self, record: logging.LogRecord) -> str:
            # The whole line, so that errors and tracebacks are covered too.
            return base.mask(super().format(record))

    formatter = MaskingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file = logging.FileHandler(path)
    terminal = logging.StreamHandler()
    terminal.setLevel(logging.WARNING)
    for handler in (file, terminal):
        handler.setFormatter(formatter)
        logging.getLogger().addHandler(handler)
    # Only our own debug lines: bleak's would show raw bytes, IDs and all.
    logging.getLogger().setLevel(logging.WARNING)
    logging.getLogger("bleak").setLevel(logging.WARNING)
    # These name each connection attempt and why it failed, and no messages.
    logging.getLogger("bleak_retry_connector").setLevel(logging.DEBUG)
    logging.getLogger("typhur_ble").setLevel(logging.DEBUG)


def clock(seconds: int | None) -> str:
    return "-" if seconds is None else f"{seconds // 60}:{seconds % 60:02}"


def describe(base, unit: str) -> str:
    """The base and its probes as a few lines of text."""
    status = base.status
    if status is None:
        return "No status report yet."

    def temperature(fahrenheit: float | None) -> str:
        if fahrenheit is None:
            return "-"
        value = (fahrenheit - 32) / 1.8 if unit == "C" else fahrenheit
        return f"{value:.1f} °{unit}"

    def text(value: object) -> object:
        return "-" if value is None else value

    lines = [
        f"{text(base.model)}: {text(status.global_status)}, base battery {text(status.battery)} %"
    ]
    if base.settings:
        # Those that the status leaves out are as they were on connecting.
        lines.append(
            "  settings: " + ", ".join(f"{k} {v or 'unknown'}" for k, v in base.settings.items())
        )
    for slot, probe in sorted(status.probes.items()):
        elapsed = probe.elapsed_seconds
        cook_id = None if probe.cook_id is None else base.mask({"cookUuid": probe.cook_id})["cookUuid"]
        remaining = probe.remaining_seconds
        lines.append(
            f"  probe {slot} ({text(probe.color)}): {text(probe.cooking_state)}"
            f" | food {temperature(probe.temperature)}"
            f", ambient {temperature(probe.ambient_temperature)}"
            f", target {temperature(probe.target_temperature)}"
            f" | mode {text(probe.cooking_mode)}, cook {text(cook_id)}"
            f", started by {text(probe.start_client)}"
            f", elapsed {clock(elapsed)}"
            + (f", remaining {clock(remaining)}" if remaining else "")
        )
    return "\n".join(lines)


def show_view(base, unit: str, title: str | None = None, seen: str | None = None) -> str:
    """Print and log the status, unless it reads as seen; returns it."""
    view = describe(base, unit)
    if view != seen:
        heading = f"{title}:\n" if title else f"{time.strftime('%H:%M:%S')} "
        print(heading + view, flush=True)
        _LOGGER.debug("%s\n%s", title or "status", view)
    return view


async def show_status(base, unit: str, quiet=lambda: False) -> None:
    """Print the status whenever it changes, until the link drops.

    While quiet() is true, something else is printing it.
    """
    shown = None

    def show() -> None:
        nonlocal shown
        if base.connected:
            shown = describe(base, unit) if quiet() else show_view(base, unit, seen=shown)

    remove_listener = base.add_listener(show)
    try:
        show()
        asked = time.monotonic()
        while base.connected:
            await asyncio.sleep(1)
            now = time.monotonic()
            if now - max(asked, base.last_status_monotonic or 0) >= QUIET_SECONDS:
                asked = now
                await base.request_status()
        raise Failure("The base station disconnected.")
    finally:
        remove_listener()


async def wait_for_remove(
    base, slot: int, unit: str, give_up: str = "Stop with Ctrl+C."
) -> None:
    """Show the status until the probe is in "remove"; raise if it can't get there."""
    changed = asyncio.Event()
    remove_listener = base.add_listener(changed.set)
    shown = asking = None
    asked = time.monotonic()
    seen_cook = False
    print(f'Waiting for "remove" on probe {slot}. {give_up}', flush=True)
    try:
        while True:
            changed.clear()
            if not base.connected:
                raise Failure('The base station disconnected while waiting for "remove".')
            if base.status is not None:
                shown = show_view(base, unit, seen=shown)
                probe = base.status.probes.get(slot)
                state = probe.cooking_state if probe else None
                if state == "remove":
                    return
                if probe is None:
                    # A probe that drops out of a report during a cook may come back.
                    if not seen_cook:
                        raise Failure(f"The base station doesn't report probe {slot}.")
                elif probe.is_idle:
                    what = (
                        'The cook ended without reaching "remove"'
                        if seen_cook
                        else f"Probe {slot} has no cook"
                    )
                    raise Failure(f"{what} (it is {state}). Nothing was sent.")
                elif state in ("resting", "ready"):
                    raise Failure(
                        f'The cook is already in "{state}", and "remove" wasn\'t '
                        "seen. Nothing was sent."
                    )
                else:
                    seen_cook = True
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(changed.wait(), WAIT_QUIET_SECONDS / 2)
            # In the background, so that a report is acted on the moment it arrives.
            if asking is None or asking.done():
                if asking is not None:
                    asking.result()
                    asking = None
                now = time.monotonic()
                if now - max(asked, base.last_status_monotonic or 0) >= WAIT_QUIET_SECONDS:
                    asked = now
                    asking = asyncio.create_task(base.request_status())
    finally:
        remove_listener()
        if asking is not None:
            asking.cancel()
            await asyncio.gather(asking, return_exceptions=True)


async def command(base, args: argparse.Namespace) -> None:
    """Run one command, waiting first or stopping afterwards if asked to."""
    if args.command == "rest" and args.wait:
        await wait_for_remove(base, args.probe, args.unit)
    failure = await send(base, args, args.command)
    if args.command == "rest" and args.stop_after is not None and not failure:
        print(f"Stopping in {args.stop_after:g} seconds...", flush=True)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(args.stop_after):
                await show_status(base, args.unit)
        failure = await send(base, args, "stop")
    if args.watch:
        await show_status(base, args.unit)
    if failure:
        raise Failure(failure)


async def send(base, args: argparse.Namespace, name: str) -> str | None:
    """Send a command, say how it went and show the status around it.

    Returns why it failed, or None.
    """
    device_module = load("device")

    def tell(text: str) -> None:
        print(text, flush=True)
        _LOGGER.debug("%s", text)

    def elapsed() -> int | None:
        if name == "set":
            return None
        probe = base.status.probes.get(args.probe) if base.status else None
        return None if probe is None else probe.elapsed_seconds

    show_view(base, args.unit, "Before")
    elapsed_before = elapsed()
    if name in ("start", "target"):
        target = args.target * 1.8 + 32 if args.unit == "C" else args.target
    if name == "start":
        tell(
            f"Starting a {args.mode} cook on probe {args.probe}: target "
            f"{args.target:g} °{args.unit}, sent as {round(target)} °F..."
        )
        operation = base.start_cook(args.probe, args.mode, target)
        done = "Started: the base station shows the cook."
    elif name == "target":
        tell(
            f"Changing the target on probe {args.probe} to {args.target:g} "
            f"°{args.unit}, sent as {round(target)} °F..."
        )
        operation = base.change_target(args.probe, target)
        done = "Done: the base station shows the cook with that target."
    elif name == "rest":
        tell(f"Saying that the food on probe {args.probe} is off the heat...")
        operation = base.begin_resting(args.probe)
        done = "Resting: the base station shows the cook resting."
    elif name == "stop":
        tell(f"Stopping the cook on probe {args.probe}...")
        operation = base.stop_cook(args.probe)
        done = "Stopped: the base station shows no cook on the probe."
    elif name == "set":
        tell(
            f"Changing {args.setting} from {base.settings.get(args.setting) or 'unknown'} "
            f"to {args.option}..."
        )
        operation = base.change_setting(args.setting, args.option)
        done = "Done: the base station shows the new setting."

    earlier_receipt = base.last_receipt
    failure = None
    sent = True
    try:
        if await operation is False:
            if name == "set":
                done = (
                    "Accepted, but the base station only shows this setting on "
                    "connecting. Quit and start again to see what it has."
                )
            else:
                sent = False
                done = "Nothing was sent: the cook already has that target."
    except device_module.CommandError as err:
        code = "" if err.error_code is None else f", error {err.error_code}"
        failure = f"Failed ({type(err).__name__}{code}): {err}"
        # Without a code, the base never saw the command.
        if isinstance(err, device_module.NotCooking) and name == "stop" and not code:
            sent = False
            probe = base.status.probes.get(args.probe) if base.status else None
            failure = (
                f"Nothing was sent: the base station reports no cook on probe "
                f"{args.probe}; its state is \"{probe and probe.cooking_state}\"."
            )
    receipt = base.last_receipt
    if not sent:
        pass
    elif receipt is earlier_receipt:
        tell("Reply from the base station: none")
    elif receipt.success:
        tell("Reply from the base station: success")
    else:
        tell(f"Reply from the base station: failure, {base.mask(receipt.error_text)}")
    tell(failure or done)
    show_view(base, args.unit, "After")
    if name == "target" and sent and not failure:
        # A cook that was replaced rather than changed would start over.
        tell(f"Elapsed time: {clock(elapsed_before)} before, {clock(elapsed())} after.")
    return failure


def read_lines() -> asyncio.Queue[str | None]:
    """The lines typed, then None at the end of input.

    A daemon thread reads them: it doesn't hold up the event loop, nor the exit.
    It reads the file descriptor, since a thread stuck in sys.stdin would keep
    its lock at exit.
    """
    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[str | None] = asyncio.Queue()

    def put(line: str | None) -> None:
        loop.call_soon_threadsafe(lines.put_nowait, line)

    def read() -> None:
        pending = b""
        with contextlib.suppress(RuntimeError):  # the loop has closed
            try:
                while data := os.read(sys.stdin.fileno(), 1024):
                    *complete, pending = (pending + data).split(b"\n")
                    for line in complete:
                        put(line.decode(errors="replace"))
                if pending:
                    put(pending.decode(errors="replace"))
            finally:
                put(None)

    threading.Thread(target=read, daemon=True).start()
    return lines


def parse_line(args: argparse.Namespace, words: list[str]) -> argparse.Namespace | None:
    """A typed command, read like the command line's; None if it is mistyped."""
    try:
        typed = build_parser(session=True).parse_args(words)
    except SystemExit:  # argparse has said what is wrong, or shown its help
        return None
    typed.unit = args.unit  # one unit for the whole session
    return typed


async def take_wait(
    base, args: argparse.Namespace, lines: asyncio.Queue[str | None], slot: int
) -> str:
    """Wait for "remove" while still reading lines.

    "send" once there, "gave up" if the user did, "end" to end the session too.
    Raises what wait_for_remove raises.
    """
    waiting = asyncio.create_task(
        wait_for_remove(base, slot, args.unit, "Press Enter on an empty line to give up.")
    )
    reading = None
    try:
        while True:
            reading = asyncio.create_task(lines.get())
            await asyncio.wait({waiting, reading}, return_when=asyncio.FIRST_COMPLETED)
            if waiting.done():
                waiting.result()
                if reading.done():  # typed just as it arrived; still to be done
                    lines.put_nowait(reading.result())
                return "send"
            line = reading.result()
            word = None if line is None else line.strip()
            if word in (None, "", "quit"):
                print("Gave up waiting. Nothing was sent.", flush=True)
                return "gave up" if word == "" else "end"
            if word == "help":
                print(SESSION_HELP, flush=True)
            elif word == "status":
                show_view(base, args.unit, "Status")
            else:
                print(
                    'Still waiting for "remove"; nothing else is done meanwhile. '
                    "Press Enter on an empty line to give up.",
                    flush=True,
                )
    finally:
        for task in (waiting, reading):
            if task is not None:
                task.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


async def take_lines(base, args: argparse.Namespace, busy: asyncio.Event) -> None:
    """Do what is typed, until "quit", the end of input or a lost connection."""
    lines = read_lines()
    while base.connected:
        busy.clear()
        line = await lines.get()
        if line is None or line.strip() == "quit":
            return
        busy.set()
        try:
            words = shlex.split(line)
            if not words:
                continue
            if words == ["help"]:
                print(SESSION_HELP, flush=True)
            elif words == ["status"]:
                show_view(base, args.unit, "Status")
            elif typed := parse_line(args, words):
                if typed.command == "rest" and typed.wait:
                    outcome = await take_wait(base, args, lines, typed.probe)
                    if outcome == "end":
                        return
                    if outcome == "gave up":
                        continue
                await send(base, typed, typed.command)
        except Exception as err:  # a failed line must not end the session
            _LOGGER.debug("failed", exc_info=True)
            print(base.mask(str(err) or type(err).__name__), flush=True)


async def run_session(base, args: argparse.Namespace) -> None:
    """Show the status live and take commands, on one connection."""
    print("Type a command; \"help\" lists them, \"quit\" disconnects.", flush=True)
    busy = asyncio.Event()
    live = asyncio.create_task(show_status(base, args.unit, quiet=busy.is_set))
    typing = asyncio.create_task(take_lines(base, args, busy))
    try:
        await asyncio.wait({live, typing}, return_when=asyncio.FIRST_COMPLETED)
        if not typing.done() and busy.is_set():
            # Let the command say how it went.
            await asyncio.wait({typing}, timeout=DISCONNECT_TIMEOUT)
        if not base.connected:
            raise Failure("The base station disconnected.")
        for task in (typing, live):
            if task.done():
                task.result()
    finally:
        live.cancel()
        typing.cancel()
        await asyncio.gather(live, typing, return_exceptions=True)


async def run(args: argparse.Namespace) -> None:
    scanner = new_scanner()
    try:
        await run_with(scanner, args)
    finally:
        await stop_scanning(scanner)  # does nothing if it has stopped


async def run_with(scanner, args: argparse.Namespace) -> None:
    device_module, protocol = load("device"), load("protocol")
    try:
        ble_device, name, advertisement = await find_base(scanner, args.address)
    except Failure:
        raise
    except Exception as err:
        raise Failure(f"Couldn't scan for the base station: {err}") from None
    user_id = os.environ.get("TYPHUR_USER_ID")
    base = device_module.TyphurBase(
        ble_device.address,
        name,
        user_id=user_id,
        # With an ID from an earlier pairing, try it even though the base
        # advertises that no app account owns it.
        paired=bool(user_id),
        model=protocol.model_from_name(name),
        temperature_unit=args.unit,
    )
    set_up_logging(base, args.log)
    base.set_ble_device(ble_device)
    base.set_advertisement(advertisement)
    print(f"Connecting to {name}. Messages are logged to {args.log.resolve()}")
    try:
        await connect(base, scanner)
        if args.command == "status":
            await show_status(base, args.unit)
        elif args.command == "session":
            await run_session(base, args)
        else:
            await command(base, args)
    except device_module.PairingRequired:
        raise Failure(
            "The base station requires pairing, and this tool never pairs. If it "
            "was paired with Home Assistant, set TYPHUR_USER_ID (see --help)."
        ) from None
    except Failure:
        raise
    except Exception as err:
        _LOGGER.debug("failed", exc_info=True)
        raise Failure(base.mask(f"{type(err).__name__}: {err}")) from None
    finally:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(base.disconnect(), DISCONNECT_TIMEOUT)
    if args.command == "session":
        print("Disconnected.")


async def run_until_interrupted(args: argparse.Namespace) -> None:
    task = asyncio.current_task()
    interrupted = False

    def interrupt() -> None:
        # Only once: a second Ctrl+C must not cut the disconnect short.
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            task.cancel()

    loop = asyncio.get_running_loop()
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(number, interrupt)
    try:
        await run(args)
    except asyncio.CancelledError:
        if not interrupted:
            raise
        print("\nDisconnected.")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def build_parser(*, session: bool = False) -> argparse.ArgumentParser:
    """The command line's parser, or the one for the lines typed in a session.

    A typed line can't change the connection or the log, and needn't stay
    connected or block the session, so those options are left out.
    """
    common = argparse.ArgumentParser(add_help=False)
    if not session:
        common.add_argument("--address", help="Bluetooth address, if there are several bases")
        common.add_argument(
            "--unit",
            choices=("C", "F"),
            default="C",
            help="temperature unit; the base's display changes to it (default: C)",
        )
        common.add_argument(
            "--log",
            type=pathlib.Path,
            default=pathlib.Path("typhur.log"),
            help="file to add the masked messages to (default: typhur.log)",
        )
    parser = argparse.ArgumentParser(
        prog="session" if session else None,
        description=None if session else __doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")
    status = commands.add_parser(
        "status",
        parents=[common],
        help="show the status live",
        description="Show the status live. Sends no cook or settings commands.\n\n"
        "    uv run tools/cook.py status",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    status.set_defaults(run=run_until_interrupted)
    if not session:
        whole = commands.add_parser(
            "session",
            parents=[common],
            help="show the status and take commands; recommended for a whole cook",
            description="Show the status live and take typed commands on one connection.\n"
            "Recommended for a whole cook: a cook ID that the base leaves out of its\n"
            "reports is only remembered while the tool runs.\n\n"
            "    uv run tools/cook.py session\n\n" + SESSION_HELP,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        whole.set_defaults(run=run_until_interrupted)

    watch = argparse.ArgumentParser(add_help=False)
    if not session:
        watch.add_argument(
            "--watch", action="store_true", help="afterwards, stay connected and show the status"
        )
    probe = argparse.ArgumentParser(add_help=False, parents=[watch])
    probe.add_argument(
        "--probe", type=int, default=1, help="probe number, as status shows it (default: 1)"
    )
    modes = load("protocol").COOKING_MODES
    start = commands.add_parser("start", parents=[common, probe], help="start a cook")
    start.add_argument("target", type=float, help="target temperature, in the --unit unit")
    start.add_argument(
        "--mode", choices=modes, default="smart", help="default: smart"
    )
    start.set_defaults(run=run_until_interrupted)
    change = commands.add_parser(
        "target", parents=[common, probe], help="change a running cook's target"
    )
    change.add_argument("target", type=float, help="target temperature, in the --unit unit")
    change.set_defaults(run=run_until_interrupted)
    stop = commands.add_parser("stop", parents=[common, probe], help="stop a cook")
    stop.set_defaults(run=run_until_interrupted)
    rest = commands.add_parser(
        "rest", parents=[common, probe], help="say that the food is off the heat"
    )
    rest.add_argument(
        "--wait", action="store_true", help='wait for "remove", then send at once'
    )
    if not session:
        rest.add_argument(
            "--stop-after",
            type=float,
            metavar="SECONDS",
            help="once resting, wait this long and stop the cook",
        )
    rest.set_defaults(run=run_until_interrupted)
    settings = commands.add_parser(
        "set", help="change a setting of the base station"
    ).add_subparsers(dest="setting", required=True)
    for key, setting in load("protocol").SETTINGS.items():
        change = settings.add_parser(key, parents=[common, watch])
        change.add_argument("option", choices=setting.options)
        change.set_defaults(run=run_until_interrupted)
    return parser


def main() -> None:
    args = parse_args()
    try:
        asyncio.run(args.run(args))
    except Failure as err:
        sys.exit(str(err))


if __name__ == "__main__":
    main()
