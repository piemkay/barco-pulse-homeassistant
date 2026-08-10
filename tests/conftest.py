"""Shared fixtures for the Barco Pulse tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.const import CONF_HOST, CONF_PORT
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.barco_pulse.api import BarcoDevice
from custom_components.barco_pulse.const import DOMAIN
from custom_components.barco_pulse.exceptions import BarcoStateError


def unavailable_property(name: str) -> BarcoStateError:
    """
    Build the error a real projector returns for a property it cannot answer.

    Two distinct causes look the same to a caller: the object does not exist
    in the current state (-32601), or the value is uninitialised (-32000).
    """
    return BarcoStateError(f"Property not available: {name}")


# The real descriptor is fully populated whether or not a signal is present;
# only `active` distinguishes the two. Trimmed to the fields that matter.
def detected_signal(*, active: bool) -> dict:
    """Build a detectedsignal descriptor as the projector returns one."""
    if active:
        return {
            "active": True,
            "name": "3840x2160p60",
            "horizontal_resolution": 3840,
            "vertical_resolution": 2160,
            "pixel_rate": 594000000,
            "color_space": "RGB",
        }
    return {
        "active": False,
        "name": "",
        "horizontal_resolution": 0,
        "vertical_resolution": 0,
        "pixel_rate": 0,
        "color_space": "RGB",
    }


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable loading of the custom integration in every test."""
    return


class FakeStreamReader:
    """Minimal asyncio.StreamReader stand-in fed by the test."""

    def __init__(self) -> None:
        """Initialize an empty read queue."""
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()

    def feed(self, data: bytes) -> None:
        """Queue bytes to be returned by the next read()."""
        self._queue.put_nowait(data)

    def feed_eof(self) -> None:
        """Queue an EOF, which the reader loop treats as a dropped link."""
        self._queue.put_nowait(b"")

    async def read(self, _size: int) -> bytes:
        """Return the next queued chunk, blocking until one arrives."""
        return await self._queue.get()


class FakeStreamWriter:
    """Minimal asyncio.StreamWriter stand-in recording what was sent."""

    def __init__(self) -> None:
        """Initialize with an empty write log."""
        self.written: list[bytes] = []
        self._closing = False
        self.fail_on_write = False

    def write(self, data: bytes) -> None:
        """Record an outbound payload."""
        if self.fail_on_write:
            msg = "socket is gone"
            raise ConnectionResetError(msg)
        self.written.append(data)

    async def drain(self) -> None:
        """No-op flush."""

    def close(self) -> None:
        """Mark the writer closed."""
        self._closing = True

    async def wait_closed(self) -> None:
        """No-op close wait."""

    def is_closing(self) -> bool:
        """Return whether close() has been called."""
        return self._closing

    def requests(self) -> list[dict[str, Any]]:
        """Return the JSON-RPC requests written so far."""
        requests = []
        for payload in self.written:
            text = payload.decode("utf-8")
            body = text.split("\r\n\r\n", 1)[-1]
            requests.append(json.loads(body))
        return requests


