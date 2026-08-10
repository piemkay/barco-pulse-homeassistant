"""Data update coordinator for Barco Pulse integration."""

# ruff: noqa: TRY003, EM102
# Inline exception message literals are necessary for Home Assistant debugging.
# Including contextual information (host, port, state) directly in exception
# messages helps with troubleshooting integration issues in HA logs.

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    ACTIVE_STATES,
    ACTIVE_SUBSCRIBED_PROPERTIES,
    CLOSE_CONNECTION_AFTER_UPDATE,
    CONDITIONING_SECONDS,
    COOLING_PREDECESSORS,
    COOLING_READY_SECONDS,
    CORE_SUBSCRIBED_PROPERTIES,
    DECONDITIONING_SECONDS,
    DEFAULT_POLLING_INTERVAL,
    NAME,
    PHASE_BY_STATE,
    POLLING_INTERVALS,
    POWER_CYCLE_STATES,
    PRESET_ASSIGNMENT_TUPLE_SIZE,
    PROP_LASER_MAX_POWER,
    PROP_LASER_MIN_POWER,
    PROP_LASER_POWER,
    PUSH_POLLING_INTERVAL,
    STANDBY_STATES,
    STATE_ORDER,
    STORAGE_KEY_TEMPLATE,
    STORAGE_VERSION,
    TRANSITIONAL_PHASES,
    WARMING_PREDECESSORS,
    WARMUP_FROM_OFF_SECONDS,
    WARMUP_FROM_READY_SECONDS,
    Phase,
    PowerState,
)
from .exceptions import (
    BarcoApiError,
    BarcoAuthError,
    BarcoConnectionError,
    BarcoStateError,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .api import BarcoDevice

_LOGGER = logging.getLogger(__name__)

# Coordinator update rate limiting
MIN_UPDATE_INTERVAL = 1.0  # Minimum seconds between coordinator updates

# Where a shadowed selection came from
SHADOW_SESSION = "session"  # activated by this integration since it started
SHADOW_RESTORED = "restored"  # read back from storage after a restart

# Sentinel distinguishing "argument omitted" from an explicit None state
_UNSET = object()

# Always readable. Kept apart from `system.ready.timeout.remaining`, which is
# only initialised while the timer runs - see _get_ready_timeout.
_READY_TIMEOUT_CONFIG = (
    "system.ready.timeout.duration",
    "system.ready.timeout.enable",
)


def as_power_state(value: Any) -> PowerState | None:
    """Convert a raw ``system.state`` value into a PowerState, or None."""
    if value is None:
        return None
    try:
        return PowerState(str(value).lower())
    except ValueError:
        return None


def resolve_phase(
    state: Any,
    target_state: Any = None,
    previous_state: PowerState | None = None,
    previous_phase: Phase | None = None,
) -> Phase:
    """
    Collapse a raw power state into an unambiguous lifecycle phase.

    ``ready`` is reported both on the way up (seconds before ``on``) and on the
    way down (several minutes before ``standby``), and the raw state alone
    cannot tell those apart. Worse, the projector lingers in ``standby`` for
    the best part of a minute after a power-on before the state moves at all.

    ``system.targetstate`` names the next step rather than the final
    destination, so comparing its position against the current state's gives
    the direction of travel:

        standby -> ready -> conditioning -> on   (target one step ahead)

    It does not describe every moment, though. Measured on a real cooldown,
    the target only moves when the next step is imminent:

        warming `ready`:  target is `conditioning` within ~40ms
        cooling `ready`:  target stays `ready` for 300s, then `standby` for
                          the last ~13s

    So a target that has moved on means warming; a target that has not moved
    means the transition is still mid-step, and something else has to decide.
    Signals are consulted in order of how much they can be trusted:

    1. Direction of travel from ``system.targetstate``.
    2. The previous raw state, which covers the long cooling `ready` window
       and firmware that reports no useful target.
    3. The phase last resolved, so a projector parked in ``ready`` does not
       flip-flop.

    With nothing to go on, ``cooling`` is returned. That is not just a
    tie-break: it is what keeps a restart during the 300s cooling window
    correct, since nothing else in the projector's state distinguishes it from
    a projector sitting idle at ``ready``. Assuming ``warming`` would declare a
    projector ready that is minutes away from standby.

    Args:
        state: Raw ``system.state`` value
        target_state: Raw ``system.targetstate`` value, if available
        previous_state: The raw state seen before the current one
        previous_phase: The phase resolved on the previous evaluation

    Returns:
        The resolved phase

    """
    power_state = as_power_state(state)

    if power_state is None:
        _LOGGER.warning("Unknown projector state %r, reporting error phase", state)
        return Phase.ERROR

    # These say what they mean on their own, whatever the target reports.
    if power_state in (PowerState.CONDITIONING, PowerState.DECONDITIONING):
        return PHASE_BY_STATE[power_state]
    if power_state is PowerState.ERROR:
        return Phase.ERROR

    direction = _direction_of_travel(power_state, as_power_state(target_state))
    if direction is not None:
        return direction

    if power_state is PowerState.READY:
        return _resolve_ready_phase(previous_state, previous_phase)

    return PHASE_BY_STATE[power_state]


def _direction_of_travel(state: PowerState, target: PowerState | None) -> Phase | None:
    """
    Read the phase out of where the projector says it is heading next.

    Returns None when the target says nothing useful - it matches the current
    state, is missing, or is a state with no position on the axis.
    """
    if target is None or target is state:
        return None

    # Transitional targets are directional by definition.
    if target is PowerState.CONDITIONING:
        return Phase.WARMING
    if target is PowerState.DECONDITIONING:
        return Phase.COOLING

    here = STATE_ORDER.get(state)
    there = STATE_ORDER.get(target)
    if here is None or there is None or here == there:
        return None

    return Phase.WARMING if there > here else Phase.COOLING


def _resolve_ready_phase(
    previous_state: PowerState | None,
    previous_phase: Phase | None,
) -> Phase:
    """Disambiguate ``ready`` when the target state gives nothing away."""
    if previous_state is not None and previous_state is not PowerState.READY:
        if previous_state in WARMING_PREDECESSORS:
            return Phase.WARMING
        if previous_state in COOLING_PREDECESSORS:
            return Phase.COOLING

    if previous_phase in TRANSITIONAL_PHASES:
        return previous_phase

    return Phase.COOLING


class BarcoDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Data update coordinator for Barco Pulse projector."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        device: BarcoDevice,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the coordinator with fallback unique_id."""
        super().__init__(
            hass=hass,
            logger=_LOGGER,
            name=NAME,
            update_interval=DEFAULT_POLLING_INTERVAL,
            config_entry=config_entry,
        )
        self.device = device
        self._update_lock = asyncio.Lock()
        self._last_update = 0.0
        # Generate stable fallback ID immediately (never None)
        # Use blake2b for non-cryptographic hashing (faster than SHA256)
        self._fallback_id = hashlib.blake2b(
            f"{device.host}:{device.port}".encode(),
            digest_size=8,
        ).hexdigest()

        # Phase tracking
        self._tracked_state: PowerState | None = None
        self._previous_state: PowerState | None = None
        self._state_entered = time.monotonic()
        self._phase: Phase | None = None
        self._phase_entered = time.monotonic()
        self._ready_timeout_duration: float | None = None

        # Shadowed selection (see note_profile_activated)
        self._shadow_profile: str | None = None
        self._shadow_preset: int | None = None
        self._shadow_origin: str | None = None
        self._store: Store[dict[str, Any]] | None = None

        # Values the projector only reports while it is powered up. Cached so
        # that option lists survive a trip through standby.
        self._cached_profiles: list[str] = []
        self._cached_sources: list[str] = []
        self._cached_preset_assignments: dict[int, str] = {}
        self._connectors_by_source: dict[str, list[str]] = {}

        # Push state
        self._push_active = False
        self._unsub_property: Any = None
        self._unsub_disconnect: Any = None

    # ------------------------------------------------------------------
    # Setup / teardown
    # ------------------------------------------------------------------

    async def async_prepare(self) -> None:
        """
        Load persisted state before the first refresh.

        Kept separate from ``__init__`` because it does I/O.
        """
        if self.config_entry is None:
            return

        self._store = Store(
            self.hass,
            STORAGE_VERSION,
            STORAGE_KEY_TEMPLATE.format(entry_id=self.config_entry.entry_id),
        )

        stored = await self._store.async_load()
        if not stored:
            return

        profile = stored.get("profile")
        preset = stored.get("preset")
        self._shadow_profile = profile if isinstance(profile, str) else None
        self._shadow_preset = preset if isinstance(preset, int) else None
        if self._shadow_profile is not None or self._shadow_preset is not None:
            self._shadow_origin = SHADOW_RESTORED
            _LOGGER.debug(
                "Restored shadowed selection: profile=%s preset=%s",
                self._shadow_profile,
                self._shadow_preset,
            )

    async def async_setup_push(self) -> bool:
        """
        Subscribe to the properties that matter and wire up the listeners.

        Only the core properties decide whether push is usable. The rest live
        under objects that do not exist while the projector is in standby, so
        they are attempted opportunistically here and retried whenever it
        powers up.

        Returns:
            True if the projector accepted the core subscriptions. On failure
            the coordinator keeps polling at the per-state interval, so this is
            a latency optimisation rather than a hard requirement.

        """
        try:
            subscribed = await self.device.subscribe_available_properties(
                CORE_SUBSCRIBED_PROPERTIES
            )
        except BarcoConnectionError as err:
            _LOGGER.info(
                "Property subscriptions unavailable on %s (%s); using polling only",
                self.device.host,
                err,
            )
            return False

        missing = set(CORE_SUBSCRIBED_PROPERTIES) - subscribed
        if missing:
            _LOGGER.info(
                "Projector %s does not expose %s; using polling only",
                self.device.host,
                sorted(missing),
            )
            return False

        self._unsub_property = self.device.add_property_listener(
            self._handle_property_changes
        )
        self._unsub_disconnect = self.device.add_disconnect_listener(
            self._handle_disconnect
        )
        self._push_active = True
        self._apply_update_interval()

        await self._subscribe_active_properties()
        return True

    async def _subscribe_active_properties(self) -> None:
        """
        Try to subscribe to the properties that only exist when powered up.

        Safe to call repeatedly: already-subscribed names are skipped, and
        names the projector still does not expose are simply left for the next
        attempt.
        """
        if not self._push_active:
            return

        try:
            await self.device.subscribe_available_properties(
                ACTIVE_SUBSCRIBED_PROPERTIES
            )
        except BarcoConnectionError as err:
            _LOGGER.debug("Could not subscribe to active properties: %s", err)

    async def async_shutdown(self) -> None:
        """Tear down listeners and subscriptions."""
        if self._unsub_property is not None:
            self._unsub_property()
            self._unsub_property = None
        if self._unsub_disconnect is not None:
            self._unsub_disconnect()
            self._unsub_disconnect = None
        self._push_active = False
        await super().async_shutdown()

    # ------------------------------------------------------------------
    # Push handling
    # ------------------------------------------------------------------

    @callback
    def _handle_property_changes(self, changes: dict[str, Any]) -> None:
        """Apply a pushed property change without waiting for the next poll."""
        if self.data is None:
            # Nothing to merge into yet; the first refresh will pick it up.
            return

        data = dict(self.data)
        state_changed = False
        touched = False

        if "system.state" in changes:
            new_state = changes["system.state"]
            state_changed = new_state != data.get("state")
            data["state"] = new_state
            touched = True

        if "system.targetstate" in changes:
            data["target_state"] = changes["system.targetstate"]
            touched = True

        if "illumination.sources.laser.power" in changes:
            data["laser_power"] = _as_float(changes["illumination.sources.laser.power"])
            touched = True

        if "image.window.main.source" in changes:
            data["source"] = changes["image.window.main.source"] or None
            touched = True

        if not touched:
            return

        if state_changed:
            self._track_state(data.get("state"))
            self._apply_power_cycle(data.get("state"))

        self._apply_phase(data)
        self._apply_shadow(data)
        self.async_set_updated_data(data)
        self._apply_update_interval()

        if state_changed:
            # Which properties the projector exposes depends on its state, so
            # a full read has to follow the cheap in-place update.
            self.config_entry.async_create_background_task(
                self.hass,
                self.async_request_refresh(),
                "barco_pulse_state_change_refresh",
            )

    @callback
    def _handle_disconnect(self) -> None:
        """Fall back to state-based polling when pushed updates stop."""
        if not self._push_active:
            return
        _LOGGER.debug("Push connection lost; reverting to polling intervals")
        self._push_active = False
        self._apply_update_interval()

    # ------------------------------------------------------------------
    # Shadowed selection (the projector cannot report these)
    # ------------------------------------------------------------------

    def note_profile_activated(self, profile: str) -> None:
        """
        Record that this integration activated a profile.

        Activating a profile just applies a bundle of settings, so there is
        nothing to read back afterwards. Remembering what we asked for is the
        only way a consumer can decide "this projector is already configured
        correctly, leave it alone" - hence the value is always marked
        unverified.

        Args:
            profile: Profile name that was activated

        """
        self._shadow_profile = profile
        matches = [
            number
            for number, name in self._cached_preset_assignments.items()
            if name == profile
        ]
        # Only claim a preset when the mapping is unambiguous.
        self._shadow_preset = matches[0] if len(matches) == 1 else None
        self._shadow_origin = SHADOW_SESSION
        self._schedule_shadow_save()

    def note_preset_activated(self, preset: int) -> None:
        """
        Record that this integration activated a preset.

        Args:
            preset: Preset number that was activated

        """
        self._shadow_preset = preset
        self._shadow_profile = self._cached_preset_assignments.get(preset)
        self._shadow_origin = SHADOW_SESSION
        self._schedule_shadow_save()

    def _clear_shadow(self) -> None:
        """Forget the shadowed selection, e.g. after a power cycle."""
        if (
            self._shadow_profile is None
            and self._shadow_preset is None
            and self._shadow_origin is None
        ):
            return
        _LOGGER.debug("Clearing shadowed selection after power cycle")
        self._shadow_profile = None
        self._shadow_preset = None
        self._shadow_origin = None
        self._schedule_shadow_save()

    def _schedule_shadow_save(self) -> None:
        """Persist the shadow so it survives a Home Assistant restart."""
        if self._store is None:
            return
        self._store.async_delay_save(
            lambda: {
                "profile": self._shadow_profile,
                "preset": self._shadow_preset,
            },
            1,
        )

    def _apply_power_cycle(self, state: Any) -> None:
        """Drop the shadowed selection when the projector powers down."""
        power_state = as_power_state(state)
        if power_state is not None and power_state in POWER_CYCLE_STATES:
            self._clear_shadow()

    def _apply_shadow(self, data: dict[str, Any]) -> None:
        """Write the shadowed selection into the coordinator data."""
        data["active_profile"] = self._shadow_profile
        data["active_preset"] = self._shadow_preset
        data["shadow_origin"] = self._shadow_origin

    @property
    def active_profile(self) -> str | None:
        """Return the last profile this integration activated, if still valid."""
        return self._shadow_profile

    @property
    def active_preset(self) -> int | None:
        """Return the last preset this integration activated, if still valid."""
        return self._shadow_preset

    # ------------------------------------------------------------------
    # Phase tracking
    # ------------------------------------------------------------------

    def _track_state(self, state: Any) -> bool:
        """Record a raw state transition. Returns True if the state changed."""
        power_state = as_power_state(state)
        if power_state == self._tracked_state:
            return False

        self._previous_state = self._tracked_state
        self._tracked_state = power_state
        self._state_entered = time.monotonic()
        return True

    def _apply_phase(self, data: dict[str, Any]) -> None:
        """Resolve the phase and its remaining time into the data dict."""
        phase = resolve_phase(
            data.get("state"),
            data.get("target_state"),
            previous_state=self._previous_state,
            previous_phase=self._phase,
        )

        if phase is not self._phase:
            _LOGGER.debug(
                "Phase %s -> %s (state=%s target=%s previous=%s)",
                self._phase,
                phase,
                data.get("state"),
                data.get("target_state"),
                self._previous_state,
            )
            self._phase = phase
            self._phase_entered = time.monotonic()

        data["phase"] = phase
        data["phase_remaining"] = self._compute_phase_remaining(phase, data)

    def _compute_phase_remaining(
        self, phase: Phase, data: dict[str, Any]
    ) -> int | None:
        """
        Estimate the seconds left in the current transition.

        Prefers the projector's own countdown where one exists; falls back to
        measured constants for the legs it does not expose. Returns None when
        the projector is not transitioning, or when the transition has no
        knowable end.
        """
        if phase not in TRANSITIONAL_PHASES:
            return None

        state = as_power_state(data.get("state"))
        now = time.monotonic()

        if phase is Phase.COOLING:
            return self._cooling_remaining(state, data, now)

        # Warming. The projector exposes no countdown for this leg, so each
        # step gets its measured duration. Timed from the state entry rather
        # than the phase entry, since the phase spans the whole sequence.
        if state is PowerState.CONDITIONING:
            total = CONDITIONING_SECONDS
        elif state is PowerState.READY:
            total = WARMUP_FROM_READY_SECONDS
        elif state in STANDBY_STATES:
            # Told to start but not yet moving - close to a minute on the
            # observed hardware, and the leg a consumer waits on longest.
            total = WARMUP_FROM_OFF_SECONDS
        else:
            return None
        return max(0, round(total - (now - self._state_entered)))

    def _cooling_remaining(
        self, state: PowerState | None, data: dict[str, Any], now: float
    ) -> int | None:
        """Seconds until the projector finishes cooling down to standby."""
        ready_enabled = data.get("ready_timeout_enabled", True)
        ready_remaining = data.get("ready_timeout_remaining")
        ready_total = self._ready_timeout_duration or COOLING_READY_SECONDS

        if state is PowerState.READY:
            if not ready_enabled:
                # The projector will sit in ready indefinitely; there is no
                # end to count down to.
                return None
            if ready_remaining is not None:
                return max(0, round(ready_remaining))
            return max(0, round(ready_total - (now - self._state_entered)))

        if state is PowerState.DECONDITIONING:
            deconditioning_left = max(
                0.0, DECONDITIONING_SECONDS - (now - self._state_entered)
            )
            if not ready_enabled:
                return None
            return round(deconditioning_left + ready_total)

        return None

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    def _apply_update_interval(self, state_value: Any = _UNSET) -> None:
        """
        Pick a polling interval for the current state and phase.

        With subscriptions active, polling is only a safety net - except while
        the projector is transitioning, where a slow poll would leave the
        remaining-time countdown visibly stale.

        Args:
            state_value: Raw state to use. Defaults to the last published data,
                which is stale while an update is still being assembled.

        """
        if state_value is _UNSET:
            state_value = self.data.get("state") if self.data else None
        state = as_power_state(state_value)
        transitioning = self._phase in TRANSITIONAL_PHASES

        if self._push_active and not transitioning:
            new_interval = PUSH_POLLING_INTERVAL
        elif state is not None:
            new_interval = POLLING_INTERVALS.get(state, DEFAULT_POLLING_INTERVAL)
        else:
            new_interval = DEFAULT_POLLING_INTERVAL

        if self.update_interval != new_interval:
            self.update_interval = new_interval
            _LOGGER.debug(
                "Updated polling interval to %s (state=%s phase=%s push=%s)",
                new_interval,
                state,
                self._phase,
                self._push_active,
            )

    async def _enforce_rate_limit(self) -> None:
        """Enforce minimum interval between updates to prevent overwhelming device."""
        elapsed = time.time() - self._last_update
        if elapsed < MIN_UPDATE_INTERVAL:
            await asyncio.sleep(MIN_UPDATE_INTERVAL - elapsed)
        self._last_update = time.time()

    async def _get_info_properties(self) -> dict[str, Any]:
        """Get device info properties (always available)."""
        properties = [
            "system.serialnumber",
            "system.modelname",
            "system.firmwareversion",
        ]
        result = await self.device.get_properties(properties)
        return {
            "serial_number": result.get("system.serialnumber"),
            "model": result.get("system.modelname"),
            "firmware_version": result.get("system.firmwareversion"),
        }

    def _parse_float_properties(
        self, results: dict[str, Any], data: dict[str, Any]
    ) -> None:
        """Parse float properties from results into data dict."""
        property_mappings = [
            ("laser_power", PROP_LASER_POWER),
            ("brightness", "image.brightness"),
            ("contrast", "image.contrast"),
            ("saturation", "image.saturation"),
        ]

        for key, result_key in property_mappings:
            if result_key in results:
                value = results[result_key]
                try:
                    data[key] = float(value) if value is not None else None
                except (ValueError, TypeError) as err:
                    _LOGGER.warning("Invalid %s value: %s (%s)", key, value, err)
                    data[key] = None

    def _parse_laser_constraints(
        self, results: dict[str, Any], data: dict[str, Any]
    ) -> None:
        """Parse laser power constraints from results into data dict."""
        laser_min = results.get(PROP_LASER_MIN_POWER)
        laser_max = results.get(PROP_LASER_MAX_POWER)

        if laser_min is not None and laser_max is not None:
            try:
                data["laser_min"] = float(laser_min)
                data["laser_max"] = float(laser_max)
                _LOGGER.debug("Laser constraints: min=%s, max=%s", laser_min, laser_max)
            except (ValueError, TypeError) as err:
                _LOGGER.warning("Invalid laser constraints: %s", err)
                data["laser_min"] = 0.0
                data["laser_max"] = 100.0
        else:
            # Use defaults if not available
            data["laser_min"] = 0.0
            data["laser_max"] = 100.0
            _LOGGER.debug("Using default laser constraints (not in response)")

    async def _get_active_properties(self) -> dict[str, Any]:
        """Get properties only available when projector is active (on/ready)."""
        data: dict[str, Any] = {}

        # Build list of properties to fetch in batch - include laser constraints
        property_names = [
            PROP_LASER_POWER,
            PROP_LASER_MIN_POWER,
            PROP_LASER_MAX_POWER,
            "image.window.main.source",
            "image.brightness",
            "image.contrast",
            "image.saturation",
            "profile.presetassignments",
            "profile.profiles",
        ]

        try:
            # Fetch all properties in a single batch request, degrading to
            # individual reads if the projector rejects the batch
            results = await self._get_properties_resilient(property_names)

            # Validate response type
            if not isinstance(results, dict):
                _LOGGER.warning("Invalid properties response type: %s", type(results))
                return data

            # Parse float values
            self._parse_float_properties(results, data)

            # Parse source
            if "image.window.main.source" in results:
                data["source"] = results["image.window.main.source"]

            # Parse laser constraints
            self._parse_laser_constraints(results, data)

            # Parse preset assignments (returned as array of arrays)
            if "profile.presetassignments" in results:
                data.update(
                    self._parse_preset_assignments(results["profile.presetassignments"])
                )

            # Parse profiles
            if "profile.profiles" in results:
                profiles = results["profile.profiles"]
                if isinstance(profiles, list):
                    data["profiles"] = profiles

        except BarcoStateError:
            _LOGGER.debug("Some properties not available in current state")
            # Set default laser constraints if state error
            data["laser_min"] = 0.0
            data["laser_max"] = 100.0

        # Get available sources separately (uses different method)
        try:
            data["available_sources"] = await self.device.get_available_sources()
        except BarcoStateError:
            _LOGGER.debug("Available sources not available in current state")

        # Signal lock on the connectors feeding the active source
        data["input_locked"] = await self._get_input_locked(data.get("source"))

        return data

    async def _get_properties_resilient(
        self, property_names: list[str]
    ) -> dict[str, Any]:
        """
        Read properties, tolerating ones the projector cannot currently answer.

        A batched ``property.get`` is all-or-nothing: a single property that is
        missing or uninitialised fails the entire request. Batching is still
        worth attempting because it is one round trip, but a failure must not
        cost every other value in the batch - that is what used to leave the
        profile list and laser power empty together.
        """
        try:
            results = await self.device.get_properties(property_names)
        except (BarcoStateError, BarcoApiError) as err:
            _LOGGER.debug("Batch read rejected (%s); falling back to per-property", err)
        else:
            if isinstance(results, dict):
                return results
            _LOGGER.warning("Invalid properties response type: %s", type(results))

        data: dict[str, Any] = {}
        for name in property_names:
            try:
                data[name] = await self.device.get_property(name)
            except (BarcoStateError, BarcoApiError):
                _LOGGER.debug("Property %s not available in current state", name)

        return data

    async def _get_input_locked(self, source: Any) -> bool | None:
        """
        Report whether the active source has a signal on any of its connectors.

        ``state == "on"`` is reached seconds after a power-on, well before the
        projector is showing anything, so an orchestrator that switches inputs
        on ``on`` alone acts too early. Returns None when the projector cannot
        answer.
        """
        if not isinstance(source, str) or not source:
            return None

        connectors = self._connectors_by_source.get(source)
        if connectors is None:
            try:
                connectors = await self.device.list_source_connectors(source)
            except (BarcoStateError, BarcoApiError) as err:
                _LOGGER.debug("Cannot list connectors for %s: %s", source, err)
                return None
            self._connectors_by_source[source] = connectors

        if not connectors:
            return None

        properties = [
            f"image.connector.{self.device.object_name(name)}.detectedsignal"
            for name in connectors
        ]

        try:
            results = await self.device.get_properties(properties)
        except (BarcoStateError, BarcoApiError) as err:
            _LOGGER.debug("Cannot read detected signal for %s: %s", source, err)
            return None

        if not isinstance(results, dict) or not results:
            return None

        _LOGGER.debug("Detected signal for %s: %s", source, results)
        return any(_signal_detected(value) for value in results.values())

    async def _get_ready_timeout(self) -> dict[str, Any]:
        """
        Read the projector's own countdown out of the ready state.

        ``system.ready.timeout.remaining`` is only initialised while the timer
        is actually running; reading it at any other time fails with -32000.
        Since a batched property.get is all-or-nothing, it has to be fetched
        separately or it would take the configured duration down with it.
        """
        data: dict[str, Any] = {}

        try:
            results = await self.device.get_properties(list(_READY_TIMEOUT_CONFIG))
        except (BarcoStateError, BarcoApiError) as err:
            _LOGGER.debug("Ready timeout configuration unavailable: %s", err)
        else:
            if isinstance(results, dict):
                duration = _as_float(results.get("system.ready.timeout.duration"))
                if duration:
                    self._ready_timeout_duration = duration
                data["ready_timeout_duration"] = duration
                data["ready_timeout_enabled"] = bool(
                    results.get("system.ready.timeout.enable", True)
                )

        try:
            remaining = await self.device.get_property("system.ready.timeout.remaining")
        except (BarcoStateError, BarcoApiError):
            # Expected whenever the projector is not counting down.
            _LOGGER.debug("Ready timeout is not running")
        else:
            data["ready_timeout_remaining"] = _as_float(remaining)

        return data

    def _parse_preset_assignments(self, preset_data: Any) -> dict[str, Any]:
        """Parse preset assignments from API response."""
        result: dict[str, Any] = {}
        if not isinstance(preset_data, list):
            return result

        assignments = {}
        for item in preset_data:
            if isinstance(item, list) and len(item) >= PRESET_ASSIGNMENT_TUPLE_SIZE:
                preset_num, profile_name = item[0], item[1]
                if profile_name:  # Only include assigned presets
                    assignments[int(preset_num)] = profile_name

        result["preset_assignments"] = assignments
        result["available_presets"] = sorted(assignments.keys())
        return result

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from the projector."""
        async with self._update_lock:
            try:
                # Wrap entire update in timeout to prevent indefinite hangs
                # This protects against slow network or device issues
                return await asyncio.wait_for(
                    self._fetch_data(),
                    timeout=30.0,  # Max 30s for entire update cycle
                )
            except TimeoutError as err:
                _LOGGER.warning(
                    "Update timeout for %s:%s - operation took >30s",
                    self.device.host,
                    self.device.port,
                )
                # Clean up connection on timeout
                try:
                    await self.device.disconnect()
                except (BarcoConnectionError, OSError):
                    _LOGGER.debug("Error during connection cleanup", exc_info=True)
                msg = "Update operation timed out"
                raise UpdateFailed(msg) from err
            except BarcoAuthError as err:
                _LOGGER.exception(
                    "Authentication failed for %s:%s - check auth code",
                    self.device.host,
                    self.device.port,
                )
                raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
            except BarcoConnectionError as err:
                _LOGGER.warning(
                    "Connection error to %s:%s: %s",
                    self.device.host,
                    self.device.port,
                    err,
                )
                # Clean up connection on failure
                try:
                    await self.device.disconnect()
                except (BarcoConnectionError, OSError):
                    _LOGGER.debug("Error during connection cleanup", exc_info=True)
                raise UpdateFailed(f"Connection error: {err}") from err
            except Exception as err:
                _LOGGER.exception(
                    "Unexpected error updating %s:%s",
                    self.device.host,
                    self.device.port,
                )
                # Clean up connection on unexpected error
                try:
                    await self.device.disconnect()
                except (BarcoConnectionError, OSError):
                    _LOGGER.debug("Error during connection cleanup", exc_info=True)
                raise UpdateFailed(f"Unexpected error: {err}") from err

    async def _fetch_data(self) -> dict[str, Any]:
        """Fetch data from projector (internal method wrapped by timeout)."""
        # Enforce rate limiting
        await self._enforce_rate_limit()

        # Get system state and where it is heading (both always available)
        state = await self.device.get_state()
        data: dict[str, Any] = {"state": state}
        data["target_state"] = await self.device.get_target_state()

        self._track_state(state)
        self._apply_power_cycle(state)

        # Get device info properties (always available)
        info = await self._get_info_properties()
        data.update(info)

        # If projector is active, get additional properties
        power_state = as_power_state(state)
        if power_state is not None and power_state in ACTIVE_STATES:
            data.update(await self._get_active_properties())
            # The objects behind these only exist once the projector is up, so
            # a subscription attempted in standby has to be retried here.
            await self._subscribe_active_properties()
        elif power_state is None:
            _LOGGER.debug("Unknown state %s, skipping active properties", state)

        data.update(await self._get_ready_timeout())

        self._apply_caches(data)
        self._apply_phase(data)
        self._apply_shadow(data)
        self._apply_update_interval(state)

        _LOGGER.debug("Updated data: %s", data)

        # Close connection after successful update to prevent leaks
        # Connection will be re-established on next update
        if CLOSE_CONNECTION_AFTER_UPDATE:
            try:
                await self.device.disconnect()
                _LOGGER.debug("Closed connection after update")
            except (BarcoConnectionError, OSError) as err:
                _LOGGER.debug("Error closing connection: %s", err)

        return data

    def _apply_caches(self, data: dict[str, Any]) -> None:
        """
        Carry option lists across states that cannot report them.

        The projector only lists profiles, presets and sources while it is
        powered up. Remembering the last known lists keeps the select entities
        showing real options instead of an empty list in standby.
        """
        profiles = data.get("profiles")
        if profiles:
            self._cached_profiles = list(profiles)
        elif self._cached_profiles:
            data["profiles"] = list(self._cached_profiles)

        sources = data.get("available_sources")
        if sources:
            self._cached_sources = list(sources)
        elif self._cached_sources:
            data["available_sources"] = list(self._cached_sources)

        assignments = data.get("preset_assignments")
        if assignments:
            self._cached_preset_assignments = dict(assignments)
        elif self._cached_preset_assignments:
            data["preset_assignments"] = dict(self._cached_preset_assignments)
            data["available_presets"] = sorted(self._cached_preset_assignments)

    @property
    def phase(self) -> Phase | None:
        """Return the currently resolved lifecycle phase."""
        return self._phase

    @property
    def push_active(self) -> bool:
        """Return True while the projector is pushing property changes."""
        return self._push_active

    @property
    def unique_id(self) -> str:
        """
        Return unique ID for this coordinator.

        Prefers serial number from device, falls back to deterministic hash
        of host:port if serial number is unavailable.

        Returns:
            Stable unique identifier that never changes for the same device.

        """
        if self.data and self.data.get("serial_number"):
            return self.data["serial_number"]

        _LOGGER.debug(
            "Using fallback unique_id for %s:%s",
            self.device.host,
            self.device.port,
        )
        return self._fallback_id


def _as_float(value: Any) -> float | None:
    """Best-effort float conversion that never raises."""
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _signal_detected(value: Any) -> bool:
    """
    Decide whether a ``detectedsignal`` descriptor means "signal present".

    The descriptor is a fully populated object whether or not anything is
    connected - with no signal it is all zeroes and empty strings rather than
    empty or absent. Treating "non-empty" as a signal would therefore report a
    lock permanently. The ``active`` flag is the field that actually answers
    the question; resolution and pixel rate are used only as a fallback for
    firmware that omits it.
    """
    if not isinstance(value, dict):
        # Nothing documented returns a non-object here; be conservative.
        return bool(value) and value is not True

    if "active" in value:
        return bool(value["active"])

    return bool(
        value.get("pixel_rate")
        or (value.get("horizontal_resolution") and value.get("vertical_resolution"))
    )
