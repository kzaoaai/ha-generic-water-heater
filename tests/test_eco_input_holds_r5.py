"""wh-12, fifth review: a ride whose relay went off with no control pass in
between (our own OFF echo starts none) was never spent, so a utility hold
earned before the dropout survived it and heat started on a utility back for
seconds. The ride is now spent at every switch event that does not read on."""
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from tests.test_eco_inputs import SOURCE, set_state, setup_inputs, switch_on
from tests.test_integration_setup import (  # noqa: F401
    TRIGGER, UPSTAIRS_SENSOR, auto_enable_custom_integrations, world,
)


async def tick(hass, frozen, seconds):
    frozen.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


@pytest.mark.parametrize("dropout", [0, 90])
async def test_hold_not_carried_across_a_ride_the_relay_left(hass, world, dropout):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, surplus=False, temperature="45",
                           utility_hold_seconds=300, eco_input_dropout_seconds=dropout)
        await set_state(hass, SOURCE, "Utility")
        await tick(hass, frozen, 301)
        assert switch_on(hass)                              # held, heating
        await set_state(hass, SOURCE, STATE_UNAVAILABLE)    # inverter entity drops
        await tick(hass, frozen, 5)
        assert switch_on(hass) == bool(dropout)
        await set_state(hass, UPSTAIRS_SENSOR, "54")        # at target: our own OFF
        assert not switch_on(hass)
        await tick(hass, frozen, 20)
        await set_state(hass, SOURCE, "Utility")            # back, just now
        await tick(hass, frozen, 30)
        ons = len(world["turn_on"])
        await set_state(hass, UPSTAIRS_SENSOR, "45")        # a draw, 30 s later
        await tick(hass, frozen, 1)
        assert len(world["turn_on"]) == ons and not switch_on(hass), (
            f"dropout={dropout}: heat started on a utility back for 30 s (hold 300)"
        )
