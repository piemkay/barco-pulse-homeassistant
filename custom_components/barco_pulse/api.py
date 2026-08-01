"""JSON-RPC API client for Barco Pulse projector."""

# ruff: noqa: TRY003, EM101, EM102, TRY301
# Some exception messages include contextual host/port info for clarity

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from .const import PRESET_ASSIGNMENT_TUPLE_SIZE
from .exceptions import (
    BarcoApiError,
    BarcoAuthError,
    BarcoConnectionError,
    BarcoStateError,
)

_LOGGER = logging.getLogger(__name__)

# JSON-RPC error codes
ERROR_PROPERTY_NOT_FOUND = -32601
ERROR_DEVICE_BUSY = -32009  # Device busy transitioning states
ERROR_METHOD_NOT_AVAILABLE = -32000  # Method/interface not available in current state

# Rate limiting and buffer constants
MIN_REQUEST_INTERVAL = 0.1  # Minimum seconds between requests (100ms)
MAX_RESPONSE_SIZE = 1024 * 1024  # Maximum response size in bytes (1MB)
MAX_READ_CHUNKS = 256  # Maximum read iterations to prevent infinite loops
READ_CHUNK_SIZE = 4096  # Bytes to read per chunk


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

        self._lock = asyncio.Lock()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._connected = False
        self._request_id = 0
        self._max_request_id = 2**31 - 1  # Prevent overflow
        self._last_request_time = 0.0  # For rate limiting
        self._min_request_interval = MIN_REQUEST_INTERVAL

    async def connect(self) -> None:
        """Establish connection to Barco Pulse device."""
        if self._connected and self._reader and self._writer:
            return

        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=self.timeout,
            )

            # Mark as connected BEFORE authentication attempt
            # This ensures proper cleanup if auth fails
            self._connected = True

            # Authenticate if PIN provided
            # Wrapped in try/except to ensure cleanup on auth failure
            if self.auth_code:
                try:
                    await self.authenticate(self.auth_code)
                except Exception:
                    # Auth failed after connection opened - must cleanup
                    await self.disconnect()
                    raise

            _LOGGER.debug("Connected to %s:%s", self.host, self.port)

        except TimeoutError as err:
            # Ensure we clean up partial connection state
            self._connected = False
            self._reader = None
            self._writer = None
            raise BarcoConnectionError(
                f"Connection to {self.host}:{self.port} timed out"
            ) from err
        except OSError as err:
            # Ensure we clean up partial connection state
            self._connected = False
            self._reader = None
            self._writer = None
            raise BarcoConnectionError(
                f"Failed to connect to {self.host}:{self.port}: {err}"
            ) from err

    async def disconnect(self) -> None:
        """Close the TCP connection."""
        if self._writer:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except (ConnectionError, OSError) as err:
                _LOGGER.debug("Error closing connection: %s", err)
            finally:
                self._writer = None
                self._reader = None
                self._connected = False
                _LOGGER.debug("Disconnected from %s:%s", self.host, self.port)

    async def _ensure_connected(self) -> None:
        """Ensure connection is active, reconnect if needed."""
        # Check if writer is closing (connection dropped)
        if self._writer and self._writer.is_closing():
            _LOGGER.warning("Connection closed, reconnecting...")
            # Properly clean up stale connection before reconnecting
            await self.disconnect()

        # Reconnect if not connected
        if not self._connected:
            await self.connect()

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

    async def _read_json_response(self) -> dict[str, Any]:
        """
        Read JSON response from the projector.

        The Barco Pulse protocol returns raw JSON without HTTP headers.

        Returns:
            Parsed JSON response

        Raises:
            BarcoConnectionError: If connection lost or timeout
            BarcoApiError: If JSON parsing fails

        """
        if not self._reader:
            raise BarcoConnectionError("Not connected")

        buffer = b""
        chunk_count = 0

        # Apply overall timeout to the entire read operation
        try:
            while chunk_count < MAX_READ_CHUNKS:
                chunk_count += 1

                chunk = await self._reader.read(READ_CHUNK_SIZE)

                if not chunk:
                    raise BarcoConnectionError("Connection closed by projector")

                buffer += chunk

                # Prevent unbounded buffer growth
                if len(buffer) > MAX_RESPONSE_SIZE:
                    raise BarcoApiError(
                        -1, f"Response too large (>{MAX_RESPONSE_SIZE} bytes)"
                    )

                # Try to parse as JSON
                try:
                    response = json.loads(buffer.decode("utf-8"))
                except json.JSONDecodeError:
                    # Need more data - check if we've received a complete message
                    # by looking for closing brace
                    decoded = buffer.decode("utf-8", errors="ignore")
                    if decoded.count("{") > 0 and decoded.count("{") == decoded.count(
                        "}"
                    ):
                        # We have balanced braces but invalid JSON - likely malformed
                        _LOGGER.warning(
                            "Received malformed JSON response: %s", decoded[:200]
                        )
                        raise BarcoApiError(-1, "Malformed JSON response") from None
                    continue
                else:
                    _LOGGER.debug(
                        "Successfully parsed response after %d chunks", chunk_count
                    )
                    return response

            # If we exit the loop, we've hit max chunks
            raise BarcoApiError(-1, f"Too many read attempts (>{MAX_READ_CHUNKS})")

        except UnicodeDecodeError as err:
            raise BarcoApiError(-1, f"Invalid response encoding: {err}") from err

    def _parse_jsonrpc_response(
        self,
        response: dict[str, Any],
        expected_id: int | None = None,
    ) -> Any:
        """
        Parse and validate JSON-RPC response.

        Args:
            response: JSON-RPC response dictionary
            expected_id: Expected request ID for validation

        Returns:
            Result value from response

        Raises:
            BarcoApiError: If response contains error
            BarcoStateError: If error code indicates state dependency

        """
        # Validate response ID if expected
        if expected_id is not None:
            response_id = response.get("id")
            if response_id != expected_id:
                raise BarcoApiError(
                    -1,
                    f"Response ID mismatch: expected {expected_id}, got {response_id}",
                )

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

    async def _cleanup_connection(self) -> None:
        """Clean up broken connection and reset state."""
        writer = self._writer
        self._connected = False
        self._reader = None
        self._writer = None
        if writer:
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def _send_request(
        self,
        method: str,
        params: Any = None,
    ) -> Any:
        """
        Send JSON-RPC request and return result.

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
        async with self._lock:
            # Enforce minimum interval between all requests
            elapsed = time.time() - self._last_request_time
            if elapsed < self._min_request_interval:
                wait_time = self._min_request_interval - elapsed
                _LOGGER.debug("Rate limiting: waiting %.3fs before request", wait_time)
                await asyncio.sleep(wait_time)

            self._last_request_time = time.time()

            # Ensure connection is active
            await self._ensure_connected()

            # Generate request ID (reset on overflow to prevent issues)
            self._request_id += 1
            if self._request_id > self._max_request_id:
                self._request_id = 1
            request_id = self._request_id

            # Build JSON-RPC request
            jsonrpc_request = self._build_jsonrpc_request(method, params, request_id)
            json_payload = json.dumps(jsonrpc_request)

            # Build HTTP request
            http_request = self._build_http_request(json_payload)

            _LOGGER.debug("Sending request: %s", json_payload)

            # Send request and read response with overall timeout
            try:
                if not self._writer:
                    raise BarcoConnectionError("Not connected")

                # Wrap both send and receive in a single timeout
                async def _send_and_receive() -> dict[str, Any]:
                    self._writer.write(http_request.encode("utf-8"))  # type: ignore[union-attr]
                    await self._writer.drain()  # type: ignore[union-attr]
                    return await self._read_json_response()

                response = await asyncio.wait_for(
                    _send_and_receive(),
                    timeout=self.timeout,
                )
                _LOGGER.debug("Received response: %s", response)

            except TimeoutError as err:
                await self._cleanup_connection()
                raise BarcoConnectionError(
                    f"Request timeout after {self.timeout}s"
                ) from err
            except (ConnectionError, OSError) as err:
                await self._cleanup_connection()
                raise BarcoConnectionError(f"Failed to send request: {err}") from err
            except BarcoConnectionError:
                await self._cleanup_connection()
                raise

            # Parse and return result
            return self._parse_jsonrpc_response(response, request_id)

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
        min_power = await self.get_property("illumination.sources.laser.minpower")
        max_power = await self.get_property("illumination.sources.laser.maxpower")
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
