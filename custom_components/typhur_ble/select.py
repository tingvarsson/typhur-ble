"""Choices: the mode of each probe's cook, and the settings of the base."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from . import TyphurConfigEntry
from .const import DOMAIN
from .entity import TyphurEntity, TyphurProbeEntity, base_unique_id, probe_slots
from .errors import cook_errors, setting_errors
from .protocol import COOKING_MODES, SETTINGS

MODE = SelectEntityDescription(
    key="mode",
    translation_key="probe_mode",
    options=list(COOKING_MODES),
)
SETTING_SELECTS = tuple(
    SelectEntityDescription(
        key=key,
        translation_key=key,
        options=list(setting.options),
        entity_category=EntityCategory.CONFIG,
    )
    for key, setting in SETTINGS.items()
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

    base = coordinator.base
    registry = er.async_get(hass)
    missing = {description.key: description for description in SETTING_SELECTS}

    def known(key: str) -> bool:
        """Whether the base reports the setting, or did before a restart."""
        return key in base.settings or bool(
            registry.async_get_entity_id("select", DOMAIN, base_unique_id(base, key))
        )

    @callback
    def add_settings() -> None:
        if keys := [key for key in missing if known(key)]:
            async_add_entities(TyphurSettingSelect(coordinator, missing.pop(key)) for key in keys)

    add_settings()
    entry.async_on_unload(base.add_listener(add_settings))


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


class TyphurSettingSelect(TyphurEntity, SelectEntity):
    """A setting of the base station."""

    @property
    def available(self) -> bool:
        return super().available and self.entity_description.key in self.base.settings

    @property
    def current_option(self) -> str | None:
        return self.base.settings.get(self.entity_description.key)

    async def async_select_option(self, option: str) -> None:
        with setting_errors():
            await self.base.change_setting(self.entity_description.key, option)
