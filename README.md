# Barco Pulse Home Assistant Integration

A custom Home Assistant integration for controlling Barco Pulse projectors.

## Features

- **Power Control**: Turn your projector on/off
- **Input Source Selection**: Switch between HDMI, DisplayPort, and other inputs
- **Illumination Control**: Adjust laser power settings
- **Picture Settings**: Control brightness, contrast, and other picture parameters
- **Status Monitoring**: Monitor projector state, temperature, and runtime hours
- **Unambiguous Phase**: An `off / warming / on / cooling / error` phase plus a
  remaining-time countdown, so automations can tell a projector that is warming
  up from one that is minutes away from standby
- **Push Updates**: Subscribes to projector property changes instead of waiting
  for the next poll

## Installation

### HACS (Recommended)

1. Open HACS in your Home Assistant instance
2. Add this repository as a custom repository
3. Search for "Barco Pulse" and install
4. Restart Home Assistant

### Manual Installation

1. Copy the `custom_components/barco_pulse` folder to your Home Assistant's `custom_components` directory
2. Restart Home Assistant

## Configuration

1. Go to **Settings** → **Devices & Services**
2. Click **Add Integration**
3. Search for "Barco Pulse"
4. Enter your projector's IP address
5. (Optional) Enter the authentication code if your projector requires one

## Supported Entities

- **Binary Sensors**: Power state, input signal lock
- **Sensors**: Power state, phase, phase remaining, laser power, current source,
  and diagnostics (serial number, model, firmware)
- **Switches**: Power control
- **Select**: Input source selection, preset activation, profile activation
- **Number**: Illumination power, picture adjustments
- **Remote**: Send remote control commands (compatible with Unfolded Circle Remote 3)

### Phase vs. state

`sensor.<name>_state` reports the projector's raw `system.state`. That value is
awkward to automate against for two reasons:

- It uses `ready` for two opposite situations — seconds before `on` during a
  power-up, and several minutes before `standby` during a cooldown.
- It lags. On the measured HDR CS the projector stayed in `standby` for roughly
  50 seconds after being told to power on before the state moved at all.

`sensor.<name>_phase` reports `off / warming / on / cooling / error` instead. It
is derived from `system.targetstate`, which names the *next* step rather than
the final destination, so the direction of travel comes from comparing the two:

```
standby → ready → conditioning → on      (target runs one step ahead)
```

That makes a power-on or a shutdown visible as soon as it is ordered rather
than once the state catches up.

The target does not describe every moment, though. It moves only when the next
step is imminent, which on a measured cooldown meant:

| Situation | `state` | `targetstate` |
|---|---|---|
| Warming, about to reach `on` | `ready` | `conditioning` (within ~40 ms) |
| Cooling, 300 s from standby | `ready` | `ready` |
| Cooling, last ~13 s | `ready` | `standby` |

So a target that has moved on means warming; one that has not means the
transition is mid-step. There the previous state decides, and failing that the
phase reports `cooling`. That default is doing real work rather than breaking a
tie: during the 300-second cooling window nothing in the projector's own state
distinguishes it from a projector idling at `ready`, so it is the only thing
keeping a Home Assistant restart in that window from claiming the projector is
ready to use.

`sensor.<name>_phase_remaining` counts down the current transition in seconds.
The cooling `ready` leg uses the projector's own
`system.ready.timeout.remaining`, so no per-model constant is involved there;
the other legs fall back to measured defaults.

### Input signal lock

`binary_sensor.<name>_input_locked` reports whether a signal is present on the
connectors feeding the active source, read from
`image.connector.<name>.detectedsignal`. `state == "on"` is reached seconds
after a power-on, long before anything is displayed, so this is the signal to
gate an input switch on rather than power alone.

Note that the projector returns a fully populated signal descriptor whether or
not anything is connected — with no signal it is all zeroes and empty strings,
never absent. The entity uses the descriptor's `active` flag rather than
treating "a value was returned" as a lock.

### Profile and preset values

The Pulse API has no way to report which profile or preset is currently active —
activating one just applies a bundle of settings. `select.<name>_profile` and
`select.<name>_preset` therefore report the last value this integration
activated, carrying `verified: false` in their attributes so consumers can tell
a shadowed value from a real readback. The value is persisted across Home
Assistant restarts and cleared whenever the projector reaches standby.

## Unfolded Circle Remote 3 Support

This integration is fully compatible with the **Unfolded Circle Remote 3**! The `remote.barco_pulse_remote` entity supports:

- Power control (on/off)
- Input source switching (`source_HDMI 1`, etc.)
- Preset activation (`preset_0` through `preset_29`)
- Profile activation (`profile_Cinema`, `profile_Gaming`, etc.)

**Quick Start**:
```yaml
# Activate Cinema preset
service: remote.send_command
target:
  entity_id: remote.barco_pulse_remote
data:
  command: preset_1

# Switch to HDMI 1 and activate Gaming profile
service: remote.send_command
target:
  entity_id: remote.barco_pulse_remote
data:
  command:
    - source_HDMI 1
    - profile_Gaming
```

📖 **See**: [`UNFOLDED_CIRCLE_REMOTE_INTEGRATION.md`](UNFOLDED_CIRCLE_REMOTE_INTEGRATION.md) for complete UC Remote setup guide

🚀 **Quick Reference**: [`UC_REMOTE_QUICK_REFERENCE.md`](UC_REMOTE_QUICK_REFERENCE.md) for command examples

## Requirements

- Home Assistant 2024.1.0 or newer
- Barco Pulse projector with network connectivity
- Projector must be accessible on the network. Make sure your firewall allows TCP connections to the corresponding port (default: 9090).

## Compatibility

This integration has only been tested with the Barco Hodr CS projector. It uses the Barco Pulse JSON-RPC API for communication.

## Development

```bash
python3 -m pip install -r requirements-test.txt
python3 -m pytest
```

Linting and formatting use [ruff](https://docs.astral.sh/ruff/):

```bash
./scripts/lint
```

## Support

For issues and feature requests, please use the [GitHub issue tracker](../../issues).

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
