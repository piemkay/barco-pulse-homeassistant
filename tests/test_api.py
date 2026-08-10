"""Tests for the JSON-RPC transport, including property subscriptions."""

from __future__ import annotations

import asyncio
import json

import pytest

from custom_components.barco_pulse.api import BarcoDevice
from custom_components.barco_pulse.exceptions import (
    BarcoApiError,
    BarcoConnectionError,
    BarcoStateError,
)


async def test_request_response_round_trip(device, projector):
    """A request is answered by the background reader, not an inline read."""
    projector.properties["system.state"] = "on"
    projector.start_autoresponder()

    assert await device.get_state() == "on"

    request = projector.writer.requests()[0]
    assert request["method"] == "property.get"
    assert request["params"] == {"property": "system.state"}


async def test_batch_property_get(device, projector):
    """Batched property reads come back as a mapping."""
    projector.properties.update(
        {"system.modelname": "HDR CS", "system.serialnumber": "2590381267"}
    )
    projector.start_autoresponder()

    result = await device.get_properties(
        ["system.modelname", "system.serialnumber"],
    )

    assert result == {"system.modelname": "HDR CS", "system.serialnumber": "2590381267"}


async def test_concurrent_requests_are_correlated(device, projector):
    """Replies are matched by id, so requests may overlap."""
    projector.properties.update({"a.one": 1, "a.two": 2})
    projector.start_autoresponder()

    first, second = await asyncio.gather(
        device.get_property("a.one"),
        device.get_property("a.two"),
    )

    assert (first, second) == (1, 2)


async def test_notification_between_request_and_reply(device, projector):
    """A pushed notification must not be mistaken for a pending reply."""
    received: list[dict] = []
    device.add_property_listener(received.append)

    projector.properties["system.state"] = "ready"
    await device.connect()

    # Push first, then answer the request that follows.
    projector.push({"system.state": "conditioning"})
    projector.start_autoresponder()

    assert await device.get_state() == "ready"
    await asyncio.sleep(0)

    assert received == [{"system.state": "conditioning"}]


async def test_coalesced_messages_are_framed(device, projector):
    """Two JSON objects in one TCP segment are both delivered."""
    received: list[dict] = []
    device.add_property_listener(received.append)
    await device.connect()

    first = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "property.changed",
            "params": {"property": [{"system.state": "on"}]},
        }
    )
    second = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "property.changed",
            "params": {"property": [{"system.targetstate": "standby"}]},
        }
    )
    projector.reader.feed((first + second).encode("utf-8"))
    await asyncio.sleep(0)

    assert received == [{"system.state": "on"}, {"system.targetstate": "standby"}]


async def test_split_message_is_buffered(device, projector):
    """A message split across segments is only dispatched once complete."""
    received: list[dict] = []
    device.add_property_listener(received.append)
    await device.connect()

    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "property.changed",
            "params": {"property": [{"illumination.sources.laser.power": 62.5}]},
        }
    ).encode("utf-8")

    projector.reader.feed(payload[:20])
    await asyncio.sleep(0)
    assert received == []

    projector.reader.feed(payload[20:])
    await asyncio.sleep(0)
    assert received == [{"illumination.sources.laser.power": 62.5}]


async def test_http_framed_response_is_accepted(device, projector):
    """An HTTP header block in front of the payload is skipped."""
    await device.connect()

    async def _respond() -> None:
        while not projector.writer.requests():
            await asyncio.sleep(0)
        request_id = projector.writer.requests()[0]["id"]
        body = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": "standby"})
        projector.reader.feed(
            f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode()
        )

    responder = asyncio.create_task(_respond())
    assert await device.get_state() == "standby"
    await responder


async def test_state_error_is_raised_for_state_dependent_properties(device, projector):
    """Error codes that mean "not available right now" map to BarcoStateError."""
    projector.errors["property.get"] = {"code": -32601, "message": "not found"}
    projector.start_autoresponder()

    with pytest.raises(BarcoStateError):
        await device.get_property("profile.profiles")


async def test_api_error_is_raised_for_other_codes(device, projector):
    """Unrecognised error codes surface as BarcoApiError."""
    projector.errors["property.get"] = {"code": -1, "message": "boom"}
    projector.start_autoresponder()

    with pytest.raises(BarcoApiError):
        await device.get_property("system.state")


