# Proxmox MQTT Monitor

A small Python daemon for **Proxmox VE** that collects host metrics and the
status of every virtual machine, packages them into one JSON object, and
publishes that object to one or more MQTT topics on another computer.

Collected data:

- Total CPU usage (%)
- Usage of every logical CPU core (%)
- RAM usage (%) and swap usage
- Network throughput (bytes/s and Mbit/s), total and per interface
- CPU temperature (°C)
- Power usage: whole-system watts via IPMI and/or CPU package watts via RAPL
- Every QEMU VM on the local Proxmox node and its current status
- Optional: every LXC container on the local node and its status

The MQTT destination, publish topics, and update interval all live in
`config.json`.

## Files

| File | Purpose |
| --- | --- |
| `proxmox_mqtt_monitor.py` | The monitor/publisher |
| `config.json` | Active configuration; edit this before running |
| `config.example.json` | Pristine configuration template |
| `requirements.txt` | Python dependency (`paho-mqtt`) |
| `proxmox-mqtt-monitor.service` | systemd unit for running at boot |
| `tests/` | Unit tests using fake `/proc`, sysfs, and VM output |

## Requirements

- A Proxmox VE host (the script uses the local `pvesh` API for VM status)
- Python 3.7 or newer
- `paho-mqtt` 1.6 or newer
- An MQTT broker running on a **different computer**, reachable from the
  Proxmox host
- Optional: `ipmitool` and a working local IPMI/DCMI interface for
  whole-system power. CPU package power via RAPL needs no extra package.
- Root privileges (the local `pvesh` API only allows root, and some
  temperature sensors are root-readable)

## Install on the Proxmox host

1. Copy the project to `/opt/proxmox-mqtt-monitor`:

   ```sh
   sudo mkdir -p /opt/proxmox-mqtt-monitor
   sudo cp proxmox_mqtt_monitor.py config.example.json requirements.txt \
       README.md proxmox-mqtt-monitor.service /opt/proxmox-mqtt-monitor/
   cd /opt/proxmox-mqtt-monitor
   ```

2. Install the MQTT library. On Proxmox VE 8, the Debian package is the
   simplest option:

   ```sh
   sudo apt-get update
   sudo apt-get install -y python3-paho-mqtt
   ```

   If that package is unavailable, use pip:

   ```sh
   sudo python3 -m pip install --upgrade -r requirements.txt
   ```

   If pip refuses with `externally-managed-environment` (Proxmox VE 8 and
   newer), add `--break-system-packages`:

   ```sh
   sudo python3 -m pip install --break-system-packages --upgrade -r requirements.txt
   ```

   Verify it:

   ```sh
   python3 -c "import paho.mqtt.client; print('paho-mqtt OK')"
   ```

   For whole-system power, install `ipmitool` as well (optional):

   ```sh
   sudo apt-get install -y ipmitool
   ```

3. Create and edit the active configuration:

   ```sh
   sudo cp config.example.json config.json
   sudo nano config.json
   sudo chmod 600 config.json
   ```

   Point `destination.host` at the **other computer** running the broker, for
   example `192.168.1.50`. Do not use `127.0.0.1` or `localhost`: that would
   point at the Proxmox host itself. Set each `publish_targets[].topic` to the
   topic(s) you want to publish to, and set `interval_seconds` to the desired
   update frequency.

4. Print one sample without contacting MQTT:

   ```sh
   sudo python3 /opt/proxmox-mqtt-monitor/proxmox_mqtt_monitor.py \
       --config /opt/proxmox-mqtt-monitor/config.json --once --dry-run
   ```

   This takes a 1-second sample and prints the JSON to stdout. No broker and
   no `paho-mqtt` are needed for this check. Inspect `vms`, `errors`, and
   `cpu.temperature_c` before continuing.

5. Publish one real sample:

   ```sh
   sudo python3 /opt/proxmox-mqtt-monitor/proxmox_mqtt_monitor.py \
       --config /opt/proxmox-mqtt-monitor/config.json --once
   ```

## Configuration reference

