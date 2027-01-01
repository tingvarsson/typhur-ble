# Typhur BLE for Home Assistant

A custom [Home Assistant](https://www.home-assistant.io/) integration that
connects to Typhur wireless meat thermometers over Bluetooth. It shows live
probe temperatures, ambient temperatures, cook state and battery levels in
Home Assistant, and can start, change and stop cooks.

- **Local only.** It talks to the base station directly over Bluetooth LE, with no Typhur account or cloud.
- **Automatic discovery.** Home Assistant finds the base station when it is switched on and in range.
- **Push updates.** Readings arrive as soon as the base station sends them.
- **Cook control.** Start, change and stop Smart and Manual cooks from a dashboard or an automation.
- **No extra Python packages.** Nothing is installed when the integration loads.

> [!NOTE]
> This is an unofficial, community project. It is not affiliated with or
> endorsed by Typhur. The protocol was worked out from Bluetooth packet captures.

## Supported models

| Model | Name | Probes |
|---|---|---|
| WT01 | Typhur Sync One | 1 |
| WT03 | Typhur Sync Dual | 2 |
| WT04 | Typhur Sync Gold Quad | 4 |
| WT05 | Typhur Sync Gold Dual | 2 |
| WT08 | Typhur Sync Quad | 4 |
| WT10 | Typhur Sync Gold Lite | 1 |

The probes don't connect to Home Assistant themselves; the base station
relays their readings. Cook control and the base station settings have been
tested on a WT03 (Sync Dual) with firmware 58 only. The other models should use
the same commands, but are untested. Typhur's air fryers and ovens only use Bluetooth for setting the Wi-Fi and are not supported by this integration.

## Requirements

- Home Assistant **2025.1** or newer.
- A Bluetooth adapter that Home Assistant can use, **or** an
  [ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy.html)
  with `active: true`. The integration keeps a connection open, so the adapter
  or proxy needs a free connection slot.
- The base station must be within Bluetooth range of that adapter or proxy.

## Installation

### Option 1: Marketplace (recommended)

In Home Assistant **2026.11** or newer, Marketplace replaces HACS.

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=joeknoll&repository=typhur-ble&category=integration)

Click the button above, or add it by hand:

1. In Home Assistant, open **Marketplace**.
2. Click **Add from link** in the upper-right corner.
3. Paste `https://github.com/joeknoll/typhur-ble` and add it.
4. Open **Typhur** and click **Download**.
5. Restart Home Assistant.

### Option 2: HACS (older Home Assistant versions)

1. In Home Assistant, open **HACS**.
2. Open the menu (⋮) in the top-right corner and choose **Custom repositories**.
3. Add `https://github.com/joeknoll/typhur-ble` with the type **Integration**.
4. Search for **Typhur**, open it, and click **Download**.
5. Restart Home Assistant.

Marketplace and HACS both install the latest
[release](https://github.com/joeknoll/typhur-ble/releases) and show its
version number.

### Option 3: Manual

1. Download this repository.
2. Copy the `custom_components/typhur_ble` folder into your Home Assistant
   `config/custom_components/` folder. Create `custom_components` first if
   it doesn't exist.
3. Restart Home Assistant.

## Setup

1. **Close the Typhur app on your phone**, or turn off Bluetooth on the
   phone. The base station accepts one Bluetooth connection at a time, so
   the integration can't connect while the app is connected.
2. Switch the base station on.
3. In Home Assistant, go to **Settings → Devices & services**. The base
   station should appear under **Discovered**. Click **Add** to set it up.
4. If it doesn't appear, click **Add integration**, search for
   **Typhur**, and pick your base station from the list.
5. Stand by the base station and pair it (below).

### Pairing

A base station that hasn't been set up in the Typhur app (for example a new
one) has to be paired. Setup does this while the dialog is open:

1. Home Assistant connects and asks the base station to pair. The dialog
   says **Connecting…** while it waits.
2. The base station's **Bluetooth symbol starts blinking quickly**. Some
   models also show a pairing prompt on screen.
3. **Tap OK on the base station within about 30 seconds.** The dialog then
   finishes on its own.

If you miss it, the dialog offers **Try again**. You can also choose **Add it
without pairing** and pair later. After pairing, Home Assistant connects
without asking.

