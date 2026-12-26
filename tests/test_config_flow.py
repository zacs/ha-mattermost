"""Tests for custom_components.mattermost.config_flow."""

from __future__ import annotations

import pytest
from aioresponses import aioresponses
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mattermost.const import DOMAIN

from .conftest import TEST_CHANNEL, TEST_TOKEN, TEST_URL

PING_URL = f"{TEST_URL}/api/v4/system/ping"
USERS_ME_URL = f"{TEST_URL}/api/v4/users/me"


def _mock_successful_connect(mocked: aioresponses) -> None:
    _mock_successful_connect_for(mocked, TEST_URL)


async def test_user_flow_creates_entry_with_host_title(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == FlowResultType.FORM

    with aioresponses() as mocked:
        _mock_successful_connect(mocked)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "url": TEST_URL,
                "api_key": TEST_TOKEN,
                "default_channel": TEST_CHANNEL,
            },
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Mattermost (mattermost.example.com)"


async def test_duplicate_unique_id_aborts(hass, mock_config_entry):
    mock_config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with aioresponses() as mocked:
        _mock_successful_connect(mocked)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "url": TEST_URL,
                "api_key": TEST_TOKEN,
                "default_channel": TEST_CHANNEL,
            },
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reconfigure_updates_data_and_reloads(hass, mock_config_entry):
    mock_config_entry.add_to_hass(hass)

    result = await mock_config_entry.start_reconfigure_flow(hass)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    new_channel = "alerts"
    with aioresponses() as mocked:
        _mock_successful_connect(mocked)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "url": TEST_URL,
                "api_key": TEST_TOKEN,
                "default_channel": new_channel,
            },
        )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"

    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    assert entries[0].data["default_channel"] == new_channel


async def _reconfigure(hass, entry, url: str, token: str):
    """Run the reconfigure flow for an entry against a reachable server."""
    result = await entry.start_reconfigure_flow(hass)
    with aioresponses() as mocked:
        _mock_successful_connect_for(mocked, url)
        return await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"url": url, "api_key": token, "default_channel": TEST_CHANNEL},
        )


async def test_reconfigure_can_change_server_url(hass, mock_config_entry):
    mock_config_entry.add_to_hass(hass)
    new_url = "https://different.example.com"

    result = await _reconfigure(hass, mock_config_entry, new_url, TEST_TOKEN)

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert mock_config_entry.data["url"] == new_url
    assert mock_config_entry.unique_id == f"{new_url}_{TEST_TOKEN[:8]}"
    assert mock_config_entry.title == "Mattermost (different.example.com)"


async def test_reconfigure_can_rotate_token(hass, mock_config_entry):
    mock_config_entry.add_to_hass(hass)
    new_token = "rotated-token-0987654321"

    result = await _reconfigure(hass, mock_config_entry, TEST_URL, new_token)

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert mock_config_entry.data["api_key"] == new_token
    assert mock_config_entry.unique_id == f"{TEST_URL}_{new_token[:8]}"


async def test_reconfigure_keeps_custom_title(hass, mock_config_entry):
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_config_entry, title="Work chat")

    await _reconfigure(
        hass, mock_config_entry, "https://different.example.com", TEST_TOKEN
    )

    assert mock_config_entry.title == "Work chat"


async def test_reconfigure_onto_another_entry_aborts(hass, mock_config_entry):
    mock_config_entry.add_to_hass(hass)
    other_url = "https://different.example.com"
    MockConfigEntry(
        domain=DOMAIN,
        data={
            "url": other_url,
            "api_key": TEST_TOKEN,
            "default_channel": TEST_CHANNEL,
        },
        unique_id=f"{other_url}_{TEST_TOKEN[:8]}",
    ).add_to_hass(hass)

    result = await _reconfigure(hass, mock_config_entry, other_url, TEST_TOKEN)

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert mock_config_entry.data["url"] == TEST_URL


@pytest.mark.parametrize("is_reconfigure", [False, True])
async def test_cannot_connect_error(hass, mock_config_entry, is_reconfigure):
    if is_reconfigure:
        mock_config_entry.add_to_hass(hass)
        result = await mock_config_entry.start_reconfigure_flow(hass)
    else:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )

    with aioresponses() as mocked:
        mocked.get(PING_URL, status=500, body="down")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "url": TEST_URL,
                "api_key": TEST_TOKEN,
                "default_channel": TEST_CHANNEL,
            },
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "cannot_connect"


@pytest.mark.parametrize("is_reconfigure", [False, True])
async def test_invalid_auth_error(hass, mock_config_entry, is_reconfigure):
    if is_reconfigure:
        mock_config_entry.add_to_hass(hass)
        result = await mock_config_entry.start_reconfigure_flow(hass)
    else:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )

    with aioresponses() as mocked:
        mocked.get(PING_URL, status=200, payload={})
        # Mattermost 11 answers 200 here whatever the token, so it proves nothing.
        mocked.get(f"{TEST_URL}/api/v4/config/client", status=200, payload={})
        mocked.get(USERS_ME_URL, status=401, body="unauthorized")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "url": TEST_URL,
                "api_key": "mistyped-token",
                "default_channel": TEST_CHANNEL,
            },
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "invalid_auth"
    if is_reconfigure:
        # A mistyped token must not replace the working one.
        assert mock_config_entry.data["api_key"] == TEST_TOKEN


@pytest.mark.parametrize(
    "response",
    [
        {"status": 500, "body": "oops"},
        {"status": 200, "body": "<html>login</html>", "content_type": "text/html"},
        {"status": 200, "payload": {}},
    ],
    ids=["server-error", "not-json", "no-user"],
)
async def test_unverifiable_token_is_not_accepted(hass, response):
    """Anything but the bot's own user record leaves the token unproven."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with aioresponses() as mocked:
        mocked.get(PING_URL, status=200, payload={})
        mocked.get(USERS_ME_URL, **response)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "url": TEST_URL,
                "api_key": TEST_TOKEN,
                "default_channel": TEST_CHANNEL,
            },
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"]["base"] == "cannot_connect"


async def test_two_entries_get_distinguishable_titles(hass):
    with aioresponses() as mocked:
        _mock_successful_connect_for(mocked, "https://mm-one.example.com")
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "url": "https://mm-one.example.com",
                "api_key": TEST_TOKEN,
                "default_channel": TEST_CHANNEL,
            },
        )
    assert result["title"] == "Mattermost (mm-one.example.com)"

    with aioresponses() as mocked:
        _mock_successful_connect_for(mocked, "https://mm-two.example.com")
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "url": "https://mm-two.example.com",
                "api_key": TEST_TOKEN,
                "default_channel": TEST_CHANNEL,
            },
        )
    assert result["title"] == "Mattermost (mm-two.example.com)"

    entries = hass.config_entries.async_entries(DOMAIN)
    assert {e.title for e in entries} == {
        "Mattermost (mm-one.example.com)",
        "Mattermost (mm-two.example.com)",
    }


def _mock_successful_connect_for(mocked: aioresponses, base_url: str) -> None:
    mocked.get(f"{base_url}/api/v4/system/ping", status=200, payload={})
    mocked.get(f"{base_url}/api/v4/users/me", status=200, payload={"id": "bot-id"})
