# Changelog

## Unreleased

### Added

- Preheater active binary sensor (`preheater_active`) created dynamically when
  exposed by `ui_diagram_scheme`.
- `preheater_type` attribute on the preheater factor sensor, for example
  `ELECTRO_PWM`, when the unit reports it.

## 1.2.4 — 2026-12-04

### Added

- Preheater factor sensor (`preheater_factor`, `%`) created dynamically when
  exposed by `ui_diagram_scheme` (#10).
- Supply and extract airflow sensors (`supply_airflow` and `extract_airflow`,
  `m³/h`) created dynamically when `flow_sup` and `flow_eta` are exposed by the
  unit (#11).

### Changed

- Updated README installation instructions to lead with direct search in the
  Home Assistant Marketplace catalog and remove HACS steps.

## 1.2.3 — 2026-11-10

### Fixed

- Prevent websocket debug logs from exposing login credentials and session tokens.
  Log only message endpoints and IDs, and omit raw undecodable or non-object
  payloads so fragmented authentication replies are safe to log as well.
- Stop logging raw UDP discovery packets, MAC addresses and production
  numbers in discovery debug logs.

## 1.2.2 — 2026-11-07

### Added

- Add a requested ventilation airflow number entity for units controlled in m³/h.
- Add Czech translations and translation keys for entity names.

### Maintenance

- Add the GPL-3.0 license, retaining attribution to the original project.
- Add HACS and hassfest validation on pushes, pull requests, and a daily schedule.
- Add the issue tracker URL and correct the code owner handle in the manifest.
- Remove the unsupported `iot_class` setting from `hacs.json`; the integration
  manifest continues to declare local polling.
- Keep protocol notification translations in separate resource files so Home
  Assistant translation validation accepts the integration without changing
  notification messages or language fallback.

### Changed

- Document Marketplace installation and add direct Marketplace and HACS install
  buttons, retaining instructions for older Home Assistant versions.
- Use the official aMotion branding for the integration instead of the general
  Atrea branding, making the supported control system easier to identify.
- Provide local brand icons at 256 × 256 and 512 × 512 pixels for Home Assistant
  2026.3 and newer. The square aMotion icon also serves as the integration logo.

Existing configuration is preserved. The branding and validation changes do not
change existing entity identifiers or device control behavior.