class FakeProjector:
    """
    A scriptable stand-in for the projector's TCP endpoint.

    Answers requests from ``results`` (method or property name -> value) and
    can push notifications at any time, which is what makes the subscription
    path testable.
    """

    def __init__(self) -> None:
        """Initialize with empty response tables."""
        self.reader = FakeStreamReader()
        self.writer = FakeStreamWriter()
        self.connections = 0
        self.results: dict[str, Any] = {}
        self.errors: dict[str, dict[str, Any]] = {}
        self.properties: dict[str, Any] = {}
        self.silent_methods: set[str] = set()
        # Properties the projector does not currently expose. Verified on real
        # hardware: in standby the whole `illumination`/`image`/`profile`
        # object tree is absent, and `system.ready.timeout.remaining` is
        # uninitialised whenever the timer is not running.
        self.unavailable: set[str] = set()
        self._auto_task: asyncio.Task[None] | None = None
        self._seen = 0
        self._all_requests: list[dict[str, Any]] = []

    async def open_connection(self, _host: str, _port: int) -> tuple[Any, Any]:
        """Stand in for asyncio.open_connection, with fresh streams each time."""
        self.connections += 1
        if self.connections > 1:
            # A reconnect gets a new socket pair, as it would in reality. The
            # request log carries over so tests can see the whole exchange.
            self._all_requests.extend(self.writer.requests())
            self.reader = FakeStreamReader()
            self.writer = FakeStreamWriter()
            self._seen = 0
        return self.reader, self.writer

    def all_requests(self) -> list[dict[str, Any]]:
        """Return every request written across all connections."""
        return [*self._all_requests, *self.writer.requests()]

    def _requested_properties(self, request: dict[str, Any]) -> list[str]:
        """Return the property names a request refers to, if any."""
        method = request.get("method")
        if method not in ("property.get", "property.subscribe", "property.unsubscribe"):
            return []
        params = request.get("params")
        if not isinstance(params, dict):
            return []
        wanted = params.get("property")
        if isinstance(wanted, str):
            return [wanted]
        return list(wanted) if isinstance(wanted, list) else []

    def result_for(self, request: dict[str, Any]) -> Any:
        """Compute the result payload for one request."""
        method = request.get("method")
        params = request.get("params")

        if method == "property.get":
            wanted = params["property"]
            if isinstance(wanted, list):
                return {name: self.properties.get(name) for name in wanted}
            return self.properties.get(wanted)

        if method in ("property.subscribe", "property.unsubscribe", "property.set"):
            return True

        return self.results.get(method, True)

    def respond(self, request: dict[str, Any]) -> None:
        """Feed a reply for one request into the reader."""
        method = request.get("method", "")
        if method in self.silent_methods:
            return

        # A batched property request is all-or-nothing on the real projector:
        # one name it cannot answer fails the whole request.
        blocked = [
            n for n in self._requested_properties(request) if n in self.unavailable
        ]

        if blocked:
            payload = {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {
                    "code": -32601,
                    "message": f"Property not found: {blocked[0]}",
                },
            }
        elif method in self.errors:
            payload = {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": self.errors[method],
            }
        else:
            payload = {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": self.result_for(request),
            }
        self.reader.feed(json.dumps(payload).encode("utf-8"))

    def push(self, changes: dict[str, Any]) -> None:
        """Feed a property.changed notification into the reader."""
        payload = {
            "jsonrpc": "2.0",
            "method": "property.changed",
            "params": {"property": [{name: value} for name, value in changes.items()]},
        }
        self.reader.feed(json.dumps(payload).encode("utf-8"))

    def start_autoresponder(self) -> None:
        """Answer every request as it is written, until stopped."""

        async def _run() -> None:
            while True:
                requests = self.writer.requests()
                for request in requests[self._seen :]:
                    self.respond(request)
                self._seen = len(requests)
                await asyncio.sleep(0)

        self._auto_task = asyncio.create_task(_run())

    async def stop(self) -> None:
        """Stop the autoresponder."""
        if self._auto_task is not None:
            self._auto_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._auto_task
            self._auto_task = None


@pytest.fixture
def projector(monkeypatch):
    """Provide a fake projector wired into asyncio.open_connection."""
    fake = FakeProjector()
    monkeypatch.setattr(asyncio, "open_connection", fake.open_connection)
    return fake


@pytest.fixture
async def device(projector):
    """Provide a BarcoDevice talking to the fake projector."""
    client = BarcoDevice(host="10.0.0.5", port=9090, timeout=5)
    yield client
    await projector.stop()
    await client.disconnect()


def make_device_mock(**overrides: Any) -> MagicMock:
    """
    Build a BarcoDevice mock with sensible defaults.

    Coordinator tests care about the data flow, not the transport, so the
    device is mocked wholesale.
    """
    mock = MagicMock(spec=BarcoDevice)
    mock.host = "10.0.0.5"
    mock.port = 9090
    mock.get_state = AsyncMock(return_value="standby")
    mock.get_target_state = AsyncMock(return_value=None)
    mock.get_properties = AsyncMock(return_value={})
    # Must raise rather than return a MagicMock: a bare MagicMock supports
    # __float__ (returning 1.0), which would quietly turn "no value" into a
    # plausible-looking number.
    mock.get_property = AsyncMock(side_effect=unavailable_property)
    mock.subscribe_available_properties = AsyncMock(
        side_effect=lambda names: set(names)
    )
    mock.get_available_sources = AsyncMock(return_value=[])
    mock.list_source_connectors = AsyncMock(return_value=[])
    mock.subscribe_properties = AsyncMock()
    mock.unsubscribe_properties = AsyncMock()
    mock.disconnect = AsyncMock()
    mock.activate_profile = AsyncMock(return_value=True)
    mock.activate_preset = AsyncMock(return_value=True)
    mock.set_source = AsyncMock()
    mock.add_property_listener = MagicMock(return_value=lambda: None)
    mock.add_disconnect_listener = MagicMock(return_value=lambda: None)
    mock.object_name = BarcoDevice.object_name

    for name, value in overrides.items():
        setattr(mock, name, value)

    return mock


@pytest.fixture
def device_mock():
    """Provide a mocked BarcoDevice."""
    return make_device_mock()


@pytest.fixture
def config_entry(hass):
    """Provide a config entry for the integration."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Projector",
        data={CONF_HOST: "10.0.0.5", CONF_PORT: 9090},
        entry_id="barco_test_entry",
    )
    entry.add_to_hass(hass)
    return entry