```json
{
  "destination": {
    "host": "192.168.1.50",
    "port": 1883,
    "client_id": "proxmox-pve1",
    "username": "",
    "password": "",
    "keepalive": 60,
    "tls": {
      "enabled": false,
      "ca_cert": null,
      "client_cert": null,
      "client_key": null,
      "insecure": false
    }
  },
  "publish_targets": [
    {"topic": "proxmox/pve1/state", "qos": 1, "retain": true},
    {"topic": "monitoring/proxmox/pve1", "qos": 0, "retain": false}
  ],
  "interval_seconds": 15,
  "network_interfaces": null,
  "cpu_temperature_path": null,
  "power_source": "auto",
  "power_ipmi_command": ["ipmitool", "dcmi", "power", "reading"],
  "power_ipmi_timeout_seconds": 3,
  "power_rapl_path": null,
  "include_containers": false,
  "vm_command_timeout_seconds": 5,
  "log_level": "INFO"
}
```

| Setting | Default | Meaning |
| --- | --- | --- |
| `destination.host` | required | Broker hostname or IP on the other computer |
| `destination.port` | `1883` | Broker port (`8883` for typical TLS) |
| `destination.client_id` | `proxmox-monitor-<hostname>` | MQTT client ID; keep it unique per host |
| `destination.username` | empty | Broker username, if required |
| `destination.password` | empty | Broker password, if required |
| `destination.keepalive` | `60` | MQTT keepalive in seconds |
| `destination.tls.enabled` | `false` | Enable TLS |
| `destination.tls.ca_cert` | `null` | CA certificate, or `null` for system CAs |
| `destination.tls.client_cert` | `null` | Client certificate for mutual TLS |
| `destination.tls.client_key` | `null` | Client key; required with `client_cert` |
| `destination.tls.insecure` | `false` | Skip certificate verification (testing only) |
| `publish_targets` | required | Non-empty list of topic strings or target objects |
| `publish_targets[].topic` | required | MQTT publish topic; wildcards are rejected |
| `publish_targets[].qos` | `0` | MQTT QoS: `0`, `1`, or `2` |
| `publish_targets[].retain` | `false` | Ask the broker to retain the last message |
| `interval_seconds` | required | Seconds between samples; minimum `1`, maximum `86400` |
| `network_interfaces` | `null` | `null` = auto-detect, or a list such as `["eno1", "bond0"]` |
| `cpu_temperature_path` | `null` | Explicit sensor file, or `null` = auto-detect |
| `power_source` | `auto` | `auto`, `ipmi`, `rapl`, or `none` |
| `power_ipmi_command` | `["ipmitool", "dcmi", "power", "reading"]` | Command used for whole-system power |
| `power_ipmi_timeout_seconds` | `3` | Timeout for the IPMI command |
| `power_rapl_path` | `null` | Explicit RAPL `energy_uj` file, or `null` = auto-detect |
| `include_containers` | `false` | Also collect LXC containers from the local `pvesh` API |
| `vm_command_timeout_seconds` | `5` | Timeout for each `pvesh get` request |
| `log_level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL` |

Every target receives the **same complete JSON object**. Use `retain: true` on
a state topic if you want a newly connected subscriber to immediately receive
the most recent sample. In normal operation the first publish happens after
one `interval_seconds` window, so the first CPU and network rates cover a real
measurement interval.

With `power_source: "auto"`, IPMI whole-system power is tried first and CPU
package RAPL power is used as the fallback. Set it to `ipmi` or `rapl` to force
one source, or `none` to disable power collection entirely.

Relative paths in `cpu_temperature_path`, `power_rapl_path`, and the TLS
certificate settings are resolved relative to the configuration file.

## JSON payload

Example (some core and interface entries shortened):

