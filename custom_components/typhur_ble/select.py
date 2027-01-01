"""The mode of each probe's cook."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from . import TyphurConfigEntry
from .entity import TyphurProbeEntity, probe_slots
from .errors import cook_errors
from .protocol import COOKING_MODES

MODE = SelectEntityDescription(
    key="mode",
    translation_key="probe_mode",
    options=list(COOKING_MODES),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TyphurConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        TyphurModeSelect(coordinator, MODE, slot) for slot in probe_slots(coordinator.base)
    )


class TyphurModeSelect(TyphurProbeEntity, RestoreEntity, SelectEntity):
    """The running cook's mode, otherwise the mode for the next one."""

    @property
    def current_option(self) -> str | None:
        return self.base.shown_mode(self.slot)

    async def async_select_option(self, option: str) -> None:
        with cook_errors(self.hass, self.slot):
            self.base.set_mode(self.slot, option)

    # Saved apart from the state, which can be a running cook's mode.
    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        return RestoredExtraData({"next_mode": self.base.next_cook(self.slot).mode})

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if data := await self.async_get_last_extra_data():
            mode = data.as_dict().get("next_mode")
            if mode in COOKING_MODES:
                self.base.next_cook(self.slot).mode = mode
