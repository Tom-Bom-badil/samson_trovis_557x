[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-%2341BDF5.svg)](https://www.home-assistant.io)
[![Custom integration](https://img.shields.io/badge/Custom%20Integration-%2341BDF5.svg)](https://www.home-assistant.io/getting-started/concepts-terminology)
[![HACS Listing](https://img.shields.io/badge/HACS%20Listing-default-green.svg)](https://github.com/hacs)
[![Maintenance](https://img.shields.io/badge/Maintained%3F-yes-green.svg)](https://GitHub.com/Tom-Bom-badil/samson_trovis_557x/graphs/commit-activity)
[![HA Analytics](https://img.shields.io/badge/dynamic/json?url=https://analytics.home-assistant.io/custom_integrations.json&query=$.samson_trovis_557x.total&label=HA%20Analytics&suffix=%20active%20installations%20%2A&color=green)](https://analytics.home-assistant.io/)
<!-- [![Release](https://img.shields.io/github/v/release/Tom-Bom-badil/samson_trovis_557x?include_prereleases&color=green)](https://github.com/Tom-Bom-badil/samson_trovis_557x/releases) -->
<!-- [![CI](https://img.shields.io/github/actions/workflow/status/Tom-Bom-badil/samson_trovis_557x/ci.yml?branch=main&label=CI&color=green)](https://github.com/Tom-Bom-badil/samson_trovis_557x/actions/workflows/ci.yml) -->


<sup><sub>* Less than ¼ of all HA users have opted in to HA Analytics to share their usage data, so the actual number of installations is likely way higher.</sub></sup>

---

## Samson Trovis 557x – Home Automation Integrations

<img width="100%" alt="SAMSON TROVIS controllers" src="https://github.com/user-attachments/assets/2afe0be0-614a-4dbd-9fdc-4132434ffd36" />

<br/>

This is a Home Assistant custom integration for monitoring and adjusting
SAMSON TROVIS 557x heating controllers over Modbus, including compatible
OEM variants from Sauter, Pewo, Yados and others.

It is the successor of previous Trovis projects that have been around since ~2016, and of the HA Modbus YAML configuration for Trovis that has grown over the last couple of years.

The integration is primarily intended for easy monitoring of already
commissioned heating systems, and for occasional parameter fine tuning.

Controller model, configured hydronic system, heating circuit roles and physical sensor inputs are detected on startup. After probing,
a matching Home Assistant device and entity structure are automatically created.

The TROVIS controller continues to perform the actual heating control. Home
Assistant reads its operating state and, when explicitly enabled, writes
supported settings back to it.

## 👉 Installation

It is recommended to install the integration through HACS, restart Home Assistant and add
**SAMSON TROVIS 557x** under **Settings → Devices & services → Add integration**. See the [Installation and Setup](https://github.com/Tom-Bom-badil/samson_trovis_557x/wiki/Installation-and-setup) section of the wiki for detailed instructions.

### Optional weekly programs

With a compatible `trovis-modbus` version and firmware newer than 1.85,
**Configure → Read weekly programs** enables diagnostic sensors
for available heating circuits, domestic hot water and circulation.
The option is off by default. When enabled, the integration reads the
[weekly programs](https://github.com/Tom-Bom-badil/samson_trovis_557x/wiki/Zeitsteuerungsprogramme)
hourly and when the controller profile or available programs change.
New programs get sensors automatically. A temporary read error triggers a
retry on the first regular poll after one minute.
Each sensor shows scheduled hours per week. Its
`monday` through `sunday` attributes list local time windows such as
`06:00-22:00`. Overrides and holidays may change actual operating times.

#### Replace one day

Editing requires the library's single-attempt writer support. Core's default
driver retries a busy response. For `modbus-connection` 4.12.8 with
`tmodbus` 1.1.0, the integration disables these retries for the six-register
day write only. Other driver versions remain read-only for weekly programs.
This does not change the controller's write-access handshakes or other clients.

Select one weekly program
sensor by entity ID and enable the controller's **Write access** switch.
The action replaces all windows for one weekday. Copy the day's current
attribute into `expected` and provide the complete new list in `windows`.
Use up to three separate, ordered windows on a 15-minute grid. Use
`24:00` only as an end time. An empty list (`[]`) clears the entire day.

```yaml
action: samson_trovis_557x.set_weekly_program_day
target:
  entity_id: sensor.example_rk1_weekly_program
data:
  day: monday
  expected: ["06:00-22:00"]
  windows: ["06:00-08:00", "16:00-22:00"]
  confirm: true
```

The action fails if the sensor is missing or unavailable, or if the
controller's week no longer matches the sensor snapshot. After an edit,
check the sensor and turn write access off. If the library cannot verify
a day write, only that schedule becomes unavailable. Editing resumes when
a regular poll successfully reads it again. Check the controller before
retrying an unconfirmed change.

## 👉 Supported controllers

The following controllers are currently supported:

- SAMSON TROVIS 5573, 5573-1, 5575, 5576, 5578, 5578-E, 5579
- SAUTER EQJW-126F001, -146F001, -146F002, -246F002, -246F003
- YADOS YADO\|MATIC 01, 01-0003, 03, 03-1003, 08
- PEWO PCR06

(for more details, see the [project wiki](https://github.com/Tom-Bom-badil/samson_trovis_557x/wiki/Supported-controllers))

## 👉 Features

Depending on the controller and it's hydronic configuration, the integration
provides:

- UI-based setup without YAML editing,
- native Modbus TCP, RTU over TCP, serial or proxied serial Modbus connections,
- support for multiple heating controllers,
- automatic controller model and hydronic system identification,
- model-, role-, and configuration-aware entity creation,
- linked sub-devices for sensors, Rk1-Rk4, solar and buffer-tank functions,
- Home Assistant `sensor`, `binary_sensor`, `number`, `select`, `switch`, `date`,
  `time`, `climate` and `water_heater` entities,
- grouped reads and validated register and coil writes,
- a controller-level **Write access** safety switch,
- German and English translations.

## 👉 Documentation: Wiki

Lots of in-depth insights into how everything works, including installation
instructions, hardware / adapter configuration and tests, troubleshooting guides and technical backgrounds as well as basics on the technologies used in the project can be found on the [project wiki](https://github.com/Tom-Bom-badil/samson_trovis_557x/wiki). The Wiki (and also the discussions section of the project repo) have grown over the last ~10 years, so you can find a lot of useful information there.

## 👉 Issues, questions, feature or change requests: Discussions

If you come across any issues, run into trouble during wiring or installation, or have suggestions on how to improve the integration: Please use the [discussions](https://github.com/Tom-Bom-badil/samson_trovis_557x/discussions) on GitHub.

## 👉 Contributions welcome!

Pull requests, improvements and feedback in general are always appreciated! Please check the [dev docs](https://github.com/Tom-Bom-badil/samson_trovis_557x/wiki/Contributions-workflow) on the Wiki for more details and developer documentation.

## 👉 Related projects

- [`trovis-modbus`](https://github.com/Tom-Bom-badil/trovis-modbus) -
  a backend neutral library that contains the Trovis data model and read/write logic,
- [`modbus-connection`](https://github.com/home-assistant-libs/modbus-connection) -
  a backend-neutral Modbus API that is used internally by the integration.

<br/><br/>

<p align="center">
  <strong><em>♥️ Thank you for using this integration, and for your feedback! ♥️</em></strong>
</p>
