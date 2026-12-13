"""wh-12, sixth review: a ridden surplus was published as `surplus_active`,
which a restart restores as a carried surplus. It is published False."""
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from tests.test_eco_inputs import set_state, setup_inputs, switch_on
from tests.test_integration_setup import (  # noqa: F401
    PV_EXCESS, TRIGGER, UPSTAIRS_SENSOR, UPSTAIRS_SWITCH, auto_enable_custom_integrations, world,
)
from tests.test_restart_boost import restarted, relay, finish_starting

UPSTAIRS = "water_heater.upstairs"


@pytest.mark.parametrize("dropout", [0, 90])
async def test_published_surplus_during_ride(hass, world, dropout):  # noqa: F811
    with freeze_time(TRIGGER) as frozen:
        await setup_inputs(hass, utility=False, temperature="55",
                           boost=61.0, eco_input_dropout_seconds=dropout)
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": "switch.upstairs_boost_use_pv_excess"}, blocking=True)
        await hass.async_block_till_done()
        await set_state(hass, PV_EXCESS, STATE_ON)
        assert switch_on(hass)
        await set_state(hass, PV_EXCESS, STATE_UNAVAILABLE)
        frozen.tick(timedelta(seconds=5))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        attrs = dict(hass.states.get(UPSTAIRS).attributes)
        assert attrs.get("surplus_active") is False, (
            f"dropout={dropout}: an unavailable surplus published as surplus_active=True"
        )
