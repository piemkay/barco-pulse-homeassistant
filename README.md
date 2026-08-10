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

`sensor.<name>_state` reports the projector's raw `system.state`, which uses
`ready` for two different situations: a few seconds before `on` during a
power-up, and several minutes before `standby` during a cooldown.
`sensor.<name>_phase` resolves that ambiguity using the projector's
`system.targetstate`, falling back to the previous state when the firmware does
not report one. With nothing to go on it reports `cooling`, which is the safe
reading — the alternative would declare a projector ready that is still on its
way down.

`sensor.<name>_phase_remaining` counts down the current transition in seconds.
The cooling leg uses the projector's own `system.ready.timeout.remaining` where
available, so no per-model constants are involved; the warm-up leg and the
`deconditioning` window fall back to measured defaults.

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
