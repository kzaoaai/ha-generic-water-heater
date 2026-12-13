"""Select platform for Generic Water Heater."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import CONF_NAME
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.restore_state import RestoreEntity

from . import (
    name_heater_entity,
    remove_switched_off_entities,
    eco_condition_configured,
    CONF_POWER_SENSOR,
    CONF_ENABLE_LEGIONELLA_SENSOR,
    CONF_HEATER,
    DOMAIN,
    LEGIONELLA_MODE_OFF,
    LEGIONELLA_MODE_ON,
    LEGIONELLA_MODE_UNTIL_DISINFECTED,
    LEGIONELLA_MODE_ASAP,
    LEGIONELLA_MODE_ON_ASAP,
    SMART_ECO_MODE_ALWAYS_ON,
    SMART_ECO_MODE_AUTO_RESUME,
    SMART_ECO_MODE_OFF,
    SMART_ECO_MODE_OFF_UNTIL_TARGET,
    SMART_ECO_MODE_UNTIL_MANUAL,
    async_resolve_heater_device,
    legionella_signal,
    smart_eco_signal,
)

_OPTION_TO_MODE = {
    "Off": SMART_ECO_MODE_OFF,
    "Off until target reached": SMART_ECO_MODE_OFF_UNTIL_TARGET,
    "On until next manual control": SMART_ECO_MODE_UNTIL_MANUAL,
    "Auto Resume after Delay": SMART_ECO_MODE_AUTO_RESUME,
    "Always ON": SMART_ECO_MODE_ALWAYS_ON,
}
_MODE_TO_OPTION = {value: key for key, value in _OPTION_TO_MODE.items()}

# Each label says WHEN it runs (Once / As needed) and whether it waits for the
# Smart Eco condition ("(eco)").
_OPTION_TO_LEGIONELLA = {
    "Off": LEGIONELLA_MODE_OFF,
    "Once": LEGIONELLA_MODE_ASAP,
    "Once (eco)": LEGIONELLA_MODE_UNTIL_DISINFECTED,
    "As needed": LEGIONELLA_MODE_ON_ASAP,
    "As needed (eco)": LEGIONELLA_MODE_ON,
}
_LEGIONELLA_TO_OPTION = {
    value: key for key, value in _OPTION_TO_LEGIONELLA.items()
}
# Labels these options used to carry. A select restores from its own last
# STATE STRING, so without this a rename silently drops the restored value and
# the policy reads Off after an upgrade.
#
# This only covers restore. A service call passing an old label is rejected by
# the select component before this entity sees it, which is why the 4.0.0
# rename is a breaking change for automations.
_LEGACY_LEGIONELLA_OPTIONS = {
    "Until disinfected": LEGIONELLA_MODE_UNTIL_DISINFECTED,
    "On": LEGIONELLA_MODE_ON,
    "Disinfect": LEGIONELLA_MODE_UNTIL_DISINFECTED,
    "Disinfect ASAP": LEGIONELLA_MODE_ASAP,
    "Always ON": LEGIONELLA_MODE_ON,
}


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up Smart Eco select for a config entry."""
    data = {**entry.data, **getattr(entry, "options", {})}

    name = data.get(CONF_NAME)
    heater_entity_id = data.get(CONF_HEATER)

    runtime = hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})
    if runtime.get("smart_eco_mode") is None:
        runtime["smart_eco_mode"] = SMART_ECO_MODE_AUTO_RESUME
    if runtime.get("legionella_mode") is None:
        runtime["legionella_mode"] = LEGIONELLA_MODE_OFF

    device_identifiers, device_has_name = async_resolve_heater_device(
        hass, heater_entity_id, data.get(CONF_POWER_SENSOR)
    )

    entities = []
    if eco_condition_configured(data):
        entities.append(
            GenericWaterHeaterSmartEcoSelect(
                hass=hass,
                entry_id=entry.entry_id,
                name=name,
                runtime=runtime,
                device_identifiers=device_identifiers,
                device_has_name=device_has_name,
            )
        )

    # Gated on the risk sensor, which is what decides when a cycle is done.
    # Without it there is nothing to aim at, and installs that never opted in
    # see no new entity at all.
    if data.get(CONF_ENABLE_LEGIONELLA_SENSOR, False):
        entities.append(
            GenericWaterHeaterLegionellaSelect(
                hass=hass,
                entry_id=entry.entry_id,
                name=name,
                runtime=runtime,
                device_identifiers=device_identifiers,
                device_has_name=device_has_name,
            )
        )
    else:
        # Gone with the sensor (wh-31); the heater drops the policy itself.
        remove_switched_off_entities(
            hass, entry.entry_id, "select", [f"{DOMAIN}_{entry.entry_id}_legionella_select"]
        )

    if entities:
        async_add_entities(entities)


