"""The target temperature of each probe's cook."""

from __future__ import annotations

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from . import TyphurConfigEntry
from .entity import TyphurProbeEntity, probe_slots
from .errors import cook_errors
from .protocol import MAX_TARGET, MIN_TARGET

TARGET = NumberEntityDescription(
    key="target",
    translation_key="probe_target",
    device_class=NumberDeviceClass.TEMPERATURE,
    native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
    native_min_value=MIN_TARGET,
    native_max_value=MAX_TARGET,
    native_step=0.5,
    mode=NumberMode.BOX,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TyphurConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        TyphurTargetNumber(coordinator, TARGET, slot) for slot in probe_slots(coordinator.base)
    )


class TyphurTargetNumber(TyphurProbeEntity, RestoreEntity, NumberEntity):
    """The running cook's target, otherwise the target for the next one."""

    @property
    def native_value(self) -> float | None:
        return self.base.shown_target(self.slot)

    async def async_set_native_value(self, value: float) -> None:
        with cook_errors(self.hass, self.slot):
            await self.base.set_target(self.slot, value)

    # Saved apart from the state, which can be a running cook's target.
    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        return RestoredExtraData({"next_target": self.base.next_cook(self.slot).target})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if data := await self.async_get_last_extra_data():
            self.base.next_cook(self.slot).target = data.as_dict().get("next_target")
