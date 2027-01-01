# Atrea aMotion for Home Assistant

Home Assistant custom integration for Atrea HRV and ERV units equipped with the aMotion control system.

The integration uses local websocket communication and is designed around the reality that aMotion is not just a thermostat-style device. Depending on the unit capabilities, it can expose ventilation control, comfort control, bypass control, and telemetry.

## Dashboard Card

A dedicated Lovelace card for this integration is available here:
[alexelite/atrea-amotion-card](https://github.com/alexelite/atrea-amotion-card)

### Preview

<p align="center">
  <img src="images/main.png" width="400">
</p>

## Current Direction

The integration is being refactored to be capability-driven.

That means entity creation is based on what the unit actually exposes at runtime, especially through:

- `discovery`
- `ui_control_scheme`
- `ui_diagram_scheme`
- `ui_info`

For units like the currently tested Elementary aM-CE board, the intended entity model is:

- separate `fan` entities for supply and extract when independent fan control is available
- a `climate` entity for temperature request and work regime
- a `select` entity for bypass mode when bypass control is exposed
- `sensor` entities for telemetry and active states

<!-- ha-marketplace:exclude-start -->

## Installation

### Marketplace (Home Assistant 2026.11 and newer)

Atrea aMotion is listed in the Home Assistant Marketplace catalog under `Settings` -> `Marketplace`.
You can search for `Atrea aMotion` directly in Marketplace, or use the button below to open it in your Home Assistant instance:

[![Open in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=alexelite&repository=atrea_amotion&category=integration)

1. Open `Settings` -> `Marketplace` in Home Assistant (or click the button above), search for `Atrea aMotion`, and select `Install`.
2. Follow any restart prompt from Home Assistant.
3. Go to `Settings` -> `Devices & services` -> `Add integration`, search for `Atrea aMotion`, and configure your unit.

### HACS (Home Assistant versions before 2026.11)

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=alexelite&repository=atrea_amotion&category=integration)

1. Open HACS in Home Assistant.
2. Go to `Integrations`.
3. Open the menu and choose `Custom repositories`.
4. Add `https://github.com/alexelite/atrea_amotion` as an `Integration`.
5. Search for `Atrea aMotion`.
6. Install it.
7. Restart Home Assistant.
8. Add the integration from `Settings` -> `Devices & services`.

### Manual

1. Copy `custom_components/atrea_amotion` into your Home Assistant `custom_components` directory.
2. Restart Home Assistant.
3. Add the integration from `Settings` -> `Devices & services`.

<!-- ha-marketplace:exclude-end -->

## Configuration

Before setting up the integration, make sure the unit has a local user account configured. The integration requires local username/password authentication and cannot access the unit without a local user.

The permissions of that account, set in the unit's web interface, decide what the integration can do:

| Function | Required permission |
| --- | --- |
| Temperatures, fan values, states, filter dates and other monitoring | None beyond a valid login |
| Operating mode, fan power, temperature and bypass | **Control** or **Administrator** |
| Advanced settings (for example season switching and temperature hysteresis) | **Administrator** |
| Unit name, Modbus TCP and automatic update switches | **Administrator** |
| Filter replacement confirmation and unit reboot | **Administrator** |

For full functionality, enable **Administrator**; it also covers **Control**. Because an administrator can also manage the unit's users and network, use a separate account with its own password for Home Assistant.

If you change the permissions later, reload the integration.

The integration can automatically discover compatible units on your local network during setup.

If a unit is found, it will be shown in the config flow so you can select it and enter only the login details. Units that are already configured in Home Assistant are marked in the list.

If nothing is discovered, you can still continue by entering the host manually. The integration can also help recover from IP address changes by recognizing the same unit again when possible.

The integration connects directly to the unit over the local network.

### Sensors connected to the unit

Humidity, CO2 and other measured inputs configured in the unit appear as sensors, with the names set in the unit's web interface. Contact inputs are not included.

Units ship with an example input named `Example: analog input (CO2)`. It reports a value even when nothing is connected, so its sensor is disabled by default. Enable it in Home Assistant if you connected a real sensor to that input.

## Data updates and connection recovery

The integration receives live events over the local websocket and polls once
per minute to refresh values that are not pushed by the unit. After a control
change it requests immediate readback and two follow-up refreshes five seconds
apart.

While a unit is offline, reconnect attempts wait 60, 120, 240, then at most 300
seconds after failed attempts complete. Commands share the same recovery limit;
they do not start additional reconnect attempts during the waiting period.

After two failed connection attempts, the integration also searches for the unit
through UDP discovery, at most once every five minutes. A changed address is
accepted only for the configured production serial. The address is saved and
Home Assistant automatically reloads that entry, preserving device and entity
references. Discovery requires UDP broadcast connectivity to the unit. Units
without a saved serial continue reconnecting to their configured address.

## Status

This project is actively evolving.

The current implementation focuses on:

- local websocket transport
- capability discovery
- separate supply and extract fan support
- climate support for work regime and target temperature
- bypass control as a select entity
- telemetry and active-state sensors
- fan setpoint sensors for requested supply / extract speed, plus actual fan factor telemetry
- bypass/runtime sensors such as `bypass_estim`, `damper_io_state`, and fan operating hours
- filter/service sensors such as next filter check, last filter replacement, days remaining, and maintenance registers
- localized active-state notifications derived from websocket `states.active` plus `baseStates`
- a card-ready notification payload exposed on the `climate` entity attributes and the `active_notifications` sensor
- a button action to confirm filter replacement and reset the filter interval on the unit
- switch actions to enable or disable Modbus TCP and firmware auto update
- a maintenance button to request a unit reboot
- a text action to edit the unit name from Home Assistant

Some protocol features are intentionally documented first and planned for later implementation, especially:

- temporary override duration and automatic rollback
- scenes
- calendars
- triggers
- Modbus TCP support
- broader support validation across more aMotion variants

## Hardware identity in 1.2.0

Devices and entities now use the production serial number (the SN displayed in
discovery), rather than the configured name and IP address. The chosen identity
is saved in the config entry, and the serial is also shown in device information.
Rediscovery requires the saved serial to match, even if another unit has the same
name, IP, or credentials. Units without a serial use a persisted board identifier
or config-entry identifier. Disconnected entities are unavailable until fresh
live and filter data arrive. Filter days remaining are calculated from the unit's
due date using Home Assistant's configured timezone.

Existing installations migrate automatically after the unit's serial is verified
and before any entities are loaded. Migration changes internal identifiers while
preserving device IDs, entity IDs, names, user settings and history references.
No manual `.storage` edits or changes to automation targets are needed. A backup
before the update is recommended.

If an IP change has already created duplicate devices, the earliest device remains
the primary device. Existing duplicate entities stay operational as compatibility
aliases connected to the same unit, including their original device references.
The duplicate remains visible until its references are reviewed and it can be
removed deliberately. This preserves automations using either set of entities;
it does not merge their recorded histories. Subsequent restarts or IP changes do
not create further copies. Old `amotionatrea` integration records are untouched.
Conflicting hardware identities stop migration before any registry record changes.

## Protocol Notes

Working protocol and entity-model notes are kept here:

- `docs/WEBSOCKET_API.md`
- `docs/ENTITY_STRATEGY.md`

These files are meant to be the reference for future changes so the integration stays coherent as more capabilities and unit variants are added.

## Localized Notifications

The integration now treats websocket active states as a first-class UI model instead of exposing only raw booleans.

Observed pipeline:

```text
ui_info.states.active
        +
ui_diagram_scheme.baseStates
        +
state_translations/en.json state_messages
        ↓
normalized notifications payload
```

The coordinator builds a stable per-message structure with fields such as:

- `id`
- `code`
- `purpose`
- `severity`
- `kind`
- `prefix`
- `message`
- `message_code`
- `full_message`

This normalized payload is exposed in two places:

- `climate` attributes:
  - `notifications`
  - `warning_count`
  - `fault_count`
  - `highest_severity`
  - `primary_message`
  - `has_warning`
  - `has_fault`
- `sensor.active_notifications`:
  - state = normalized notification count
  - attributes = same aggregate payload as above

The dedicated Lovelace card is expected to consume that normalized payload directly and only fall back to generic `warning` / `fault` flags when paired with an older integration build.

## Attribution

This project is licensed under [GPL-3.0](LICENSE).

This integration was inspired by and originally derived from the work of `@xbezdick` on an earlier aMotion Atrea integration.

That earlier work helped establish the initial Home Assistant support path for aMotion units. This project continues from that starting point but expands the design toward a broader multi-platform model, because the aMotion system exposes much more than a single `climate` abstraction can comfortably represent.

## Notes

- This integration uses local websocket communication.
- Cloud access is not required for the observed local control flow.
- Different aMotion boards and unit configurations may expose different capabilities, so runtime detection is preferred over hardcoded assumptions.
