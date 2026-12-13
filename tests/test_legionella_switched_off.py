"""wh-31: switching the legionella sensor off ends the policy and its cycle.

The policy select exists only beside the sensor, and it is the policy's only
control. The heater restored the policy and any running cycle from its own
attributes and forced the policy Off only on a Fahrenheit system, so after
an owner unticked the sensor a cycle held performance with nothing able to
complete or stop it until the 3-day give-up (reproduced in the 2026-11-16
re-check, ext1116-17). The select and the four sensors also stayed in the
registry, listed as no longer provided.
"""

from freezegun import freeze_time
from homeassistant.components.water_heater import STATE_ELECTRIC, STATE_PERFORMANCE
from homeassistant.helpers import entity_registry as er

from custom_components.generic_water_heater import (
    CONF_ENABLE_LEGIONELLA_SENSOR,
    LEGIONELLA_MODE_ASAP,
    LEGIONELLA_MODE_OFF,
)
from tests.test_disinfection import SELECT, choose, setup_with_policy
from tests.test_integration_setup import (  # noqa: F401  (fixtures)
    TRIGGER,
    auto_enable_custom_integrations,
    entities,
    world,
)
from tests.test_legionella_entities import DAYS_UNTIL, PROGRESS, RISK

DUE = "sensor.upstairs_disinfection_due"
UPSTAIRS = "water_heater.upstairs"
LEGIONELLA_ENTITIES = (SELECT, RISK, DAYS_UNTIL, DUE, PROGRESS)


async def set_sensor(hass, entry, enabled):
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_ENABLE_LEGIONELLA_SENSOR: enabled}
    )
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_running_cycle_ends_when_the_sensor_is_switched_off(hass, world):  # noqa: F811
    with freeze_time(TRIGGER):
        upstairs_entry, _ = await setup_with_policy(hass)
        registry = er.async_get(hass)
        for entity_id in LEGIONELLA_ENTITIES:
            assert registry.async_get(entity_id) is not None, f"test premise: {entity_id}"
        await choose(hass, "Once")
        assert entities(hass)["Upstairs"]._disinfecting, "test premise: a cycle runs"
        assert hass.states.get(UPSTAIRS).state == STATE_PERFORMANCE, "test premise"

        await set_sensor(hass, upstairs_entry, False)

        upstairs = entities(hass)["Upstairs"]
        assert not upstairs._disinfecting
        assert upstairs._legionella_mode == LEGIONELLA_MODE_OFF
        assert hass.states.get(UPSTAIRS).state == STATE_ELECTRIC, (
            "the cycle's performance outlived the sensor"
        )
        for entity_id in LEGIONELLA_ENTITIES:
            assert registry.async_get(entity_id) is None, f"{entity_id} left behind"


async def test_no_policy_can_be_set_without_the_sensor(hass, world):  # noqa: F811
    """Defence behind the missing select: the heater refuses one itself."""
    with freeze_time(TRIGGER):
        upstairs_entry, _ = await setup_with_policy(hass)
        await set_sensor(hass, upstairs_entry, False)
        upstairs = entities(hass)["Upstairs"]
        await upstairs.async_set_legionella_mode(LEGIONELLA_MODE_ASAP, "test")
        await hass.async_block_till_done()
        assert upstairs._legionella_mode == LEGIONELLA_MODE_OFF
        assert not upstairs._disinfecting


async def test_switching_it_back_on_brings_the_same_entities_back(hass, world):  # noqa: F811
    """Guard: passes on the commit before. The ids are suggested from the heater."""
    with freeze_time(TRIGGER):
        upstairs_entry, _ = await setup_with_policy(hass)
        await set_sensor(hass, upstairs_entry, False)
        await set_sensor(hass, upstairs_entry, True)
        for entity_id in LEGIONELLA_ENTITIES:
            assert hass.states.get(entity_id) is not None, f"{entity_id} came back renamed"
        assert hass.states.get(SELECT).state == "Off"


async def test_a_give_up_repair_goes_with_the_sensor(hass, world):  # noqa: F811
    """Review of wh-31: it cleared only on a new cycle or a policy change."""
    from homeassistant.helpers import issue_registry as ir

    from custom_components.generic_water_heater import DOMAIN

    with freeze_time(TRIGGER):
        upstairs_entry, _ = await setup_with_policy(hass)
        issue_id = f"disinfection_gave_up_{upstairs_entry.entry_id}"
        ir.async_create_issue(
            hass, DOMAIN, issue_id, is_fixable=False,
            severity=ir.IssueSeverity.WARNING, translation_key="disinfection_gave_up",
        )
        await set_sensor(hass, upstairs_entry, False)
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