If the base station is later reset or paired with something else, Home
Assistant stops connecting and shows a **Reconfigure** prompt for it under
**Settings → Devices & services**. Open it to pair again the same way.

You don't need a Typhur account. If the base station has already been set up
in the Typhur app, it tells the integration which account it belongs to, and
the integration uses that instead of pairing. Nothing is sent to Typhur.

If the base station still isn't found, see [Troubleshooting](#troubleshooting).

## What you get

Entities for the base station:

| Entity | Type | Description |
|---|---|---|
| Battery | Sensor | Base station battery, 0–100 %. |
| Status | Sensor | Online, cooking, error, updating firmware or pairing a probe. |
| Charging | Binary sensor | On while the base station is charging. |
| Connected | Binary sensor | Whether Home Assistant is connected to the base station. |
| Battery status | Sensor | Normal, charging or charged. Diagnostic. |

Entities for each probe (Probe 1–4; on the Sync Dual, the dark probe is
Probe 1 and the bright probe is Probe 2):

| Entity | Type | Description |
|---|---|---|
| Probe *n* temperature | Sensor | Internal (food) temperature. |
| Probe *n* ambient temperature | Sensor | Temperature around the probe's handle end (the grill or oven). |
| Probe *n* target temperature | Sensor | Target of the cook, as the base station reports it. *Unknown* when no cook is set up. |
| Probe *n* battery | Sensor | Probe battery, 0–100 %. |
| Probe *n* state | Sensor | Standby, charging, charged, cooking, ready, remove from heat, resting, overheated, error, lost and more. |
| Probe *n* cooking mode | Sensor | Smart or manual, wherever the cook was started. *Unknown* without a cook. |
| Probe *n* cook time | Sensor | Time since the cook started. |
| Probe *n* time remaining | Sensor | Estimated time until the target is reached. |
| Probe *n* problem | Binary sensor | On when the probe reports a failed sensor, overheating or an error. Its attributes list the failed sensors. |
| Reconnect probe *n* | Button | Tells the base station to search for the probe and reconnect to it. Useful when a probe is stuck at *Disconnected* or *Lost*. Confirmed on a WT10 (Sync Gold Lite) base with firmware 24: after a press, the probe shows *Searching* and then returns to its real state ("cooking", "charged", etc). Other models use the same command in Typhur's app but haven't been tested with this button yet. |

Temperatures are reported in °F with two decimals, and Home Assistant
converts them to the units your system uses. Temperature entities show
*unknown* while a probe is lost.

Some entities are **disabled by default**. You can turn them on from the
device page if you want them:

- **Probe *n* sensor 1–5.** The five individual temperature sensors along
  each probe. The probe temperature is normally the lowest of these.
- **Wi-Fi signal**, **Wi-Fi configured** and **Connection**: the base
  station's Wi-Fi state.

## Controlling a cook

The base station runs the cook, not Home Assistant. A cook carries on if
Bluetooth drops or Home Assistant restarts, and can be changed or stopped again
once the connection is back. Cooks started on the base or in the Typhur app can
be controlled too.

There are two kinds of cook:

- **Smart** tells you when to take the food off the heat, and then lets it rest.
- **Manual** only tells you when the target is reached.

### Controls

Each probe has these on the device page:

| Entity | Type | Description |
|---|---|---|
| Probe *n* target | Number | Target for the next cook. During a cook, it changes the target of that cook only. |
| Probe *n* mode | Select | Smart or manual, for the next cook. The mode of a running cook can't be changed. |
| Probe *n* start | Button | Starts a cook with the chosen target and mode. |
| Probe *n* taken out | Button | Tells the base station that the food is off the heat, so that it goes on to resting. Available only while the state is *Remove from heat*. |
| Probe *n* stop | Button | Stops the cook. |

Take the probe out of the charger and wait for the state *Standby* before you
start. The controls are unavailable while Home Assistant isn't connected to the
base station.

A command counts as done when the base station reports the change. Otherwise you
get an error that says what went wrong. Commands are never sent again by
themselves, so if the error says that a command may or may not have worked,
look at the base station before you try again.

### Actions

For automations and scripts. Each takes the **state sensor** of one or more
probes, and temperatures in the unit of your Home Assistant system. With
several probes, each is tried even if another one fails.