```json
{
  "schema_version": 1,
  "timestamp": "2026-11-26T14:17:00Z",
  "timestamp_unix": 1795702620.123,
  "hostname": "pve1",
  "uptime_seconds": 86400,
  "interval_seconds": 15.0,
  "cpu": {
    "usage_percent": 17.4,
    "logical_cores": 8,
    "cores": [
      {"core": 0, "usage_percent": 22.0},
      {"core": 1, "usage_percent": 12.5}
    ],
    "temperature_c": 45.0,
    "temperature_source": "/sys/class/hwmon/hwmon0/temp1_input"
  },
  "memory": {
    "usage_percent": 38.2,
    "total_bytes": 33530290176,
    "used_bytes": 12807303168,
    "available_bytes": 20722987008,
    "swap_total_bytes": 8589934592,
    "swap_used_bytes": 0,
    "swap_usage_percent": 0.0
  },
  "network": {
    "rx_bytes_per_sec": 125000.0,
    "tx_bytes_per_sec": 43000.0,
    "rx_megabits_per_sec": 1.0,
    "tx_megabits_per_sec": 0.344,
    "rx_bytes_total": 123456789,
    "tx_bytes_total": 98765432,
    "interfaces": {
      "eno1": {
        "rx_bytes_per_sec": 125000.0,
        "tx_bytes_per_sec": 43000.0,
        "rx_bytes_total": 123456789,
        "tx_bytes_total": 98765432
      }
    }
  },
  "power": {
    "watts": 94.2,
    "scope": "system",
    "source": "ipmi",
    "system_watts": 94.2,
    "cpu_package_watts": 41.3
  },
  "vms": [
    {
      "vmid": 100,
      "name": "web",
      "type": "qemu",
      "status": "running",
      "cpus": 4,
      "memory_bytes": 1073741824,
      "max_memory_bytes": 2147483648,
      "disk_bytes": 0,
      "max_disk_bytes": 10737418240,
      "uptime_seconds": 3600,
      "lock": null,
      "template": false
    },
    {
      "vmid": 102,
      "name": "database",
      "type": "qemu",
      "status": "stopped",
      "cpus": 2,
      "memory_bytes": 0,
      "max_memory_bytes": 2147483648,
      "disk_bytes": 0,
      "max_disk_bytes": 34359738368,
      "uptime_seconds": 0,
      "lock": null,
      "template": false
    }
  ],
  "vm_summary": {
    "total": 2,
    "running": 1,
    "stopped": 1,
    "paused": 0,
    "other": 0
  },
  "errors": []
}
```

Notes:

- VM statuses come from the Proxmox API. The node VM index normally reports
  `running` or `stopped`; if a detailed `qmpstatus` is present it takes
  precedence. `vm_summary.other` counts statuses outside the three common
  ones.
- `type` is `qemu` for virtual machines and `lxc` for containers when
  `include_containers` is enabled.
- Fields omitted by the API are `null`; runtime fields for a stopped guest are
  usually reported as `0`.
- `errors` is normally empty. If `pvesh` cannot be run, host metrics are
  still published and this array explains why `vms` is empty or incomplete.
- `cpu.temperature_c` is `null` if no CPU sensor can be found.
- `power.watts` is the primary reading. `power.scope` is `system` when IPMI
  whole-system power is available, otherwise `cpu-package` for RAPL. If both
  are available, `system_watts` is primary and `cpu_package_watts` is also
  reported. All power fields are `null` when no source is available.

## How values are collected

- **CPU** — `/proc/stat` deltas between samples. `iowait` is treated as idle,
  matching the usual CPU utilisation shown by `top`/`htop`. Total and per-core
  percentages cover the actual elapsed sampling interval.
- **RAM** — `/proc/meminfo`, using `MemAvailable` when present. `used` is
  `MemTotal - MemAvailable`.
- **Network** — `/proc/net/dev` deltas. Automatic interface selection uses
  host-level interfaces (physical NICs and bonds) and skips `vmbr*`, `tap*`,
  `veth*`, `fw*`, `vnet*`, and similar devices so VM/container traffic is not
  counted twice. Bond slaves are skipped when the bond master exists. Set
  `network_interfaces` explicitly if you want a bridge or a different view.
- **CPU temperature** — `/sys/class/hwmon` and `/sys/class/thermal`. Known CPU
  drivers such as `coretemp`, `k10temp`, and `x86_pkg_temp` are preferred over
  board and disk sensors.
- **Power** — `ipmitool dcmi power reading` provides whole-system watts when
  IPMI/DCMI is available. CPU package watts come from Linux RAPL
  (`/sys/class/powercap`) or the AMD `amd_energy` hwmon driver. With
  `power_source: "auto"`, system power is preferred and CPU package power is
  used as the fallback. RAPL is averaged over the sampling interval.
- **VMs** — `pvesh get /nodes/localhost/qemu --output-format json`;
  containers, when enabled, use
  `pvesh get /nodes/localhost/lxc --output-format json`.

## Run continuously with systemd

1. Install the unit:

   ```sh
   sudo cp /opt/proxmox-mqtt-monitor/proxmox-mqtt-monitor.service \
       /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now proxmox-mqtt-monitor
   ```

2. Check the status and logs:

   ```sh
   sudo systemctl status proxmox-mqtt-monitor
   sudo journalctl -u proxmox-mqtt-monitor -f
   ```

   The service restarts automatically if the process exits. MQTT reconnects
   happen inside the process, so a temporary broker outage does not require a
   restart.

3. After editing `config.json`, restart the service:

   ```sh
   sudo systemctl restart proxmox-mqtt-monitor
   ```

