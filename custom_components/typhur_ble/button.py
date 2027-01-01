"""Buttons for Typhur probes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from bleak.exc import BleakError

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import TyphurConfigEntry
from .device import TyphurBase
from .entity import TyphurProbeEntity, probe_slots
from .errors import cook_errors
from .protocol import ACTIVE_COOKING_STATES, ProbeStatus

# Sends <MODEL>:probe:search: asks the base to re-scan for / reconnect to the
# probe. Confirmed on a WT10 base (firmware 24): after a press the probe reports
# "searching", then settles on its real state ("cooking", "charged", etc). The Typhur app sends the same
# command for every model, but only the WT10 has been tested with this button.
RECONNECT_PROBE = ButtonEntityDescription(
    key="reconnect",
    translation_key="probe_reconnect",
    entity_category=EntityCategory.CONFIG,
)


@dataclass(frozen=True, kw_only=True)
class TyphurCookButtonDescription(ButtonEntityDescription):
    press_fn: Callable[[TyphurBase, int], Awaitable[None]]
    available_fn: Callable[[ProbeStatus], bool]


COOK_BUTTONS = (
    TyphurCookButtonDescription(
        key="start",
        translation_key="probe_start",
        press_fn=lambda base, slot: base.start_next_cook(slot),
        available_fn=lambda p: True,
    ),
    TyphurCookButtonDescription(
        key="taken_out",
        translation_key="probe_taken_out",
        press_fn=lambda base, slot: base.begin_resting(slot),
        available_fn=lambda p: p.cooking_state == "remove",
    ),
    TyphurCookButtonDescription(
        key="stop",
        translation_key="probe_stop",
        press_fn=lambda base, slot: base.stop_cook(slot),
        available_fn=lambda p: p.cooking_state in ACTIVE_COOKING_STATES,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TyphurConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    entities: list[ButtonEntity] = []
    for slot in probe_slots(coordinator.base):
        entities.append(TyphurReconnectProbeButton(coordinator, RECONNECT_PROBE, slot))
        entities += [TyphurCookButton(coordinator, d, slot) for d in COOK_BUTTONS]
    async_add_entities(entities)


class TyphurReconnectProbeButton(TyphurProbeEntity, ButtonEntity):
    async def async_press(self) -> None:
        probe = self.probe
        if probe is None or probe.color is None:
            raise HomeAssistantError(f"Probe {self.slot} hasn't been reported by the base")
        try:
            await self.base.reconnect_probe(probe.color)
        except (BleakError, TimeoutError) as err:
            raise HomeAssistantError(f"Couldn't reach the base: {err}") from err


class TyphurCookButton(TyphurProbeEntity, ButtonEntity):
    entity_description: TyphurCookButtonDescription

    @property
    def available(self) -> bool:
        return super().available and self.entity_description.available_fn(self.probe)

    async def async_press(self) -> None:
        with cook_errors(self.hass, self.slot):
            await self.entity_description.press_fn(self.base, self.slot)