| Action | Fields |
|---|---|
| `typhur_ble.start_cook` | `entity_id`, `target_temperature`, `mode` (`smart` or `manual`, default `smart`) |
| `typhur_ble.change_target` | `entity_id`, `target_temperature` |
| `typhur_ble.begin_resting` | `entity_id` |
| `typhur_ble.stop_cook` | `entity_id` |

Start a cook when a button helper is pressed:

```yaml
alias: Start the roast
triggers:
  - trigger: state
    entity_id: input_button.start_the_roast
    not_from: unavailable
actions:
  - action: typhur_ble.start_cook
    data:
      entity_id: sensor.typhur_probe_1_state
      target_temperature: 56
      mode: smart
```

Ask on your phone when the food should come off the heat, and tell the base
station when you tap **Taken out**:

```yaml
alias: Ask when to take the food off the heat
triggers:
  - trigger: state
    entity_id: sensor.typhur_probe_1_state
    to: remove
actions:
  - action: notify.mobile_app_my_phone
    data:
      title: Take the food off the heat
      message: Tap Taken out when the food is off the heat.
      data:
        tag: typhur_probe_1
        actions:
          - action: TYPHUR_TAKEN_OUT_1
            title: Taken out
  - wait_for_trigger:
      - trigger: event
        event_type: mobile_app_notification_action
        event_data:
          action: TYPHUR_TAKEN_OUT_1
    timeout: "00:15:00"
    continue_on_timeout: false
  - action: typhur_ble.begin_resting
    data:
      entity_id: sensor.typhur_probe_1_state
```

If the base station has gone on to resting by itself before you tap, the last
action fails with an error and the cook isn't affected.

### Limits

- The base station keeps targets in whole °F, so a target in °C can be up to
  0.3 °C off. If you choose 56 °C, the target sensor shows 56.1 °C.
- A Smart cook can go straight from cooking to resting, or show *Remove from
  heat* for only a few seconds. Don't rely on that state alone for an alert.
- Putting the probe in its charger ends the cook.
- If a base station leaves the cook ID out of its reports, Home Assistant can only
  change or stop a cook that it started itself, and only until the connection
  drops. The WT03 reports the ID.
- Alarms can't be silenced, and food presets aren't available.

## Base station settings

| Entity | Type | Options |
|---|---|---|
| Volume | Select | High, low or mute |
| Screen brightness | Select | Low, medium or high |
| Screen sleep | Select | After 5, 10 or 30 minutes |
| Ready alarm | Select | Three times, 1 minute, 5 minutes or until stopped |

A setting appears once the base station has reported it. The WT03 reports only
the volume all the time, and the other three when Home Assistant connects. If
you change one of those three on the base station itself, Home Assistant shows
it after the next connection. If you change one in Home Assistant, the base
station's reply is the only confirmation until then.

## Options

Open the integration's **Configure** dialog to choose the **base display
unit**. The base station sets its own screen to this unit each time Home
Assistant connects, the same way it does when the Typhur app connects. It
defaults to the temperature unit of your Home Assistant system. The readings
in Home Assistant follow your Home Assistant units either way.

The base's length and weight units are set at the same time: Fahrenheit
sets inches and ounces, and Celsius sets centimeters and grams.

## Troubleshooting

### The base station isn't discovered

