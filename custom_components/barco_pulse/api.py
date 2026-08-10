"""JSON-RPC API client for Barco Pulse projector."""

# ruff: noqa: TRY003, EM101, EM102
# Some exception messages include contextual host/port info for clarity

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from .const import (
    PRESET_ASSIGNMENT_TUPLE_SIZE,
    PROP_LASER_MAX_POWER,
    PROP_LASER_MIN_POWER,
)
from .exceptions import (
    BarcoApiError,
    BarcoAuthError,
    BarcoConnectionError,
    BarcoStateError,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

_LOGGER = logging.getLogger(__name__)

# JSON-RPC error codes
ERROR_PROPERTY_NOT_FOUND = -32601
ERROR_DEVICE_BUSY = -32009  # Device busy transitioning states
ERROR_METHOD_NOT_AVAILABLE = -32000  # Method/interface not available in current state

# Rate limiting and buffer constants
MIN_REQUEST_INTERVAL = 0.1  # Minimum seconds between requests (100ms)
MAX_RESPONSE_SIZE = 1024 * 1024  # Maximum response size in bytes (1MB)
READ_CHUNK_SIZE = 4096  # Bytes to read per chunk

# Consecutive request timeouts tolerated before the connection is torn down and
# rebuilt. A single slow reply should not cost us our property subscriptions,
# but a wedged socket has to be recovered from.
MAX_CONSECUTIVE_TIMEOUTS = 3

# Incoming JSON-RPC notification methods
NOTIFY_PROPERTY_CHANGED = "property.changed"
NOTIFY_SIGNAL_CALLBACK = "signal.callback"

_DECODER = json.JSONDecoder()


class BarcoDevice:
    """Barco Pulse projector device client."""

    def __init__(
        self,
        host: str,
        port: int = 9090,
        auth_code: str | None = None,
        timeout: int = 10,
    ) -> None:
        """
        Initialize the Barco device client.

        Args:
            host: Projector IP address or hostname
            port: TCP port (default 9090)
            auth_code: Optional 5-digit authentication code
            timeout: Request timeout in seconds

        """
        self.host = host
        self.port = port
        self.auth_code = auth_code
        self.timeout = timeout

        self._write_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._connected = False
        self._request_id = 0
        self._max_request_id = 2**31 - 1  # Prevent overflow
        self._last_request_time = 0.0  # For rate limiting
        self._min_request_interval = MIN_REQUEST_INTERVAL

        # Multiplexed transport state. The projector pushes property.changed
        # notifications on the same socket that carries request/response
        # traffic, so a single background reader owns the socket and hands
        # replies to whoever is waiting for them.
        self._reader_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._buffer = b""
        self._consecutive_timeouts = 0
        # Set while the connection is being brought up. Authentication and
        # subscription restore send requests from inside that window, and they
        # must use the half-built connection rather than trying to rebuild it.
        self._connecting = False

        # Properties we want the projector to push. Kept so that a reconnect
        # can restore them without the coordinator having to notice.
        self._subscriptions: set[str] = set()
        self._property_callbacks: list[Callable[[dict[str, Any]], None]] = []
        self._disconnect_callbacks: list[Callable[[], None]] = []

    @property
    def connected(self) -> bool:
        """Return True while the socket is up and the reader is running."""
        return self._connected

    @property
    def subscriptions(self) -> frozenset[str]:
        """Return the set of currently subscribed property names."""
        return frozenset(self._subscriptions)

    def add_property_listener(
        self, callback: Callable[[dict[str, Any]], None]
    ) -> Callable[[], None]:
        """
        Register a callback for pushed property changes.

        The callback receives a mapping of property name to new value and is
        invoked from the event loop. Returns a function that removes it again.
        """
        self._property_callbacks.append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._property_callbacks.remove(callback)

        return _remove

    def add_disconnect_listener(
        self, callback: Callable[[], None]
    ) -> Callable[[], None]:
        """
        Register a callback fired when the socket drops.

        Lets consumers know that pushed updates have stopped arriving and that
        polled data is now the only source of truth. Returns a remover.
        """
        self._disconnect_callbacks.append(callback)

        def _remove() -> None:
            with contextlib.suppress(ValueError):
                self._disconnect_callbacks.remove(callback)

        return _remove

    async def connect(self) -> None:
        """Establish connection to Barco Pulse device."""
        async with self._connect_lock:
            await self._connect_locked()

    async def _connect_locked(self) -> None:
        """Establish the connection; caller must hold the connect lock."""
        if self._connected and self._reader and self._writer:
            return

        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=self.timeout,
            )
        except TimeoutError as err:
            self._reset_connection_state()
            raise BarcoConnectionError(
                f"Connection to {self.host}:{self.port} timed out"
            ) from err
        except OSError as err:
            self._reset_connection_state()
            raise BarcoConnectionError(
                f"Failed to connect to {self.host}:{self.port}: {err}"
            ) from err

        # Mark as connected BEFORE authenticating so that the request path
        # below does not try to reconnect recursively.
        self._connected = True
        self._buffer = b""
        self._consecutive_timeouts = 0
        self._reader_task = asyncio.create_task(
            self._read_loop(), name=f"barco_pulse_reader_{self.host}"
        )

        self._connecting = True
        try:
            if self.auth_code:
                await self.authenticate(self.auth_code)
            # Restore any subscriptions the previous connection had.
            if self._subscriptions:
                await self._restore_subscriptions()
        except Exception:
            self._connecting = False
            await self._disconnect_locked()
            raise
        finally:
            self._connecting = False

        _LOGGER.debug("Connected to %s:%s", self.host, self.port)

    def _reset_connection_state(self) -> None:
        """Clear socket references without touching the reader task."""
        self._connected = False
        self._reader = None
        self._writer = None
        self._buffer = b""

    async def disconnect(self) -> None:
        """Close the TCP connection and stop the background reader."""
        async with self._connect_lock:
            await self._disconnect_locked()

    def _needs_connect(self) -> bool:
        """Return True if the link is missing, closing or has a dead reader."""
        if not self._connected or self._writer is None:
            return True
        if self._writer.is_closing():
            return True
        return self._reader_task is not None and self._reader_task.done()

    async def _ensure_connected(self) -> None:
        """
        Ensure the connection is active, reconnecting if needed.

        Requests sent while the connection is still being set up - the
        authentication handshake and the subscription restore - use it as-is:
        trying to rebuild it from in there would deadlock on the connect lock.
        """
        if self._connecting or not self._needs_connect():
            return

        async with self._connect_lock:
            # Another task may have rebuilt the connection while we waited.
            if not self._needs_connect():
                return

            if self._writer is not None or self._reader_task is not None:
                _LOGGER.warning("Connection to %s lost, reconnecting", self.host)
                await self._disconnect_locked()

            await self._connect_locked()

    async def _disconnect_locked(self) -> None:
        """Tear down the connection; caller must hold the connect lock."""
        reader_task = self._reader_task
        self._reader_task = None
        writer = self._writer

        self._reset_connection_state()

        if reader_task and reader_task is not asyncio.current_task():
            reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader_task

        if writer:
            with contextlib.suppress(ConnectionError, OSError):
                writer.close()
                await writer.wait_closed()

        self._fail_pending(BarcoConnectionError("Connection closed"))

    def _build_jsonrpc_request(
        self,
        method: str,
        params: Any = None,
        request_id: int | None = None,
    ) -> dict[str, Any]:
        """
        Build a JSON-RPC 2.0 request.

        Args:
            method: JSON-RPC method name
            params: Method parameters (dict, list, or any JSON-serializable value)
            request_id: Request ID (if None, creates a notification)

        Returns:
            JSON-RPC request dictionary

        """
        request: dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": method,
        }

        if params is not None:
            request["params"] = params

        if request_id is not None:
            request["id"] = request_id

        return request

    def _build_http_request(self, json_payload: str) -> str:
        """
        Build HTTP/1.1 POST request with JSON-RPC payload.

        Args:
            json_payload: JSON-RPC request as string

        Returns:
            Complete HTTP request as string

        """
        content_length = len(json_payload.encode("utf-8"))

        return (
            f"POST / HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {content_length}\r\n"
            f"\r\n"
            f"{json_payload}"
        )

    async def _read_loop(self) -> None:
        """
        Consume the socket, framing and dispatching every inbound message.

        Owning the reader in one place is what makes subscriptions possible:
        the projector interleaves ``property.changed`` notifications with
        replies, so nothing else may read from the socket directly.
        """
        reader = self._reader
        error: Exception = BarcoConnectionError("Connection closed by projector")

        try:
            while reader is not None:
                chunk = await reader.read(READ_CHUNK_SIZE)
                if not chunk:
                    break

                self._buffer += chunk

                if len(self._buffer) > MAX_RESPONSE_SIZE:
                    # A buffer this large means we have lost framing; there is
                    # no way to resynchronise, so drop the connection.
                    error = BarcoApiError(
                        -1, f"Response too large (>{MAX_RESPONSE_SIZE} bytes)"
                    )
                    break

                for message in self._extract_messages():
                    self._dispatch_message(message)
        except asyncio.CancelledError:
            raise
        except (ConnectionError, OSError) as err:
            error = BarcoConnectionError(f"Connection lost: {err}")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Reader loop failed", exc_info=True)
            error = BarcoConnectionError(f"Reader loop failed: {err}")

        self._connected = False
        self._fail_pending(error)
        self._notify_disconnected()

    def _extract_messages(self) -> list[dict[str, Any]]:
        """
        Pull every complete JSON object out of the receive buffer.

        The projector may coalesce several messages into one TCP segment or
        split a single message across segments, so messages are decoded one at
        a time and any trailing partial message is left in the buffer.
        """
        messages: list[dict[str, Any]] = []

        while self._buffer:
            try:
                text = self._buffer.decode("utf-8")
            except UnicodeDecodeError:
                # A multi-byte character straddles the chunk boundary; wait for
                # the rest rather than guessing.
                break

            stripped = text.lstrip()
            if not stripped:
                self._buffer = b""
                break

            # Responses normally arrive as bare JSON, but tolerate an HTTP
            # header block in front of the payload.
            if stripped.startswith("HTTP/"):
                separator = stripped.find("\r\n\r\n")
                if separator == -1:
                    break
                stripped = stripped[separator + 4 :]

            try:
                message, end = _DECODER.raw_decode(stripped)
            except json.JSONDecodeError:
                # Incomplete message: keep what we have and wait for more. An
                # unparseable prefix would wedge us here, but the buffer size
                # guard in the read loop bounds that.
                break

            self._buffer = stripped[end:].encode("utf-8")

            if isinstance(message, dict):
                messages.append(message)
            else:
                _LOGGER.debug("Ignoring non-object JSON-RPC message: %r", message)

        return messages

    def _dispatch_message(self, message: dict[str, Any]) -> None:
        """Route one inbound message to a waiting request or to listeners."""
        message_id = message.get("id")

        if message_id is not None:
            future = self._pending.pop(message_id, None)
            if future is None:
                _LOGGER.debug("Ignoring reply for unknown request id %s", message_id)
                return
            if future.done():
                return
            try:
                future.set_result(self._parse_jsonrpc_response(message))
            except (BarcoApiError, BarcoStateError) as err:
                future.set_exception(err)
            return

        method = message.get("method")
        if method == NOTIFY_PROPERTY_CHANGED:
            changes = self._parse_property_changed(message.get("params"))
            if changes:
                self._notify_property_changes(changes)
        elif method == NOTIFY_SIGNAL_CALLBACK:
            _LOGGER.debug("Received signal notification: %s", message.get("params"))
        else:
            _LOGGER.debug("Ignoring unsolicited message: %s", message)

    @staticmethod
    def _parse_property_changed(params: Any) -> dict[str, Any]:
        """
        Flatten a ``property.changed`` payload into a name -> value mapping.

        The API sends ``{"property": [{"name": value}, ...]}``.
        """
        changes: dict[str, Any] = {}

        if not isinstance(params, dict):
            return changes

        entries = params.get("property")
        if isinstance(entries, dict):
            entries = [entries]
        if not isinstance(entries, list):
            return changes

        for entry in entries:
            if isinstance(entry, dict):
                changes.update(entry)

        return changes

    def _notify_property_changes(self, changes: dict[str, Any]) -> None:
        """Invoke every property listener, isolating listener failures."""
        _LOGGER.debug("Property changed: %s", changes)
        for callback in list(self._property_callbacks):
            try:
                callback(changes)
            except Exception:
                _LOGGER.exception("Property listener raised")

    def _notify_disconnected(self) -> None:
        """Invoke every disconnect listener, isolating listener failures."""
        for callback in list(self._disconnect_callbacks):
            try:
                callback()
            except Exception:
                _LOGGER.exception("Disconnect listener raised")

    def _fail_pending(self, error: Exception) -> None:
        """Fail every in-flight request, e.g. because the socket went away."""
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(error)

    def _parse_jsonrpc_response(self, response: dict[str, Any]) -> Any:
        """
        Parse and validate JSON-RPC response.

        Request/response correlation is handled by the reader loop, which only
        calls this for a message whose id matched a pending request.

        Args:
            response: JSON-RPC response dictionary

        Returns:
            Result value from response

        Raises:
            BarcoApiError: If response contains error
            BarcoStateError: If error code indicates state dependency

        """
        # Check for error
        if "error" in response:
            error = response["error"]
            code = error.get("code", -1)
            message = error.get("message", "Unknown error")

            # Error -32601 indicates property not found (usually state dependency)
            if code == ERROR_PROPERTY_NOT_FOUND:
                raise BarcoStateError(message)

            # Error -32009 indicates device busy (transitioning states)
            # This is expected during power on/off transitions
            if code == ERROR_DEVICE_BUSY:
                _LOGGER.debug("Device busy: %s", message)
                raise BarcoStateError(message)

            # Error -32000 indicates method/interface not available
            # This occurs when APIs are not exposed in the current state
            if code == ERROR_METHOD_NOT_AVAILABLE:
                _LOGGER.debug("Method not available in current state: %s", message)
                raise BarcoStateError(message)

            raise BarcoApiError(code, message)

        # Return result
        return response.get("result")

    async def _send_request(
        self,
        method: str,
        params: Any = None,
    ) -> Any:
        """
        Send JSON-RPC request and await its result.

        The reply is delivered by the background reader loop, so several
        requests may be in flight at once and pushed notifications arriving in
        between are handled without disturbing correlation.

        Args:
            method: JSON-RPC method name
            params: Method parameters (dict, list, or any JSON-serializable value)

        Returns:
            Result from JSON-RPC response

        Raises:
            BarcoConnectionError: If connection fails
            BarcoApiError: If API returns error
            BarcoStateError: If property not available in current state

        """
        await self._ensure_connected()

        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()

        async with self._write_lock:
            # Enforce minimum interval between all requests
            elapsed = time.time() - self._last_request_time
            if elapsed < self._min_request_interval:
                wait_time = self._min_request_interval - elapsed
                _LOGGER.debug("Rate limiting: waiting %.3fs before request", wait_time)
                await asyncio.sleep(wait_time)

            self._last_request_time = time.time()

            writer = self._writer
            if writer is None or not self._connected:
                raise BarcoConnectionError("Not connected")

            # Generate request ID (reset on overflow to prevent issues)
            self._request_id += 1
            if self._request_id > self._max_request_id:
                self._request_id = 1
            request_id = self._request_id

            jsonrpc_request = self._build_jsonrpc_request(method, params, request_id)
            json_payload = json.dumps(jsonrpc_request)
            http_request = self._build_http_request(json_payload)

            _LOGGER.debug("Sending request: %s", json_payload)

            self._pending[request_id] = future
            try:
                writer.write(http_request.encode("utf-8"))
                await writer.drain()
            except (ConnectionError, OSError) as err:
                self._pending.pop(request_id, None)
                await self.disconnect()
                raise BarcoConnectionError(f"Failed to send request: {err}") from err

        try:
            result = await asyncio.wait_for(future, timeout=self.timeout)
        except TimeoutError as err:
            self._pending.pop(request_id, None)
            self._consecutive_timeouts += 1
            if self._consecutive_timeouts >= MAX_CONSECUTIVE_TIMEOUTS:
                # The socket looks wedged rather than merely slow; rebuild it
                # so that subscriptions get re-established.
                _LOGGER.warning(
                    "Dropping connection to %s after %d consecutive timeouts",
                    self.host,
                    self._consecutive_timeouts,
                )
                self._consecutive_timeouts = 0
                await self.disconnect()
            msg = f"Request timeout after {self.timeout}s"
            raise BarcoConnectionError(msg) from err

        self._consecutive_timeouts = 0
        return result

    async def authenticate(self, code: str) -> bool:
        """
        Authenticate with the projector.

        Args:
            code: 5-digit authentication code

        Returns:
            True if authentication successful

        Raises:
            BarcoAuthError: If authentication fails

        """
        try:
            result = await self._send_request("authenticate", {"code": code})
            if result:
                _LOGGER.debug("Authentication successful")
                return True
            raise BarcoAuthError("Authentication failed")
        except BarcoApiError as err:
            raise BarcoAuthError(f"Authentication error: {err.message}") from err

    async def get_state(self) -> str:
        """
        Get current power state.

        Returns:
            Power state (boot, eco, standby, ready, on, conditioning, deconditioning)

        """
        return await self.get_property("system.state")

    async def power_on(self) -> None:
        """Power on the projector."""
        await self._send_request("system.poweron")

    async def power_off(self) -> None:
        """Power off the projector."""
        await self._send_request("system.poweroff")

    async def get_property(self, property_name: str) -> Any:
        """
        Get a single property value.

        Args:
            property_name: Property name (e.g., "system.state")

        Returns:
            Property value

        """
        return await self._send_request("property.get", {"property": property_name})

    async def get_properties(self, property_names: list[str]) -> dict[str, Any]:
        """
        Get multiple property values in a single request.

        Args:
            property_names: List of property names

        Returns:
            Dictionary mapping property names to values

        """
        # Use batch property.get - API returns dict when array is passed
        result = await self._send_request("property.get", {"property": property_names})

        # When an array of properties is requested, result is a dict
        if isinstance(result, dict):
            return result

        # Fallback for single property (shouldn't happen with list input)
        return {property_names[0]: result}

    async def set_property(self, property_name: str, value: Any) -> None:
        """
        Set a property value.

        Args:
            property_name: Property name
            value: New value

        """
        await self._send_request(
            "property.set", {"property": property_name, "value": value}
        )

    async def _subscribe_properties(self, property_names: list[str]) -> None:
        """Send property.subscribe without touching subscription bookkeeping."""
        await self._send_request("property.subscribe", {"property": property_names})

    async def _restore_subscriptions(self) -> None:
        """
        Re-establish subscriptions on a rebuilt connection.

        Done one at a time and tolerantly: the projector may have dropped to
        standby since the previous connection, and the objects behind some of
        those properties no longer exist. A batched restore would fail as a
        whole and take the new connection down with it.
        """
        for name in sorted(self._subscriptions):
            try:
                await self._subscribe_properties([name])
            except (BarcoStateError, BarcoApiError) as err:
                _LOGGER.debug("Not restoring subscription to %s: %s", name, err)
                self._subscriptions.discard(name)

    async def subscribe_available_properties(
        self, property_names: Iterable[str]
    ) -> set[str]:
        """
        Subscribe to whichever of these properties the projector exposes.

        Subscribes one property at a time, because ``property.subscribe`` is
        all-or-nothing: one name the projector does not currently expose fails
        the whole batch. Properties under objects that only exist while the
        projector is powered up are therefore skipped in standby, and can be
        picked up on a later call.

        Args:
            property_names: Property names to try to observe

        Returns:
            The names that are now subscribed

        Raises:
            BarcoConnectionError: If the connection fails

        """
        subscribed: set[str] = set()

        for name in sorted(set(property_names)):
            if name in self._subscriptions:
                subscribed.add(name)
                continue
            try:
                await self._subscribe_properties([name])
            except (BarcoStateError, BarcoApiError) as err:
                _LOGGER.debug("Cannot subscribe to %s right now: %s", name, err)
                continue
            self._subscriptions.add(name)
            subscribed.add(name)

        if subscribed:
            _LOGGER.debug("Subscribed to %s", sorted(subscribed))

        return subscribed

    async def subscribe_properties(self, property_names: Iterable[str]) -> None:
        """
        Ask the projector to push changes for the given properties.

        Subscribing does not deliver the current value - callers still need one
        ``property.get`` to prime their state. The names are remembered so that
        a reconnect restores the subscription automatically.

        Args:
            property_names: Property names to observe

        Raises:
            BarcoConnectionError: If connection fails
            BarcoApiError: If the projector rejects the subscription

        """
        names = sorted(set(property_names) - self._subscriptions)
        if not names:
            return

        await self._subscribe_properties(names)
        self._subscriptions.update(names)
        _LOGGER.debug("Subscribed to %s", names)

    async def unsubscribe_properties(self, property_names: Iterable[str]) -> None:
        """
        Stop receiving pushed changes for the given properties.

        Args:
            property_names: Property names to stop observing

        """
        names = sorted(set(property_names) & self._subscriptions)
        if not names:
            return

        try:
            await self._send_request("property.unsubscribe", {"property": names})
        finally:
            # Forget them either way: on a failure the socket is going down,
            # and the subscription dies with it.
            self._subscriptions.difference_update(names)

    async def get_target_state(self) -> str | None:
        """
        Get the state the projector is transitioning into.

        This is what disambiguates a ``ready`` reading: ``ready`` on the way up
        reports a target of ``on``, ``ready`` on the way down reports
        ``standby``.

        Returns:
            Target state, or None if the projector does not expose it

        """
        try:
            result = await self.get_property("system.targetstate")
        except BarcoStateError:
            _LOGGER.debug("system.targetstate not available in current state")
            return None
        return str(result) if result else None

    async def get_ready_timeout(self) -> tuple[float | None, float | None, bool]:
        """
        Get the ready-state timeout countdown.

        While the projector sits in ``ready`` on its way down to standby, this
        is a live, per-device countdown to standby - far better than a measured
        constant.

        Returns:
            Tuple of (remaining seconds, configured duration, enabled)

        """
        results = await self.get_properties(
            [
                "system.ready.timeout.remaining",
                "system.ready.timeout.duration",
                "system.ready.timeout.enable",
            ]
        )

        def _as_float(value: Any) -> float | None:
            try:
                return float(value) if value is not None else None
            except (TypeError, ValueError):
                return None

        remaining = _as_float(results.get("system.ready.timeout.remaining"))
        duration = _as_float(results.get("system.ready.timeout.duration"))
        enabled = bool(results.get("system.ready.timeout.enable", True))

        return remaining, duration, enabled

    @staticmethod
    def object_name(display_name: str) -> str:
        """
        Convert an API display name into its object name.

        The Pulse API addresses sources and connectors by a lowercased,
        space-free form of their display name: ``DisplayPort 1`` becomes
        ``displayport1``.

        Args:
            display_name: Name as returned by image.source.list etc.

        Returns:
            Object name usable in property and method paths

        """
        return display_name.replace(" ", "").replace("-", "").lower()

    async def list_source_connectors(self, source: str) -> list[str]:
        """
        List the connector display names feeding a source.

        Args:
            source: Source display name (e.g. "DisplayPort 1")

        Returns:
            List of connector display names

        """
        method = f"image.source.{self.object_name(source)}.listconnectors"
        result = await self._send_request(method)

        if not isinstance(result, list):
            return []

        connectors: list[str] = []
        for entry in result:
            # Entries are objects with a "name" plus grid position, but older
            # firmware has been seen returning bare strings.
            if isinstance(entry, dict):
                name = entry.get("name")
                if isinstance(name, str):
                    connectors.append(name)
            elif isinstance(entry, str):
                connectors.append(entry)

        return connectors

    async def get_detected_signal(self, connector: str) -> Any:
        """
        Get the detected signal descriptor for a connector.

        Args:
            connector: Connector display name (e.g. "DisplayPort 1")

        Returns:
            Signal descriptor, or None when no signal is detected

        """
        return await self.get_property(
            f"image.connector.{self.object_name(connector)}.detectedsignal"
        )

    async def get_source(self) -> str:
        """
        Get current input source.

        Returns:
            Current source name

        """
        return await self.get_property("image.window.main.source")

    async def get_available_sources(self) -> list[str]:
        """
        Get list of available input sources.

        Returns:
            List of source names

        """
        result = await self._send_request("image.source.list")
        return result if isinstance(result, list) else []

    async def set_source(self, source: str) -> None:
        """
        Set input source.

        Args:
            source: Source name

        """
        await self.set_property("image.window.main.source", source)

    async def get_laser_power(self) -> float:
        """
        Get laser power level.

        Returns:
            Laser power percentage

        """
        result = await self.get_property("illumination.sources.laser.power")
        return float(result)

    async def set_laser_power(self, power: float) -> None:
        """
        Set laser power level.

        Args:
            power: Power percentage

        """
        await self.set_property("illumination.sources.laser.power", power)

    async def get_laser_limits(self) -> tuple[float, float]:
        """
        Get laser power min/max limits.

        Returns:
            Tuple of (min_power, max_power)

        """
        min_power = await self.get_property(PROP_LASER_MIN_POWER)
        max_power = await self.get_property(PROP_LASER_MAX_POWER)
        return (float(min_power), float(max_power))

    async def get_brightness(self) -> float:
        """
        Get brightness value.

        Returns:
            Brightness value

        """
        result = await self.get_property("image.brightness")
        return float(result)

    async def set_brightness(self, value: float) -> None:
        """
        Set brightness value.

        Args:
            value: Brightness value

        """
        await self.set_property("image.brightness", value)

    async def get_contrast(self) -> float:
        """
        Get contrast value.

        Returns:
            Contrast value

        """
        result = await self.get_property("image.contrast")
        return float(result)

    async def set_contrast(self, value: float) -> None:
        """
        Set contrast value.

        Args:
            value: Contrast value

        """
        await self.set_property("image.contrast", value)

    async def get_saturation(self) -> float:
        """
        Get saturation value.

        Returns:
            Saturation value

        """
        result = await self.get_property("image.saturation")
        return float(result)

    async def set_saturation(self, value: float) -> None:
        """
        Set saturation value.

        Args:
            value: Saturation value

        """
        await self.set_property("image.saturation", value)

    async def get_hue(self) -> float:
        """
        Get hue value.

        Returns:
            Hue value

        """
        result = await self.get_property("image.hue")
        return float(result)

    async def set_hue(self, value: float) -> None:
        """
        Set hue value.

        Args:
            value: Hue value

        """
        await self.set_property("image.hue", value)

    async def get_serial_number(self) -> str:
        """
        Get projector serial number.

        Returns:
            Serial number

        """
        result = await self.get_property("system.serialnumber")
        return str(result)

    async def get_model_name(self) -> str:
        """
        Get projector model name.

        Returns:
            Model name

        """
        result = await self.get_property("system.modelname")
        return str(result)

    async def get_firmware_version(self) -> str:
        """
        Get firmware version.

        Returns:
            Firmware version

        """
        result = await self.get_property("system.firmwareversion")
        return str(result)

    async def get_preset_assignments(self) -> dict[int, str]:
        """
        Get all preset assignments (preset number -> profile name mapping).

        Returns:
            Dictionary mapping preset numbers to profile names

        Raises:
            BarcoStateError: If projector not in active state

        """
        result = await self.get_property("profile.presetassignments")

        # API returns array of [preset_num, profile_name] pairs
        if not isinstance(result, list):
            return {}

        # Convert to dict, filtering out empty profile names
        assignments = {}
        for item in result:
            if isinstance(item, list) and len(item) >= PRESET_ASSIGNMENT_TUPLE_SIZE:
                preset_num, profile_name = item[0], item[1]
                # Only include presets with assigned profiles
                if profile_name:
                    assignments[int(preset_num)] = profile_name

        return assignments

    async def get_profiles(self) -> list[str]:
        """
        Get list of available profile names.

        Returns:
            List of profile names

        Raises:
            BarcoStateError: If projector not in active state

        """
        result = await self.get_property("profile.profiles")
        if not isinstance(result, list):
            return []
        return result

    async def activate_preset(self, preset: int) -> bool:
        """
        Activate a preset by number.

        Args:
            preset: Preset number to activate

        Returns:
            True if activation successful

        Raises:
            BarcoStateError: If projector not in active state
            BarcoApiError: If preset not assigned or invalid

        """
        result = await self._send_request("profile.activatepreset", preset)
        return bool(result)

    async def activate_profile(self, name: str) -> bool:
        """
        Activate a profile by name.

        Args:
            name: Profile name to activate

        Returns:
            True if activation successful

        Raises:
            BarcoStateError: If projector not in active state
            BarcoApiError: If profile not found

        """
        result = await self._send_request("profile.activateprofile", name)
        return bool(result)

    async def get_profile_for_preset(self, preset: int) -> str:
        """
        Get the profile name assigned to a preset.

        Args:
            preset: Preset number

        Returns:
            Profile name (empty string if unassigned)

        Raises:
            BarcoStateError: If projector not in active state

        """
        result = await self._send_request("profile.profileforpreset", preset)
        return str(result) if result else ""