## Watch the messages

On the computer running the broker (replace credentials and topic as needed):

```sh
mosquitto_sub -h 192.168.1.50 -u 'mqtt-user' -P 'mqtt-password' \
    -t 'proxmox/#' -v
```

The payload is compact JSON on the wire. Pipe a message through
`python3 -m json.tool` for readable output, or use your home-automation
platform's JSON parser.

## Troubleshooting

**`cpu.temperature_c` is null**

List the available sensor chips and labels:

```sh
for d in /sys/class/hwmon/hwmon*; do
    echo "$d: $(cat "$d/name")"
    grep -H . "$d"/temp*_label 2>/dev/null
done
```

Then set `cpu_temperature_path` to the relevant `temp*_input` file, for
example `/sys/class/hwmon/hwmon0/temp1_input`.

**`power.watts` is null**

Check whole-system IPMI first:

```sh
sudo apt-get install -y ipmitool
sudo ipmitool dcmi power reading
```

A working reading contains `Instantaneous power reading: ... Watts`. Many
consumer/mainboard systems have no IPMI/DCMI sensor; in that case use CPU
package power instead. If DCMI is unsupported but the BMC has a power sensor,
try:

```sh
sudo ipmitool sensor | grep -iE 'power|consumption'
```

and set `power_ipmi_command` to `["ipmitool", "sensor"]`; the parser also
understands common sensor rows such as `Pwr Consumption | 95.5 | Watts | ok`.

Check RAPL:

```sh
ls -l /sys/class/powercap/*/*/energy_uj 2>/dev/null
cat /sys/class/powercap/intel-rapl/intel-rapl:0/energy_uj 2>/dev/null
```

Set `power_source` to `ipmi`, `rapl`, or `auto`, or point `power_rapl_path` at
a specific `energy_uj` file. CPU package power is not whole-system wall power;
the payload’s `power.scope` says which value is being reported. If the host has
neither source, leave `power_source` at `auto` and power will be `null`.

**`power_source` is `ipmi` but IPMI fails repeatedly**

`ipmitool` may need a kernel IPMI device (`/dev/ipmi0`). Check:

```sh
ls -l /dev/ipmi0
sudo ipmitool mc info
```

For a remote BMC, replace `power_ipmi_command` with the full `ipmitool`
argument list, including `-I lanplus -H ... -U ...`; keep `config.json` mode
`600` because the command may contain credentials. Prefer local in-band IPMI
when possible.

**`errors` says `pvesh command not found`**

The monitor must run directly on the Proxmox VE host, not inside a VM or an
unprivileged container. Check manually with:

```sh
sudo pvesh get /nodes/localhost/qemu --output-format json
```

**`vms` is empty but there are VMs**

Check `sudo pvesh get /nodes/localhost/qemu --output-format json` and the
`errors` array. Also make sure the service runs as root; the local `pvesh`
API is root-only.

**Network values are zero or only show some interfaces**

Run `ip -br link` and compare it with the keys in `network.interfaces`. Set
`network_interfaces` to the exact names you want, for example
`["eno1", "eno2"]`. With `null`, bridges and virtual devices are deliberately
excluded to avoid counting the same traffic multiple times.

**Broker connection fails**

- Use the broker's LAN address, not `127.0.0.1`.
- Verify the port and credentials.
- If TLS is enabled, verify `ca_cert` and the broker certificate's hostname.
- Check `journalctl -u proxmox-mqtt-monitor` for the MQTT error code.
- Give every host a unique `destination.client_id`; duplicate IDs cause
  brokers to disconnect one of the clients.

**`paho-mqtt is not installed`**

Install `python3-paho-mqtt` or run:

```sh
sudo python3 -m pip install --upgrade \
    -r /opt/proxmox-mqtt-monitor/requirements.txt
```

Add `--break-system-packages` if pip reports
`externally-managed-environment`.

Until it is installed, `--dry-run` still works.

## Security notes

- The service runs as root because the local `pvesh` API and some temperature
  sensors require it.
- `config.json` may contain MQTT credentials. Keep it mode `600` and do not
  commit it to a public repository. The same applies if
  `power_ipmi_command` contains BMC credentials for remote IPMI.
- Prefer a dedicated MQTT user with access limited to the configured topics,
  and enable TLS if the broker is not on a trusted network.
- `destination.tls.insecure` disables certificate verification. Use it only
  for testing.
- The script never publishes the MQTT password or configuration contents. The
  `errors` field may contain command error text.