- Make sure the Typhur app is closed (or the phone's Bluetooth is off) and the base station is switched on.
- Check that your Bluetooth adapter or proxy is working and has a free
  connection slot.
- The integration looks for devices whose Bluetooth name starts with
  `Typhur`, or starts with `TM-` and advertises the service
  `0000ffff-0000-1000-8000-00805f9b34fb`. To see what your base station
  actually advertises, go to **Settings → Connectivity → Bluetooth** and
  click the **advertisements** link to open the advertisement monitor. If
  your base station doesn't match, please open an issue with what you see there.

### It connects but shows no readings

- The integration asks for a status report when it connects and then once a
  minute if the base station hasn't sent one. Look in the debug log for
  `received {... status:report ...}`.
- Check that the base station has been paired: look for `paired with Home
  Assistant` in the log. If you see `the base needs to be paired`, open the
  **Reconfigure** prompt under **Settings → Devices & services** and pair it.
- Look for `the base refused to pair` in the log. Please open an issue with
  your diagnostics file if you see it.

### The phone app can't connect any more

The base station accepts one Bluetooth connection, and Home Assistant holds it
while the base station is in range. To use the app, disable the integration
entry (**Settings → Devices & services → Typhur → ⋮ → Disable**), or
turn off the Bluetooth adapter or proxy near the base station.

### Turn on debug logging

Add this to `configuration.yaml` and restart:

```yaml
logger:
  logs:
    custom_components.typhur_ble: debug
```

Every message to and from the base station is then written to the log as JSON.

### Download diagnostics

On the base station's device page, open the menu (⋮) and choose **Download
diagnostics**. The file contains the most recent status report, the last
reply to a command and the decoded Bluetooth advertisement, with account IDs
and serial numbers removed. Attaching it to an issue is very helpful.

## Contributing

Bug reports, diagnostics from other models, and pull requests are welcome.

### Running the tests

The protocol and zstd modules don't depend on Home Assistant, so the tests
run with plain `pytest` on Python 3.12 or newer:

```sh
pip install pytest
python -m pytest tests/
```

The tests that compare against the reference zstd encoder run only when the
`zstd` command-line tool is installed.

### Trying a base station without Home Assistant

`tools/cook.py` shows the status of a base station and controls it from a
computer with Bluetooth, using the same code as the integration. It is useful
for testing other models. The base station accepts one Bluetooth connection at
a time, so first disable its entry in Home Assistant and turn off Bluetooth on
your phone. Then, with [uv](https://docs.astral.sh/uv/) installed:

```sh
uv run tools/cook.py session
```

`session` keeps one connection open, shows the status live and takes typed
commands such as `start 56`, `target 60`, `stop` and `set volume low`. Type
`help` for all of them, or run `uv run tools/cook.py --help` for single
commands.

The tool never pairs. If the base station was paired with Home Assistant rather
than set up in the Typhur app, put the ID it was paired with in the environment
variable `TYPHUR_USER_ID`. It is the `user_id` of the Typhur entry in
`.storage/core.config_entries` in Home Assistant's configuration folder. That
file also holds passwords and tokens of other integrations, so don't share it.

The messages are added to `typhur.log`, with account IDs, serial numbers and
cook IDs masked. Look through it before you attach it to an issue.

### Releasing (maintainers)

1. Set `version` in `custom_components/typhur_ble/manifest.json` to the
   new version (for example `0.2.0`) and commit it.
2. Create a GitHub release with the matching tag (`v0.2.0`). A tag alone is
   not enough: Marketplace and HACS read the latest published release.

The release workflow fails if the tag and the manifest version differ.
Otherwise it attaches `typhur_ble.zip` to the release, which Marketplace
and HACS install.

## How it works

The base station is built on an Espressif chip and speaks Espressif's
BluFi protocol with encryption turned off. The integration:

1. Connects to the base station and subscribes to notifications on
   characteristic `0xFF02`.
2. Sends `BT:apply:trust`, the session start the Typhur app sends. A new
   base station is paired first (`mode: "pair"`, only from the setup or
   reconfigure dialog): it asks you to tap OK, and afterwards accepts direct
   sessions (`mode: "direct"`) from Home Assistant.
   If the base station was set up in the Typhur app, it names that account
   when refusing a direct session, and the integration uses that ID instead.
3. Sends `device:status:request`. The base station replies with
   `<model>:status:report` messages holding the probe readings, and pushes more on
   its own.
4. Sends a command when you control a cook or change a setting, and waits up to
   10 seconds for the base station to report the change. For a setting that its
   reports leave out, the base station's "success" reply has to do.

Each message is JSON, zstd-compressed and wrapped with two CRC-16 checksums.
The integration decompresses with Python's built-in `compression.zstd` when
it's available, then the `zstandard` package if installed, and otherwise
with a small zstd decoder bundled in the integration.

## Credits

[ha-typhur-sync-gold-ble](https://github.com/miguelcaravantes/ha-typhur-sync-gold-ble)
by miguelcaravantes tested the protocol on WT01, WT03, WT04, WT05 and WT10
bases. This integration relies on what it found: the advertised names, that
the trust reply names the owning account, and that bases shorten the command
IDs they echo back.

## License

Released under the [MIT License](LICENSE).