async def test_subscribe_records_and_deduplicates(device, projector):
    """Subscribing twice only asks the projector once."""
    projector.start_autoresponder()

    await device.subscribe_properties(["system.state", "system.targetstate"])
    await device.subscribe_properties(["system.state"])

    subscribes = [
        request
        for request in projector.writer.requests()
        if request["method"] == "property.subscribe"
    ]
    assert len(subscribes) == 1
    assert subscribes[0]["params"] == {
        "property": ["system.state", "system.targetstate"]
    }
    assert device.subscriptions == frozenset({"system.state", "system.targetstate"})


async def test_unsubscribe_forgets_properties(device, projector):
    """Unsubscribing drops the name from the remembered set."""
    projector.start_autoresponder()

    await device.subscribe_properties(["system.state"])
    await device.unsubscribe_properties(["system.state"])

    assert device.subscriptions == frozenset()


async def test_reconnect_restores_subscriptions(device, projector):
    """A dropped link must not silently cost us our subscriptions."""
    projector.start_autoresponder()
    await device.subscribe_properties(["system.state"])

    projector.reader.feed_eof()
    await asyncio.sleep(0)
    assert device.connected is False

    projector.properties["system.state"] = "on"
    assert await device.get_state() == "on"

    resubscribes = [
        request
        for request in projector.all_requests()
        if request["method"] == "property.subscribe"
    ]
    assert len(resubscribes) == 2
    assert projector.connections == 2


async def test_disconnect_listener_fires_on_dropped_link(device, projector):
    """Consumers are told when pushed updates stop arriving."""
    dropped: list[bool] = []
    device.add_disconnect_listener(lambda: dropped.append(True))
    await device.connect()

    projector.reader.feed_eof()
    await asyncio.sleep(0)

    assert dropped == [True]


async def test_pending_requests_fail_when_link_drops(device, projector):
    """An in-flight request does not hang forever if the socket dies."""
    await device.connect()
    pending = asyncio.create_task(device.get_state())
    await asyncio.sleep(0)

    projector.reader.feed_eof()

    with pytest.raises(BarcoConnectionError):
        await pending


async def test_listener_removal(device, projector):
    """The remover returned by add_property_listener works."""
    received: list[dict] = []
    remove = device.add_property_listener(received.append)
    await device.connect()

    remove()
    projector.push({"system.state": "on"})
    await asyncio.sleep(0)

    assert received == []


async def test_failing_listener_does_not_break_dispatch(device, projector):
    """One misbehaving listener must not starve the others."""
    received: list[dict] = []

    def _boom(_changes: dict) -> None:
        msg = "listener failure"
        raise RuntimeError(msg)

    device.add_property_listener(_boom)
    device.add_property_listener(received.append)
    await device.connect()

    projector.push({"system.state": "on"})
    await asyncio.sleep(0)

    assert received == [{"system.state": "on"}]


async def test_request_timeout_keeps_connection_until_repeated(device, projector):
    """A single slow reply must not cost us the subscription."""
    device.timeout = 0.01
    projector.silent_methods.add("property.get")
    projector.start_autoresponder()

    with pytest.raises(BarcoConnectionError):
        await device.get_state()

    assert device.connected is True


async def test_repeated_timeouts_rebuild_the_connection(device, projector):
    """A wedged socket is eventually torn down so it can be rebuilt."""
    device.timeout = 0.01
    projector.silent_methods.add("property.get")
    projector.start_autoresponder()

    for _ in range(3):
        with pytest.raises(BarcoConnectionError):
            await device.get_state()

    assert device.connected is False


async def test_write_failure_disconnects(device, projector):
    """A socket error on write tears the connection down."""
    await device.connect()
    projector.writer.fail_on_write = True

    with pytest.raises(BarcoConnectionError):
        await device.get_state()

    assert device.connected is False


@pytest.mark.parametrize(
    ("display", "expected"),
    [
        ("DisplayPort 1", "displayport1"),
        ("HDMI", "hdmi"),
        ("HDBaseT", "hdbaset"),
        ("SDI", "sdi"),
        ("DVI 2", "dvi2"),
    ],
)
def test_object_name(display, expected):
    """Display names are converted to the API's object naming."""
    assert BarcoDevice.object_name(display) == expected


