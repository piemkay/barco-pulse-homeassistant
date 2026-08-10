"""Constants for Barco Pulse integration."""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum

# Integration metadata
DOMAIN = "barco_pulse"
NAME = "Barco Pulse"
ATTRIBUTION = "Data provided by Barco Pulse Projector"
MANUFACTURER = "Barco"
MODEL_PREFIX = "Pulse"

# Network configuration
DEFAULT_PORT = 9090
DEFAULT_TIMEOUT = 10
# Keep persistent connections for better performance
# Connection cleanup is handled on errors and shutdown
CLOSE_CONNECTION_AFTER_UPDATE = False


class PowerState(StrEnum):
    """
    Power states for Barco Pulse projector.

    Mirrors the ``system.state`` enum documented in the Pulse JSON-RPC
    reference (section 7.0.480).
    """

    ON = "on"
    READY = "ready"
    CONDITIONING = "conditioning"
    DECONDITIONING = "deconditioning"
    STANDBY = "standby"
    ECO = "eco"
    BOOT = "boot"
    SERVICE = "service"
    ERROR = "error"


class Phase(StrEnum):
    """
    Unambiguous lifecycle phase derived from the raw power state.

    ``system.state`` reports ``ready`` both on the way up (just before ``on``)
    and on the way down (several minutes before ``standby``). Consumers need to
    tell those apart, so the coordinator collapses the raw state into one of
    these values.
    """

    OFF = "off"
    WARMING = "warming"
    ON = "on"
    COOLING = "cooling"
    ERROR = "error"


# State groups
ACTIVE_STATES: frozenset[PowerState] = frozenset(
    {
        PowerState.ON,
        PowerState.READY,
        PowerState.CONDITIONING,
        PowerState.DECONDITIONING,
    }
)

STANDBY_STATES: frozenset[PowerState] = frozenset(
    {
        PowerState.STANDBY,
        PowerState.ECO,
        PowerState.BOOT,
    }
)

# States that, when entered, mean the projector has been power cycled and any
# shadowed profile/preset selection is no longer valid.
POWER_CYCLE_STATES: frozenset[PowerState] = STANDBY_STATES

# Raw states that map onto a phase without needing any history
PHASE_BY_STATE: dict[PowerState, Phase] = {
    PowerState.STANDBY: Phase.OFF,
    PowerState.ECO: Phase.OFF,
    PowerState.BOOT: Phase.OFF,
    PowerState.CONDITIONING: Phase.WARMING,
    PowerState.ON: Phase.ON,
    # A projector in service mode has its illumination running, so from a
    # consumer's point of view it behaves like ``on``.
    PowerState.SERVICE: Phase.ON,
    PowerState.DECONDITIONING: Phase.COOLING,
    PowerState.ERROR: Phase.ERROR,
}

# Target states that disambiguate a ``ready`` reading. ``system.targetstate``
# reports where the unit is heading, which is authoritative and - unlike
# tracking the previous state - survives a restart of the integration.
WARMING_TARGET_STATES: frozenset[PowerState] = frozenset(
    {
        PowerState.ON,
        PowerState.CONDITIONING,
    }
)

COOLING_TARGET_STATES: frozenset[PowerState] = frozenset(
    {
        PowerState.STANDBY,
        PowerState.ECO,
        PowerState.BOOT,
        PowerState.DECONDITIONING,
    }
)

# Previous raw states used to disambiguate ``ready`` when the projector does
# not report a useful ``system.targetstate``.
WARMING_PREDECESSORS: frozenset[PowerState] = frozenset(
    {
        PowerState.STANDBY,
        PowerState.ECO,
        PowerState.BOOT,
        PowerState.CONDITIONING,
    }
)

COOLING_PREDECESSORS: frozenset[PowerState] = frozenset(
    {
        PowerState.ON,
        PowerState.DECONDITIONING,
        PowerState.SERVICE,
    }
)