class GenericWaterHeaterSmartEcoSelect(SelectEntity, RestoreEntity):
    """Select Smart Eco policy behavior."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Smart Eco Mode"
    _attr_options = list(_OPTION_TO_MODE.keys())

    def __init__(
        self,
        hass,
        entry_id: str,
        name: str | None,
        runtime: dict,
        device_identifiers,
        device_has_name: bool = False,
    ):
        """Initialize Smart Eco select."""
        self.hass = hass
        self._entry_id = entry_id
        self._runtime = runtime
        self._device_identifiers = device_identifiers
        self._attr_unique_id = f"{DOMAIN}_{entry_id}_smart_eco_select"

        # Spell the name out unless the device can supply one. See
        # async_resolve_heater_device.
        name_heater_entity(self, "select", name, "Smart Eco Mode", device_has_name)

    @property
    def current_option(self) -> str:
        """Return the currently selected Smart Eco mode."""
        mode = self._runtime.get("smart_eco_mode", SMART_ECO_MODE_OFF)
        return _MODE_TO_OPTION.get(mode, "Off")

    @property
    def device_info(self):
        """Return device information for device registry."""
        if self._device_identifiers:
            return {"identifiers": self._device_identifiers}

        return {"identifiers": {(DOMAIN, self._entry_id)}}

    async def async_added_to_hass(self) -> None:
        """Restore state and subscribe to Smart Eco updates."""
        await super().async_added_to_hass()

        # The heater owns the mode and restores it from its own history; this
        # restore is only a fallback for a heater that had none.
        # "smart_eco_restored" is absent until the heater has looked.
        heater_restored = self._runtime.get("smart_eco_restored")
        if (
            heater_restored is not True
            and (old_state := await self.async_get_last_state()) is not None
            and old_state.state in _OPTION_TO_MODE
        ):
            mode = _OPTION_TO_MODE[old_state.state]
            self._runtime["smart_eco_mode"] = mode
            heater = self._runtime.get("water_heater_entity")
            if heater_restored is False and heater is not None:
                heater.adopt_restored_smart_eco_mode(mode)

        self._runtime["smart_eco_select_entity"] = self
        self.async_on_remove(lambda: self._runtime.pop("smart_eco_select_entity", None))

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                smart_eco_signal(self._entry_id),
                self._async_handle_smart_eco_signal,
            )
        )

    async def async_select_option(self, option: str) -> None:
        """Handle user selecting a Smart Eco mode."""
        mode = _OPTION_TO_MODE[option]
        self._runtime["smart_eco_mode"] = mode

        wh_entity = self._runtime.get("water_heater_entity")
        if wh_entity is not None and hasattr(wh_entity, "async_set_smart_eco_mode"):
            await wh_entity.async_set_smart_eco_mode(mode, source="smart_eco_select")

        self.schedule_update_ha_state()

    def _async_handle_smart_eco_signal(self, _payload) -> None:
        """Handle dispatcher updates from the water heater entity."""
        self.schedule_update_ha_state()


class GenericWaterHeaterLegionellaSelect(SelectEntity, RestoreEntity):
    """Choose whether this tank chases a disinfection cycle.

    "Until disinfected" is a one-shot: it runs a single cycle and clears itself,
    so nothing ever starts again without a person asking. "On" is a standing
    policy that re-runs every time the interval lapses.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_name = "Legionella Disinfection"
    _attr_icon = "mdi:virus"
    _attr_options = list(_OPTION_TO_LEGIONELLA.keys())

    def __init__(
        self,
        hass,
        entry_id: str,
        name: str | None,
        runtime: dict,
        device_identifiers,
        device_has_name: bool = False,
    ):
        """Initialize the disinfection policy select."""
        self.hass = hass
        self._entry_id = entry_id
        self._runtime = runtime
        self._device_identifiers = device_identifiers
        self._attr_unique_id = f"{DOMAIN}_{entry_id}_legionella_select"

        # Spell the name out unless the device can supply one. See
        # async_resolve_heater_device.
        name_heater_entity(self, "select", name, "Legionella Disinfection", device_has_name)

    @property
    def current_option(self) -> str:
        """Return the selected disinfection policy."""
        mode = self._runtime.get("legionella_mode", LEGIONELLA_MODE_OFF)
        return _LEGIONELLA_TO_OPTION.get(mode, "Off")

    @property
    def device_info(self):
        """Return device information for device registry."""
        if self._device_identifiers:
            return {"identifiers": self._device_identifiers}

        return {"identifiers": {(DOMAIN, self._entry_id)}}

    async def async_added_to_hass(self) -> None:
        """Restore the policy and subscribe to updates from the water heater."""
        await super().async_added_to_hass()

        # Both this entity and the water heater persist the policy and restore
        # it independently. The water heater is authoritative, because it also
        # owns whether a cycle is actually in flight -- so only seed from our
        # own history when it restored none. "legionella_restored" is absent
        # until the heater has looked, False if it found nothing. Since 2026.x
        # the platforms set up in either order, so both cases happen.
        heater_restored = self._runtime.get("legionella_restored")
        if not heater_restored:
            if (old_state := await self.async_get_last_state()) is not None:
                restored = _OPTION_TO_LEGIONELLA.get(
                    old_state.state
                ) or _LEGACY_LEGIONELLA_OPTIONS.get(old_state.state)
                if restored is not None:
                    self._runtime["legionella_mode"] = restored
                    wh_entity = self._runtime.get("water_heater_entity")
                    if heater_restored is False and wh_entity is not None:
                        wh_entity.adopt_restored_legionella_mode(restored)

        self._runtime["legionella_select_entity"] = self
        self.async_on_remove(
            lambda: self._runtime.pop("legionella_select_entity", None)
        )

        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                legionella_signal(self._entry_id),
                self._async_handle_legionella_signal,
            )
        )

    async def async_select_option(self, option: str) -> None:
        """Handle a person choosing a disinfection policy."""
        mode = _OPTION_TO_LEGIONELLA[option]
        self._runtime["legionella_mode"] = mode

        wh_entity = self._runtime.get("water_heater_entity")
        if wh_entity is not None and hasattr(wh_entity, "async_set_legionella_mode"):
            await wh_entity.async_set_legionella_mode(
                mode, source="legionella_select"
            )

        self.schedule_update_ha_state()

    def _async_handle_legionella_signal(self, _payload) -> None:
        """Handle the water heater clearing the policy after a cycle."""
        self.schedule_update_ha_state()