async def test_list_source_connectors(device, projector):
    """Connector entries are objects carrying a name."""
    projector.results["image.source.displayport1.listconnectors"] = [
        {"gridposition": {"row": 0, "column": 0, "plane": 0}, "name": "DisplayPort 1"},
    ]
    projector.start_autoresponder()

    assert await device.list_source_connectors("DisplayPort 1") == ["DisplayPort 1"]


async def test_list_source_connectors_tolerates_bare_strings(device, projector):
    """Firmware returning plain strings is handled too."""
    projector.results["image.source.hdmi.listconnectors"] = ["HDMI"]
    projector.start_autoresponder()

    assert await device.list_source_connectors("HDMI") == ["HDMI"]


async def test_get_target_state_returns_none_when_unavailable(device, projector):
    """Firmware without system.targetstate does not break the caller."""
    projector.errors["property.get"] = {"code": -32601, "message": "not found"}
    projector.start_autoresponder()

    assert await device.get_target_state() is None


async def test_get_ready_timeout(device, projector):
    """The ready countdown is read as floats plus an enable flag."""
    projector.properties.update(
        {
            "system.ready.timeout.remaining": 258,
            "system.ready.timeout.duration": 300,
            "system.ready.timeout.enable": True,
        }
    )
    projector.start_autoresponder()

    assert await device.get_ready_timeout() == (258.0, 300.0, True)


def test_parse_property_changed_flattens_entries():
    """The notification payload is flattened into a single mapping."""
    params = {
        "property": [
            {"system.state": "on"},
            {"system.targetstate": "on"},
        ]
    }

    assert BarcoDevice._parse_property_changed(params) == {
        "system.state": "on",
        "system.targetstate": "on",
    }


def test_parse_property_changed_ignores_junk():
    """Malformed payloads yield nothing rather than raising."""
    assert BarcoDevice._parse_property_changed(None) == {}
    assert BarcoDevice._parse_property_changed({"property": "x"}) == {}


async def test_batched_subscribe_is_all_or_nothing_on_the_device(device, projector):
    """
    Reproduce the projector's actual batching behaviour.

    Verified on an HDR CS in standby: one property the projector does not
    expose fails the whole batched subscribe.
    """
    projector.unavailable.add("illumination.sources.laser.power")
    projector.start_autoresponder()

    with pytest.raises(BarcoStateError):
        await device.subscribe_properties(
            ["system.state", "illumination.sources.laser.power"]
        )


async def test_subscribe_available_skips_missing_properties(device, projector):
    """
    Properties that do not exist yet must not block the ones that do.

    In standby the projector has no `illumination` object at all, so a naive
    batched subscribe leaves the integration with no subscription whatsoever.
    """
    projector.unavailable.add("illumination.sources.laser.power")
    projector.start_autoresponder()

    subscribed = await device.subscribe_available_properties(
        ["system.state", "system.targetstate", "illumination.sources.laser.power"]
    )

    assert subscribed == {"system.state", "system.targetstate"}
    assert device.subscriptions == {"system.state", "system.targetstate"}


async def test_subscribe_available_picks_up_properties_later(device, projector):
    """A property that appears once the projector powers up gets subscribed."""
    projector.unavailable.add("illumination.sources.laser.power")
    projector.start_autoresponder()
    await device.subscribe_available_properties(["illumination.sources.laser.power"])
    assert device.subscriptions == frozenset()

    projector.unavailable.clear()
    subscribed = await device.subscribe_available_properties(
        ["illumination.sources.laser.power"]
    )

    assert subscribed == {"illumination.sources.laser.power"}


async def test_reconnect_drops_subscriptions_that_no_longer_exist(device, projector):
    """
    A reconnect while the projector is off must still succeed.

    Restoring subscriptions in one batch would fail and take the freshly built
    connection down with it.
    """
    projector.start_autoresponder()
    await device.subscribe_available_properties(
        ["system.state", "illumination.sources.laser.power"]
    )
    assert len(device.subscriptions) == 2

    # The projector drops to standby while we are disconnected.
    projector.unavailable.add("illumination.sources.laser.power")
    projector.reader.feed_eof()
    await asyncio.sleep(0)

    projector.properties["system.state"] = "standby"
    assert await device.get_state() == "standby"

    assert device.connected is True
    assert device.subscriptions == {"system.state"}
