"""The edilkamin climate integration."""
from __future__ import annotations

import asyncio
import time

import edilkamin as ek
import httpx

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
    FAN_AUTO
)

from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
)

from .const import LOGGER, FAN_SPEED_TO_MODE, DOMAIN, FAN_MODES

# Retry policy for commands sent to the Edilkamin cloud
API_RETRIES = 3
API_RETRY_DELAY = 3  # seconds, multiplied by the attempt number
API_TIMEOUT = 20  # seconds, overall cap for one attempt

PRESET_AUTO = "Auto"
PRESET_1 = "P1"
PRESET_2 = "P2"
PRESET_3 = "P3"
PRESET_4 = "P4"
PRESET_5 = "P5"

PRESET_MODES = [PRESET_AUTO, PRESET_1, PRESET_2, PRESET_3, PRESET_4, PRESET_5]
PRESET_MODE_TO_POWER = {
    "P1": 1,
    "P2": 2,
    "P3": 3,
    "P4": 4,
    "P5": 5
}

PREHEAT = "Preheat"
EXTINCTION = "Extinction"
OFF = "Off"
HEATING = "Heating"

OPERATIONAL_PHASE = {
    0: OFF,
    1: PREHEAT,
    2: HEATING,
    3: EXTINCTION,
    4: OFF
}

power_to_hvac = {
    ek.Power.OFF: HVACMode.OFF,
    ek.Power.ON: HVACMode.HEAT,
}
hvac_mode_to_power = {hvac: power for (power, hvac) in power_to_hvac.items()}