# Phases that represent an in-progress transition and therefore have a
# meaningful remaining time.
TRANSITIONAL_PHASES: frozenset[Phase] = frozenset({Phase.WARMING, Phase.COOLING})

# Polling intervals per state
POLLING_INTERVALS: dict[PowerState, timedelta] = {
    PowerState.ON: timedelta(seconds=2),
    PowerState.READY: timedelta(seconds=2),
    PowerState.CONDITIONING: timedelta(seconds=5),
    PowerState.DECONDITIONING: timedelta(seconds=5),
    PowerState.STANDBY: timedelta(seconds=30),
    PowerState.ECO: timedelta(seconds=30),
    PowerState.BOOT: timedelta(seconds=5),
    PowerState.SERVICE: timedelta(seconds=10),
    PowerState.ERROR: timedelta(seconds=30),
}

DEFAULT_POLLING_INTERVAL = timedelta(seconds=10)

# When property subscriptions are active the projector pushes changes, so
# polling only has to act as a safety net in case a notification is missed or
# the subscription silently lapses.
PUSH_POLLING_INTERVAL = timedelta(seconds=90)

# Properties subscribed to when the projector supports property.subscribe.
#
# The split matters. Verified on an HDR CS (firmware 2.3.19): in standby the
# projector's object tree contains no `illumination`, `image` or `profile`
# object at all, so subscribing to anything under them fails with -32601. A
# batched subscribe is all-or-nothing, so mixing the two groups in one call
# means no subscription at all whenever the projector happens to be off.
CORE_SUBSCRIBED_PROPERTIES: tuple[str, ...] = (
    "system.state",
    "system.targetstate",
)

# Only exist while the projector is powered up, so they are subscribed to
# separately and re-attempted whenever it becomes active.
ACTIVE_SUBSCRIBED_PROPERTIES: tuple[str, ...] = (
    "illumination.sources.laser.power",
    "image.window.main.source",
)

SUBSCRIBED_PROPERTIES: tuple[str, ...] = (
    *CORE_SUBSCRIBED_PROPERTIES,
    *ACTIVE_SUBSCRIBED_PROPERTIES,
)

# Fallback transition timings, in seconds.
#
# These are only used when the projector does not expose a live countdown for
# the leg in question. They were measured on an HDR CS (firmware 2.3.19) over
# ten days of recorded state history, and are deliberately conservative:
# reporting slightly too much remaining time is safer than declaring a
# projector ready before it is.
DECONDITIONING_SECONDS = 180.0  # deconditioning -> ready
COOLING_READY_SECONDS = 312.0  # ready (cooling) -> standby, if no live countdown
CONDITIONING_SECONDS = 12.0  # standby -> conditioning -> on
WARMUP_SECONDS = 7.0  # standby -> ready -> on

# Configuration keys
CONF_AUTH_CODE = "auth_code"

# API constants
PRESET_ASSIGNMENT_TUPLE_SIZE = 2  # [preset_num, profile_name]
PRESET_MAX_NUMBER = 29  # Presets range from 0 to 29 (30 total)

# Storage
STORAGE_VERSION = 1
STORAGE_KEY_TEMPLATE = f"{DOMAIN}.shadow.{{entry_id}}"

# Entity attribute keys
ATTR_LASER_POWER = "laser_power"
ATTR_SOURCE = "source"
ATTR_STATE = "state"
ATTR_MODEL = "model"
ATTR_SERIAL_NUMBER = "serial_number"
ATTR_FIRMWARE_VERSION = "firmware_version"
ATTR_BRIGHTNESS = "brightness"
ATTR_CONTRAST = "contrast"
ATTR_SATURATION = "saturation"
ATTR_HUE = "hue"
ATTR_PHASE = "phase"
ATTR_PHASE_REMAINING = "phase_remaining"
ATTR_VERIFIED = "verified"
ATTR_SHADOW_SOURCE = "shadow_source"
