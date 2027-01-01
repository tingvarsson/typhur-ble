"""Actions that start, change, rest and stop a probe's cook."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, ATTR_MODE, UnitOfTemperature
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import DOMAIN, KEY_COOKING_STATE
from .device import TyphurBase
from .entity import probe_slots, probe_unique_id
from .errors import cook_errors
from .protocol import COOKING_MODES, DEFAULT_COOKING_MODE

_LOGGER = logging.getLogger(__name__)

ATTR_TARGET_TEMPERATURE = "target_temperature"

_TARGET = {vol.Required(ATTR_TARGET_TEMPERATURE): vol.Coerce(float)}
_MODE = {vol.Optional(ATTR_MODE, default=DEFAULT_COOKING_MODE): vol.In(COOKING_MODES)}


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    def fahrenheit(data: dict[str, Any]) -> float:
        return TemperatureConverter.convert(
            data[ATTR_TARGET_TEMPERATURE],
            hass.config.units.temperature_unit,
            UnitOfTemperature.FAHRENHEIT,
        )

    def register(
        name: str,
        fields: dict[vol.Marker, Any],
        command: Callable[[TyphurBase, int, dict[str, Any]], Awaitable[Any]],
    ) -> None:
        async def handle(call: ServiceCall) -> None:
            # Look up every probe first, so that a wrong entity stops it all.
            probes = [_probe(hass, entity) for entity in dict.fromkeys(call.data[ATTR_ENTITY_ID])]
            # One probe's failure mustn't keep another's cook from being stopped.
            errors: list[HomeAssistantError] = []
            for base, slot in probes:
                try:
                    with cook_errors(hass, slot):
                        await command(base, slot, call.data)
                except HomeAssistantError as err:
                    errors.append(err)
            if errors:
                for err in errors[1:]:
                    _LOGGER.warning("%s.%s also failed: %s", DOMAIN, name, err)
                raise errors[0]

        entities = vol.All(cv.entity_ids, vol.Length(min=1))
        schema = vol.Schema({vol.Required(ATTR_ENTITY_ID): entities, **fields})
        hass.services.async_register(DOMAIN, name, handle, schema)

    register(
        "start_cook",
        {**_TARGET, **_MODE},
        lambda base, slot, data: base.start_cook(slot, data[ATTR_MODE], fahrenheit(data)),
    )
    register(
        "change_target",
        _TARGET,
        lambda base, slot, data: base.change_target(slot, fahrenheit(data)),
    )
    register("begin_resting", {}, lambda base, slot, _data: base.begin_resting(slot))
    register("stop_cook", {}, lambda base, slot, _data: base.stop_cook(slot))


def _probe(hass: HomeAssistant, entity_id: str) -> tuple[TyphurBase, int]:
    """The connected base and the probe number that a probe's state sensor is about."""

    def error(kind: type[HomeAssistantError], key: str) -> HomeAssistantError:
        return kind(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={"entity": entity_id},
        )

    entity = er.async_get(hass).async_get(entity_id)
    if entity is None or entity.platform != DOMAIN or entity.config_entry_id is None:
        raise error(ServiceValidationError, "not_a_probe_state")
    entry = hass.config_entries.async_get_entry(entity.config_entry_id)
    if entry is None or entry.state is not ConfigEntryState.LOADED:
        raise error(ServiceValidationError, "base_not_loaded")
    base: TyphurBase = entry.runtime_data.base
    for slot in probe_slots(base):
        if entity.unique_id == probe_unique_id(base, slot, KEY_COOKING_STATE):
            break
    else:
        raise error(ServiceValidationError, "not_a_probe_state")
    if not base.connected:
        raise error(HomeAssistantError, "not_connected")
    return base, slot
