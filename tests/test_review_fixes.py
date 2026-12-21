"""Poprawki z przeglądu HACS: losowe id webhooka tylko z LAN, ponowne podanie PIN-u noda, akcje tylko na wpisach noda."""
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.components import webhook
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.sensmos import _entry_data_for_call
from custom_components.sensmos.api import SensmosAuthError
from custom_components.sensmos.const import (
    CONF_HOST,
    CONF_MODE,
    CONF_PIN,
    CONF_WEBHOOK_ID,
    DOMAIN,
    MODE_CLOUD,
    MODE_DATA,
    MODE_NODE,
)
from custom_components.sensmos.webhook import async_remove_node_webhook, async_setup_node_webhook

DEV = "ab12cd34ef56ab12cd34ef56ab12cd34"


def _node_entry(hass, **data):
    e = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DEV,
        title="Sensmos Test",
        data={CONF_MODE: MODE_NODE, CONF_HOST: "192.168.1.50", CONF_PIN: "1111", **data},
    )
    e.add_to_hass(hass)
    return e


async def test_webhook_id_random_stored_and_local_only(hass):
    entry = _node_entry(hass)
    api = AsyncMock()
    with patch("custom_components.sensmos.webhook.get_url", return_value="http://ha.local:8123"), \
         patch.object(webhook, "async_register") as reg:
        wh_id = await async_setup_node_webhook(hass, entry, api, DEV)
    assert DEV[:16] not in wh_id
    assert entry.data[CONF_WEBHOOK_ID] == wh_id
    assert reg.call_args.kwargs.get("local_only") is True
    api.set_integration_url.assert_awaited_once_with(f"http://ha.local:8123/api/webhook/{wh_id}")
    # drugi start wpisu: to samo id
    with patch("custom_components.sensmos.webhook.get_url", return_value="http://ha.local:8123"), \
         patch.object(webhook, "async_register"):
        assert await async_setup_node_webhook(hass, entry, api, DEV) == wh_id
    with patch.object(webhook, "async_unregister") as unreg:
        await async_remove_node_webhook(hass, entry, None, clear_node=False)
    unreg.assert_called_once_with(hass, wh_id)


async def test_webhook_rejects_non_object_body(hass):
    entry = _node_entry(hass)
    with patch("custom_components.sensmos.webhook.get_url", return_value="http://ha.local:8123"), \
         patch.object(webhook, "async_register") as reg:
        await async_setup_node_webhook(hass, entry, AsyncMock(), DEV)
    handler = reg.call_args.args[4]
    events = []
    hass.bus.async_listen("sensmos_event", events.append)

    class Req:
        def __init__(self, body):
            self.body = body

        async def json(self):
            return self.body

    assert (await handler(hass, "x", Req([1, 2]))).status == 400
    assert (await handler(hass, "x", Req("txt"))).status == 400
    assert (await handler(hass, "x", Req({"action": "ws_connected"}))).status == 200
    await hass.async_block_till_done()
    assert len(events) == 1


async def _start_reauth(hass, entry):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=dict(entry.data),
    )


async def test_node_reauth_new_pin(hass):
    entry = _node_entry(hass)
    r = await _start_reauth(hass, entry)
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "reauth_pin"

    with patch("custom_components.sensmos.config_flow.SensmosApi.config",
               side_effect=SensmosAuthError("invalid_pin")):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_PIN: "2222"})
    assert r["type"] is FlowResultType.FORM and r["errors"] == {"base": "invalid_pin"}

    with patch("custom_components.sensmos.config_flow.SensmosApi.config",
               return_value={"device_id": DEV}), \
         patch("custom_components.sensmos.async_setup_entry", return_value=True):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_PIN: " 3333 "})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "reauth_successful"
    assert entry.data[CONF_PIN] == "3333"


async def test_node_reauth_other_node_aborts(hass):
    entry = _node_entry(hass)
    r = await _start_reauth(hass, entry)
    with patch("custom_components.sensmos.config_flow.SensmosApi.config",
               return_value={"device_id": "ffff" + DEV[4:]}):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_PIN: "3333"})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "wrong_node"
    assert entry.data[CONF_PIN] == "1111"


class _Call:
    def __init__(self, data):
        self.data = data


def test_service_ignores_cloud_and_data_entries(hass):
    node = {"api": object(), "device_id": DEV}
    hass.data[DOMAIN] = {
        "c": {"mode": MODE_CLOUD, "cloud": object()},
        "d": {"mode": MODE_DATA, "direct": object()},
        "n": node,
    }
    assert _entry_data_for_call(hass, _Call({})) is node
    assert _entry_data_for_call(hass, _Call({"device_id": DEV[:8]})) is node
    with pytest.raises(ServiceValidationError):
        _entry_data_for_call(hass, _Call({"device_id": "nope"}))
    hass.data[DOMAIN] = {"c": {"mode": MODE_CLOUD}, "d": {"mode": MODE_DATA}}
    with pytest.raises(ServiceValidationError):
        _entry_data_for_call(hass, _Call({}))
