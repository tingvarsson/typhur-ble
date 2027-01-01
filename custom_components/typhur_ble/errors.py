"""Failed commands as Home Assistant errors, in the user's language and unit."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import DOMAIN
from .device import (
    CommandError,
    CommandRefused,
    ConnectionLost,
    CookAlreadyActive,
    CookDetailsUnknown,
    CookIdUnknown,
    CookStateUnknown,
    ModeFixed,
    NoAnswer,
    NoEffect,
    NoTargetChosen,
    NotCooking,
    NotInRemove,
    OtherTarget,
    ProbeNotReady,
    TargetNotAccepted,
)
from .protocol import MAX_TARGET, MIN_TARGET

# ServiceValidationError is for what the user can put right, and isn't logged
# as a fault.
_COOK_ERRORS: dict[type[CommandError], tuple[type[HomeAssistantError], str]] = {
    ProbeNotReady: (ServiceValidationError, "probe_not_ready"),
    TargetNotAccepted: (ServiceValidationError, "target_not_accepted"),
    NoTargetChosen: (ServiceValidationError, "no_target_chosen"),
    ModeFixed: (ServiceValidationError, "mode_fixed"),
    CookStateUnknown: (ServiceValidationError, "cook_state_unknown"),
    CookAlreadyActive: (ServiceValidationError, "cook_already_active"),
    NotCooking: (ServiceValidationError, "not_cooking"),
    NotInRemove: (ServiceValidationError, "not_in_remove"),
    CookIdUnknown: (ServiceValidationError, "cook_not_controllable"),
    CookDetailsUnknown: (ServiceValidationError, "cook_not_controllable"),
    CommandRefused: (HomeAssistantError, "command_refused"),
    NoEffect: (HomeAssistantError, "no_effect"),
    OtherTarget: (HomeAssistantError, "other_target"),
    NoAnswer: (HomeAssistantError, "no_answer"),
    ConnectionLost: (HomeAssistantError, "connection_lost"),
}


def _temperature(hass: HomeAssistant, fahrenheit: float) -> str:
    unit = hass.config.units.temperature_unit
    value = TemperatureConverter.convert(fahrenheit, UnitOfTemperature.FAHRENHEIT, unit)
    return f"{round(value, 1):g} {unit}"


@contextmanager
def cook_errors(hass: HomeAssistant, slot: int) -> Iterator[None]:
    """Raise the errors of a cook command on this probe as Home Assistant errors."""
    try:
        yield
    except CommandError as err:
        error, key = _COOK_ERRORS[type(err)]
        placeholders = {"probe": str(slot)}
        if isinstance(err, TargetNotAccepted):
            placeholders["min"] = _temperature(hass, MIN_TARGET)
            placeholders["max"] = _temperature(hass, MAX_TARGET)
        elif isinstance(err, OtherTarget):
            placeholders["target"] = _temperature(hass, err.target)
        elif isinstance(err, CommandRefused):
            placeholders["reason"] = err.reason or "?"
        raise error(
            translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
        ) from err