fan_mode_to_speed = {
    mode: speed for (speed, mode) in FAN_SPEED_TO_MODE.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the stove with config flow."""

    name = entry.data[CONF_NAME]
    coordinator = hass.data[DOMAIN]["coordinator"]

    async_add_entities([EdilkaminClimate(coordinator, name)], True)


class EdilkaminClimate(CoordinatorEntity, ClimateEntity):
    """Representation of a stove."""

    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _enable_turn_on_off_backwards_compatibility = False
    _attr_supported_features = (ClimateEntityFeature.TARGET_TEMPERATURE |
                                ClimateEntityFeature.FAN_MODE |
                                ClimateEntityFeature.PRESET_MODE |
                                ClimateEntityFeature.TURN_ON |
                                ClimateEntityFeature.TURN_OFF)
    _attr_fan_modes = FAN_MODES
    _attr_preset_modes = PRESET_MODES

    # Initial values
    _attr_hvac_mode = HVACMode.OFF
    _attr_preset_mode = PRESET_AUTO
    _attr_native_current_temperature = 20.0
    _attr_fan_mode = FAN_AUTO

    def __init__(
        self,
        coordinator,
        name: str,
    ) -> None:
        """Create the Edilkamin Climate entity."""
        super().__init__(coordinator)

        self._mac_address = coordinator.get_mac()
        self._attr_name = name
        self._attr_unique_id = self._mac_address + "_stove"
        self._device_info = {}

        self._attr_device_info = {
            "identifiers": {("edilkamin", self._mac_address)}
        }

        self._attr_extra_state_attributes = {}

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._device_info = self.coordinator.data

        if not self._device_info:
            return

        power = ek.device_info_get_power(self._device_info)
        self._attr_hvac_mode = power_to_hvac[power]
        self._attr_native_target_temperature = \
            ek.device_info_get_target_temperature(self._device_info)
        self._attr_native_current_temperature = (
            ek.device_info_get_environment_temperature(self._device_info)
        )

        fan_speed = \
            self._device_info["nvm"]["user_parameters"]["fan_1_ventilation"]
        self._attr_fan_mode = FAN_SPEED_TO_MODE[fan_speed]

        actual_power = self._device_info["status"]["state"]["actual_power"]
        self._attr_extra_state_attributes["actual_power"] = actual_power
        if self._device_info["nvm"]["user_parameters"]["is_auto"]:
            self._attr_preset_mode = PRESET_AUTO
        else:
            manual_power = \
                self._device_info["nvm"]["user_parameters"]["manual_power"]
            self._attr_preset_mode = PRESET_MODES[manual_power]

        op_phase = self._device_info["status"]["state"]["operational_phase"]
        self._attr_extra_state_attributes["operational_phase"] = \
            OPERATIONAL_PHASE[op_phase]
        self._attr_extra_state_attributes["fan_actual_speed"] = \
            self._device_info["status"]["fans"]["fan_1_speed"]

        self.async_write_ha_state()

    async def _async_api_call(self, func, *args):
        """Await an edilkamin API call, with timeout and retries.

        ``func`` is called as ``func(token, mac_address, *args)``. All the
        commands used here set an absolute value, so retrying is safe even if
        the first request actually reached the stove.
        Raises HomeAssistantError once every attempt has failed.
        """
        # @syncable returns an AsyncDispatch instance, which has no __name__
        target = getattr(func, "async_func", func)
        name = getattr(target, "__name__", repr(func))
        last_err: Exception | None = None
        for attempt in range(1, API_RETRIES + 1):
            started = time.monotonic()
            try:
                await self.coordinator.async_ensure_token()
                # edilkamin >= 1.7: these functions are @syncable, so awaiting
                # them from the event loop runs them natively (no thread, no
                # new event loop). wait_for really cancels a hanging request.
                result = await asyncio.wait_for(
                    func(
                        self.coordinator.get_token(),
                        self._mac_address,
                        *args),
                    timeout=API_TIMEOUT)
                LOGGER.debug(
                    "%s%s OK on attempt %d (%.1fs)",
                    name, args, attempt, time.monotonic() - started)
                return result
            except Exception as err:  # pylint: disable=broad-except
                last_err = err
                LOGGER.warning(
                    "%s%s failed on attempt %d/%d after %.1fs: %r",
                    name, args, attempt, API_RETRIES,
                    time.monotonic() - started, err)
                if attempt < API_RETRIES:
                    if (
                        isinstance(err, httpx.HTTPStatusError)
                        and err.response.status_code in (401, 403)
                    ):
                        # Expired / rejected token: sign in again before retrying
                        try:
                            await self.coordinator.async_renew_token()
                        except Exception as token_err:  # pylint: disable=broad-except
                            LOGGER.warning("Token renewal failed: %r", token_err)
                    await asyncio.sleep(API_RETRY_DELAY * attempt)
        raise HomeAssistantError(
            f"Edilkamin cloud: {name} failed after "
            f"{API_RETRIES} attempts: {last_err!r}") from last_err

    async def async_set_temperature(self, **kwargs) -> None:
        """Set new target temperature."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if not temperature:
            return
        await self._async_api_call(ek.set_target_temperature, temperature)
        await self.coordinator.async_refresh()

    async def async_set_hvac_mode(self, hvac_mode) -> None:
        """Set new target hvac mode."""
        LOGGER.debug("Setting async hvac mode: %s", hvac_mode)
        if hvac_mode not in hvac_mode_to_power:
            LOGGER.warning("Unsupported mode: %s", hvac_mode)
            return
        power = hvac_mode_to_power[hvac_mode]
        await self._async_api_call(ek.set_power, power)
        await self.coordinator.async_refresh()

    async def async_set_fan_mode(self, fan_mode) -> None:
        """Set new target fan mode."""
        LOGGER.debug("Setting async fan mode: %s", fan_mode)

        fan_speed = fan_mode_to_speed[fan_mode]
        payload = {"name": "fan_1_speed", "value": fan_speed}
        await self._async_api_call(ek.mqtt_command, payload)
        await self.coordinator.async_refresh()

    async def async_set_preset_mode(self, preset_mode) -> None:
        """Set new target preset mode."""
        if preset_mode == PRESET_AUTO:
            payload = {"name": "auto_mode", "value": True}
            await self._async_api_call(ek.mqtt_command, payload)
        else:
            payload = {"name": "auto_mode", "value": False}
            await self._async_api_call(ek.mqtt_command, payload)
            await self._async_api_call(
                ek.set_manual_power_level,
                PRESET_MODE_TO_POWER[preset_mode])

        await self.coordinator.async_refresh()

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT)
