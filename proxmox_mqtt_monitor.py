#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Publish Proxmox VE host metrics and VM status as JSON over MQTT.

Collected metrics:
  * CPU usage (%), aggregate and per logical core
  * RAM usage (%) and swap usage
  * Network throughput (bytes/s and Mbit/s), total and per interface
  * CPU temperature (degrees Celsius)
  * Power usage (whole-system watts via IPMI, CPU package watts via RAPL)
  * All QEMU virtual machines and their status (optionally LXC containers)

The script is designed to run as a long-lived process on a Proxmox VE host.
It uses only the Python standard library plus paho-mqtt.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import paho.mqtt.client as mqtt
except ImportError:  # Dry-run mode does not need paho-mqtt.
    mqtt = None  # type: ignore[assignment]


VERSION = "1.0.0"
SCHEMA_VERSION = 1

LOG = logging.getLogger("proxmox-mqtt-monitor")

# These paths are module-level so tests can point them at fixtures.
PROC_STAT = Path("/proc/stat")
PROC_MEMINFO = Path("/proc/meminfo")
PROC_NET_DEV = Path("/proc/net/dev")
PROC_UPTIME = Path("/proc/uptime")
SYS_NET = Path("/sys/class/net")
SYS_HWMON = Path("/sys/class/hwmon")
SYS_THERMAL = Path("/sys/class/thermal")
SYS_POWERCAP = Path("/sys/class/powercap")

PVESH_COMMAND = "pvesh"
DEFAULT_IPMI_POWER_COMMAND = ("ipmitool", "dcmi", "power", "reading")

_MISSING_INTERFACE_WARNINGS: Set[str] = set()
_VM_ERROR_WARNINGS: Set[str] = set()


class ConfigError(ValueError):
    """Raised when config.json is missing or invalid."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def read_text(path: Path) -> Optional[str]:
    """Return stripped file contents, or None if the file cannot be read."""
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def utc_timestamp(epoch: float) -> str:
    """Format an epoch value as an ISO-8601 UTC timestamp."""
    return (
        datetime.fromtimestamp(epoch, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


# ---------------------------------------------------------------------------
# CPU
# ---------------------------------------------------------------------------


def _parse_cpu_values(parts: List[str]) -> Optional[Tuple[int, int]]:
    """Parse the counter fields of an aggregate or per-core /proc/stat line."""
    try:
        # user, nice, system, idle, iowait, irq, softirq, steal
        values = [int(value) for value in parts[1:9]]
    except (IndexError, ValueError):
        return None
    if len(values) < 4:
        return None
    values.extend([0] * (8 - len(values)))
    total = sum(values[:8])
    # iowait is time the CPU was idle while I/O was outstanding.  Treating it
    # as idle matches top/htop and keeps the percentage about CPU activity.
    idle = values[3] + values[4]
    return total, idle


def read_cpu_snapshot() -> Tuple[Optional[Tuple[int, int]], Dict[int, Tuple[int, int]]]:
    """Return aggregate and per-core CPU counters from /proc/stat.

    The values are ``(total_ticks, idle_ticks)``.  Per-core values are keyed
    by the numeric CPU id, so ``cpu0`` becomes key ``0``.
    """
    content = read_text(PROC_STAT)
    if content is None:
        return None, {}

    aggregate: Optional[Tuple[int, int]] = None
    cores: Dict[int, Tuple[int, int]] = {}

    for line in content.splitlines():
        parts = line.split()
        if not parts:
            continue
        label = parts[0]
        if label == "cpu":
            aggregate = _parse_cpu_values(parts)
            continue
        if not label.startswith("cpu") or not label[3:].isdigit():
            continue
        core_id = int(label[3:])
        values = _parse_cpu_values(parts)
        if values is not None:
            cores[core_id] = values

    return aggregate, cores


def calculate_cpu_percent(
    previous: Optional[Tuple[int, int]],
    current: Optional[Tuple[int, int]],
) -> Optional[float]:
    """Calculate CPU usage between two /proc/stat samples."""
    if previous is None or current is None:
        return None

    total_delta = current[0] - previous[0]
    idle_delta = current[1] - previous[1]
    if total_delta <= 0:
        return None

    idle_delta = max(0, min(total_delta, idle_delta))
    usage = 100.0 * (total_delta - idle_delta) / total_delta
    return round(max(0.0, min(100.0, usage)), 1)


def calculate_core_usage(
    previous: Dict[int, Tuple[int, int]],
    current: Dict[int, Tuple[int, int]],
) -> List[Dict[str, Any]]:
    """Calculate per-core usage for all cores present in the current sample."""
    cores: List[Dict[str, Any]] = []
    for core_id in sorted(current):
        cores.append(
            {
                "core": core_id,
                "usage_percent": calculate_cpu_percent(
                    previous.get(core_id),
                    current[core_id],
                ),
            }
        )
    return cores


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------


def _empty_memory() -> Dict[str, Any]:
    return {
        "usage_percent": None,
        "total_bytes": None,
        "used_bytes": None,
        "available_bytes": None,
        "swap_total_bytes": None,
        "swap_used_bytes": None,
        "swap_usage_percent": None,
    }


def read_memory() -> Dict[str, Any]:
    """Return RAM and swap usage details in bytes."""
    content = read_text(PROC_MEMINFO)
    if content is None:
        return _empty_memory()

    fields: Dict[str, int] = {}
    for line in content.splitlines():
        key, separator, rest = line.partition(":")
        if not separator:
            continue
        parts = rest.split()
        if not parts:
            continue
        try:
            fields[key.strip()] = int(parts[0])
        except ValueError:
            continue

    total_kb = fields.get("MemTotal")
    if total_kb is None or total_kb <= 0:
        return _empty_memory()

    available_kb = fields.get("MemAvailable")
    if available_kb is None:
        # Fallback for kernels older than 3.14 that lack MemAvailable.
        available_kb = (
            fields.get("MemFree", 0)
            + fields.get("Buffers", 0)
            + fields.get("Cached", 0)
            + fields.get("SReclaimable", 0)
            - fields.get("Shmem", 0)
        )

    available_kb = max(0, min(total_kb, available_kb))
    used_kb = total_kb - available_kb

    swap_total_kb = max(0, fields.get("SwapTotal", 0))
    swap_free_kb = max(0, min(swap_total_kb, fields.get("SwapFree", 0)))
    swap_used_kb = swap_total_kb - swap_free_kb
    swap_percent: Optional[float] = None
    if swap_total_kb > 0:
        swap_percent = round(100.0 * swap_used_kb / swap_total_kb, 1)

    return {
        "usage_percent": round(100.0 * used_kb / total_kb, 1),
        "total_bytes": total_kb * 1024,
        "used_bytes": used_kb * 1024,
        "available_bytes": available_kb * 1024,
        "swap_total_bytes": swap_total_kb * 1024,
        "swap_used_bytes": swap_used_kb * 1024,
        "swap_usage_percent": swap_percent,
    }


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------


def read_net_counters() -> Dict[str, Tuple[int, int]]:
    """Return {interface: (rx_bytes, tx_bytes)} from /proc/net/dev."""
    content = read_text(PROC_NET_DEV)
    if content is None:
        return {}

    counters: Dict[str, Tuple[int, int]] = {}
    for line in content.splitlines():
        if ":" not in line:
            continue
        name, data = line.split(":", 1)
        name = name.strip()
        if not name:
            continue
        parts = data.split()
        if len(parts) < 9:
            continue
        try:
            counters[name] = (int(parts[0]), int(parts[8]))
        except ValueError:
            continue
    return counters


def _bond_slaves(interface_names: List[str]) -> Set[str]:
    """Read the slave interfaces of any bond devices, if sysfs exposes them."""
    slaves: Set[str] = set()
    for name in interface_names:
        if not name.startswith("bond"):
            continue
        content = read_text(SYS_NET / name / "bonding" / "slaves")
        if content:
            slaves.update(part for part in content.split() if part)
    return slaves


def auto_select_interfaces(interface_names: List[str]) -> List[str]:
    """Select host-level interfaces without double-counting virtual traffic.

    Proxmox bridges, taps, veths, firewall devices and SDN vnets mirror traffic
    that is already counted on the physical NIC (or bond), so they are skipped.
    Bond slaves are excluded when their bond master is present.
    """
    names = sorted(interface_names)
    slaves = _bond_slaves(names)
    selected: List[str] = []

    virtual_prefixes = (
        "vmbr",
        "tap",
        "veth",
        "fwbr",
        "fwln",
        "fwpr",
        "vnet",
        "ovs",
        "vxlan",
        "vlan",
        "docker",
        "virbr",
        "lxc",
        "kube",
        "macvlan",
        "ipvlan",
        "dummy",
        "ifb",
        "tun",
        "wg",
        "tailscale",
        "zt",
    )

    for name in names:
        if name in slaves:
            continue
        lower = name.lower()
        if lower == "lo":
            continue
        if lower.startswith(virtual_prefixes):
            continue
        if "." in name:
            # VLAN sub-interfaces duplicate the parent interface's counters.
            continue
        if lower.startswith("br-") or re.fullmatch(r"br\d+", lower):
            continue
        selected.append(name)

    return selected


def select_interfaces(
    available: Dict[str, Tuple[int, int]],
    configured: Optional[List[str]],
) -> List[str]:
    """Return the interfaces to report, respecting an explicit config list."""
    if configured is None:
        return auto_select_interfaces(list(available))

    selected: List[str] = []
    missing: List[str] = []
    for name in configured:
        if name in available:
            if name not in selected:
                selected.append(name)
        else:
            missing.append(name)

    new_missing = [name for name in missing if name not in _MISSING_INTERFACE_WARNINGS]
    if new_missing:
        LOG.warning(
            "Configured network interface(s) not found: %s. "
            "Available interfaces: %s",
            ", ".join(new_missing),
            ", ".join(sorted(available)) or "(none)",
        )
        _MISSING_INTERFACE_WARNINGS.update(new_missing)
    return selected


def calculate_network(
    previous: Dict[str, Tuple[int, int]],
    current: Dict[str, Tuple[int, int]],
    selected: List[str],
    elapsed_seconds: float,
) -> Dict[str, Any]:
    """Calculate network throughput between two /proc/net/dev samples."""
    elapsed = max(elapsed_seconds, 0.001)
    interfaces: Dict[str, Dict[str, Any]] = {}
    total_rx_rate = 0.0
    total_tx_rate = 0.0
    total_rx_bytes = 0
    total_tx_bytes = 0

    for name in selected:
        if name not in current:
            continue

        rx_now, tx_now = current[name]
        total_rx_bytes += rx_now
        total_tx_bytes += tx_now

        rx_rate = 0.0
        tx_rate = 0.0
        if name in previous:
            rx_delta = max(0, rx_now - previous[name][0])
            tx_delta = max(0, tx_now - previous[name][1])
            rx_rate = rx_delta / elapsed
            tx_rate = tx_delta / elapsed

        total_rx_rate += rx_rate
        total_tx_rate += tx_rate
        interfaces[name] = {
            "rx_bytes_per_sec": round(rx_rate, 1),
            "tx_bytes_per_sec": round(tx_rate, 1),
            "rx_bytes_total": rx_now,
            "tx_bytes_total": tx_now,
        }

    return {
        "rx_bytes_per_sec": round(total_rx_rate, 1),
        "tx_bytes_per_sec": round(total_tx_rate, 1),
        "rx_megabits_per_sec": round(total_rx_rate * 8.0 / 1_000_000.0, 3),
        "tx_megabits_per_sec": round(total_tx_rate * 8.0 / 1_000_000.0, 3),
        "rx_bytes_total": total_rx_bytes,
        "tx_bytes_total": total_tx_bytes,
        "interfaces": interfaces,
    }


# ---------------------------------------------------------------------------
# Power
# ---------------------------------------------------------------------------

_IPMI_POWER_RE = re.compile(
    r"Instantaneous\s+power\s+reading\s*:\s*"
    r"([0-9][0-9,]*(?:\.[0-9]+)?)\s*(?:W|Watts)\b",
    re.IGNORECASE,
)

_IPMI_SENSOR_POWER_RE = re.compile(
    r"^\s*(?:Pwr\s+Consumption|Power\s+Consumption|System\s+Power|"
    r"Total\s+Power)\s*\|\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*\|\s*"
    r"W(?:atts)?\b",
    re.IGNORECASE | re.MULTILINE,
)


def parse_ipmi_power(output: Optional[str]) -> Optional[float]:
    """Parse the watt value from ``ipmitool`` output.

    Supports the DCMI ``Instantaneous power reading`` line and common
    ``ipmitool sensor`` rows such as ``Pwr Consumption | 95 | Watts | ok``.
    """
    if not output:
        return None
    match = _IPMI_POWER_RE.search(output) or _IPMI_SENSOR_POWER_RE.search(output)
    if match is None:
        return None
    try:
        watts = float(match.group(1).replace(",", ""))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(watts) or watts < 0 or watts > 100_000:
        return None
    return round(watts, 1)


def _read_int_file(path: Path) -> Optional[int]:
    raw = read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _energy_label(path: Path) -> str:
    """Return a hwmon energy label such as ``PACKAGE``."""
    if path.name.endswith("_input"):
        label_path = path.with_name(path.name[:-6] + "_label")
        label = read_text(label_path)
        if label:
            return label
    return ""


class RaplSampler:
    """Read CPU package energy counters and calculate average watts.

    Intel/AMD RAPL counters are cumulative microjoules.  The sampler keeps the
    previous counters, so the value covers the actual sampling interval.  AMD's
    ``amd_energy`` hwmon driver is supported in addition to powercap.
    """

    def __init__(
        self,
        configured_path: Optional[Path] = None,
        clock: Any = time.monotonic,
    ) -> None:
        self._clock = clock
        if configured_path is not None:
            try:
                readable = configured_path.is_file()
            except OSError:
                readable = False
            if not readable:
                LOG.warning(
                    "Configured power_rapl_path %s is not readable; CPU package "
                    "power will be null.",
                    configured_path,
                )
        self.sources = self._discover_sources(configured_path)
        self._previous = self._read_counters()
        self._previous_time = self._clock()

    @property
    def has_sources(self) -> bool:
        return bool(self.sources)

    def _discover_sources(
        self,
        configured_path: Optional[Path],
    ) -> List[Tuple[Path, str]]:
        if configured_path is not None:
            return [(configured_path, "configured")]

        found: Dict[str, Tuple[Path, str]] = {}

        # Linux powercap exposes package domains as ``energy_uj`` files.
        try:
            tops = list(SYS_POWERCAP.iterdir())
        except OSError:
            tops = []

        directories: List[Path] = []
        for top in tops:
            directories.append(top)
            try:
                directories.extend(
                    path for path in top.glob("*") if path.is_dir()
                )
                directories.extend(
                    path for path in top.glob("*/*") if path.is_dir()
                )
            except OSError:
                pass

        for directory in directories:
            energy_path = directory / "energy_uj"
            if not energy_path.is_file():
                continue
            name = (read_text(directory / "name") or "").strip()
            lower_name = name.lower()
            if "package" not in lower_name:
                # If the driver provides no name, accept a top-level package
                # directory such as intel-rapl:0, but not a subzone :0:0.
                if name or not re.search(
                    r"(?:^|[-:])rapl:\d+$",
                    str(directory),
                ):
                    continue
            found[os.path.realpath(str(energy_path))] = (
                energy_path,
                name or directory.name,
            )

        # Some AMD CPUs expose package energy through the amd_energy hwmon
        # driver rather than powercap.
        try:
            hwmon_dirs = list(SYS_HWMON.glob("hwmon*"))
        except OSError:
            hwmon_dirs = []

        for hwmon_dir in hwmon_dirs:
            chip_name = (read_text(hwmon_dir / "name") or "").strip().lower()
            if chip_name not in ("amd_energy", "rapl"):
                continue
            for energy_path in sorted(hwmon_dir.glob("energy*_input")):
                label = _energy_label(energy_path).strip()
                if not label or "package" not in label.lower():
                    continue
                found[os.path.realpath(str(energy_path))] = (
                    energy_path,
                    label,
                )

        return sorted(found.values(), key=lambda item: str(item[0]))

    def _read_counters(self) -> Dict[str, int]:
        counters: Dict[str, int] = {}
        for path, _label in self.sources:
            value = _read_int_file(path)
            if value is not None:
                counters[str(path)] = value
        return counters

    def read_watts(self) -> Optional[float]:
        """Return average CPU package power over the sample interval."""
        now = self._clock()
        elapsed = max(now - self._previous_time, 0.001)
        current = self._read_counters()

        if not current or not self._previous:
            self._previous = current
            self._previous_time = now
            return None

        delta_total = 0.0
        measured = False
        for path, _label in self.sources:
            key = str(path)
            if key not in current or key not in self._previous:
                continue
            previous_value = self._previous[key]
            current_value = current[key]
            delta = current_value - previous_value
            if delta < 0:
                # The Linux RAPL counters wrap.  Usually a few seconds of
                # energy is lost at the wrap, so add the documented range.
                max_range = _read_int_file(path.parent / "max_energy_range_uj")
                if max_range is None and path.name.endswith("_input"):
                    max_range = _read_int_file(
                        path.with_name(path.name[:-6] + "_max")
                    )
                if (
                    max_range is not None
                    and max_range > 0
                    and previous_value >= max_range * 0.9
                    and current_value <= max_range * 0.1
                ):
                    delta += max_range
                else:
                    # A counter reset (for example after a reboot) looks
                    # negative but is not a wrap; report no energy for it.
                    delta = 0
                if delta < 0:
                    delta = 0
            if delta >= 0:
                delta_total += delta
                measured = True

        self._previous = current
        self._previous_time = now
        if not measured:
            return None

        watts = (delta_total / 1_000_000.0) / elapsed
        if not math.isfinite(watts) or watts < 0 or watts > 100_000:
            return None
        return round(watts, 1)


class PowerReader:
    """Read whole-system power (IPMI) and/or CPU package power (RAPL)."""

    def __init__(
        self,
        source: str,
        ipmi_command: List[str],
        ipmi_timeout: float,
        rapl_path: Optional[Path],
        clock: Any = time.monotonic,
    ) -> None:
        self.source = source
        self.ipmi_command = ipmi_command
        self.ipmi_timeout = ipmi_timeout
        self._clock = clock
        self._rapl: Optional[RaplSampler] = None
        if source in ("auto", "rapl"):
            self._rapl = RaplSampler(configured_path=rapl_path, clock=clock)
        self._ipmi_retry_after = 0.0
        self._warned: Set[str] = set()

    def _warn_once(self, key: str, message: str, *args: Any) -> None:
        if key in self._warned:
            return
        LOG.warning(message, *args)
        self._warned.add(key)

    def _read_ipmi(self) -> Tuple[Optional[float], Optional[str]]:
        if not self.ipmi_command:
            return None, "power_ipmi_command is empty"

        now = self._clock()
        if self.source == "auto" and now < self._ipmi_retry_after:
            return None, None

        try:
            completed = subprocess.run(
                self.ipmi_command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=self.ipmi_timeout,
                check=False,
            )
        except FileNotFoundError:
            error = (
                "%s command not found; install ipmitool or use "
                "power_source=\"rapl\"" % self.ipmi_command[0]
            )
        except subprocess.TimeoutExpired:
            error = "IPMI power reading timed out after %.1f seconds" % (
                self.ipmi_timeout,
            )
        except OSError as exc:
            error = "could not run IPMI power reading: %s" % exc
        else:
            if completed.returncode != 0:
                detail = (completed.stderr or "").strip().replace("\n", " ")
                if len(detail) > 300:
                    detail = detail[:300] + "..."
                error = "IPMI power reading exited with code %d%s" % (
                    completed.returncode,
                    ": " + detail if detail else "",
                )
            else:
                watts = parse_ipmi_power(completed.stdout)
                if watts is None:
                    error = (
                        "could not parse 'Instantaneous power reading' from "
                        "ipmitool output"
                    )
                else:
                    self._ipmi_retry_after = 0.0
                    return watts, None

        if self.source == "auto":
            # Do not pay the IPMI timeout on every sample when the host has no
            # usable IPMI device.  Retry occasionally in case it appears.
            self._ipmi_retry_after = now + 300.0
            key = "ipmi:" + error
            if key not in self._warned:
                LOG.info("IPMI power unavailable: %s", error)
                self._warned.add(key)
        else:
            self._warn_once("ipmi:" + error, "IPMI power unavailable: %s", error)
        return None, error

    def read(self) -> Tuple[Dict[str, Any], List[str]]:
        system_watts: Optional[float] = None
        cpu_watts: Optional[float] = None
        errors: List[str] = []

        if self.source in ("auto", "ipmi"):
            system_watts, ipmi_error = self._read_ipmi()
            if ipmi_error is not None and self.source == "ipmi":
                errors.append("power: " + ipmi_error)

        if self.source in ("auto", "rapl") and self._rapl is not None:
            cpu_watts = self._rapl.read_watts()
            if cpu_watts is None and not self._rapl.has_sources:
                if self.source == "rapl":
                    self._warn_once(
                        "rapl:missing",
                        "No CPU RAPL energy counters were found; CPU package power "
                        "will be null. Check power_rapl_path or use IPMI for "
                        "whole-system power.",
                    )
                else:
                    LOG.debug(
                        "No CPU RAPL energy counters found; "
                        "using system power if available"
                    )

        if (
            self.source == "auto"
            and system_watts is None
            and cpu_watts is None
        ):
            self._warn_once(
                "power:none",
                "No power source is available; power.watts will be null. "
                "Install ipmitool for system power or check RAPL support.",
            )

        if system_watts is not None:
            watts: Optional[float] = system_watts
            scope: Optional[str] = "system"
            source: Optional[str] = "ipmi"
        elif cpu_watts is not None:
            watts = cpu_watts
            scope = "cpu-package"
            source = "rapl"
        else:
            watts = None
            scope = None
            source = None

        return {
            "watts": watts,
            "scope": scope,
            "source": source,
            "system_watts": system_watts,
            "cpu_package_watts": cpu_watts,
        }, errors


# ---------------------------------------------------------------------------
# CPU temperature
# ---------------------------------------------------------------------------


def normalize_temperature(raw: Optional[str]) -> Optional[float]:
    """Convert a sysfs temperature value to Celsius.

    hwmon and thermal_zone values are normally millidegrees Celsius.  Values
    that cannot plausibly be a CPU temperature are rejected.
    """
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None

    if not math.isfinite(value):
        return None
    if abs(value) >= 1000.0:
        value /= 1000.0
    if -40.0 <= value <= 150.0:
        return round(value, 1)
    return None


def _sensor_score(name: str, label: str, kind: str) -> int:
    """Score a temperature sensor by how likely it is to measure the CPU."""
    name = name.lower()
    label = label.lower()
    haystack = "%s %s" % (name, label)

    if any(
        word in haystack
        for word in ("composite", "drive", "disk", "nvme", "ssd", "hdd", "sata", "fan")
    ):
        return -100

    score = 0
    if any(
        word in name
        for word in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "soc_thermal")
    ):
        score += 60
    if "cpu" in haystack:
        score += 40
    if "package" in label:
        score += 40
    if "tctl" in label or "tdie" in label:
        score += 35
    if "soc" in haystack:
        score += 30
    if "junction" in haystack:
        score += 30
    if "core" in label:
        score += 15
    if "system" in label:
        score += 10

    if kind == "thermal":
        if "x86_pkg_temp" in name:
            score += 50
        if "acpitz" in name:
            # Usually a board sensor; use it only when nothing better exists.
            score += 15
        if "armada" in name or "mvebu" in name:
            score += 30

    return score


def _hwmon_candidates() -> List[Tuple[int, str, float]]:
    candidates: List[Tuple[int, str, float]] = []
    try:
        hwmon_dirs = sorted(SYS_HWMON.glob("hwmon*"))
    except OSError:
        return candidates

    for hwmon_dir in hwmon_dirs:
        name = read_text(hwmon_dir / "name") or ""
        sensor_paths = list(hwmon_dir.glob("temp*_input"))

        device_dir = hwmon_dir / "device"
        try:
            if device_dir.is_dir():
                sensor_paths.extend(device_dir.glob("temp*_input"))
        except OSError:
            pass

        seen_paths: Set[str] = set()
        for sensor_path in sensor_paths:
            path_key = os.path.realpath(str(sensor_path))
            if path_key in seen_paths:
                continue
            seen_paths.add(path_key)

            value = normalize_temperature(read_text(sensor_path))
            if value is None:
                continue
            label_path = sensor_path.with_name(sensor_path.name[:-6] + "_label")
            label = read_text(label_path) or ""
            score = _sensor_score(name, label, "hwmon")
            if score > 0:
                candidates.append((score, str(sensor_path), value))

    return candidates


def _thermal_candidates() -> List[Tuple[int, str, float]]:
    candidates: List[Tuple[int, str, float]] = []
    try:
        zones = sorted(SYS_THERMAL.glob("thermal_zone*"))
    except OSError:
        return candidates

    for zone in zones:
        zone_type = read_text(zone / "type") or ""
        value = normalize_temperature(read_text(zone / "temp"))
        if value is None:
            continue
        score = _sensor_score(zone_type, "", "thermal")
        if score > 0:
            candidates.append((score, str(zone / "temp"), value))

    return candidates


class CpuTemperatureReader:
    """Find and read the CPU temperature, with an optional config override."""

    def __init__(self, configured_path: Optional[Path]) -> None:
        self.configured_path = configured_path
        self._warned_configured = False
        self._warned_unavailable = False

    def read(self) -> Tuple[Optional[float], Optional[str]]:
        if self.configured_path is not None:
            value = normalize_temperature(read_text(self.configured_path))
            if value is not None:
                self._warned_unavailable = False
                return value, str(self.configured_path)
            if not self._warned_configured:
                LOG.warning(
                    "Configured CPU temperature path %s is unreadable or "
                    "invalid; falling back to auto-detection.",
                    self.configured_path,
                )
                self._warned_configured = True

        candidates = _hwmon_candidates() + _thermal_candidates()
        if candidates:
            score, path, value = max(candidates, key=lambda item: (item[0], item[2]))
            LOG.debug("CPU temperature %.1f C from %s (score %d)", value, path, score)
            self._warned_unavailable = False
            return value, path

        if not self._warned_unavailable:
            LOG.warning(
                "Could not auto-detect a CPU temperature sensor. Set "
                "cpu_temperature_path in config.json if your hardware exposes "
                "one at a non-standard path. The temperature will be null."
            )
            self._warned_unavailable = True
        return None, None


# ---------------------------------------------------------------------------
# Virtual machines and containers
# ---------------------------------------------------------------------------


def _optional_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _first_present(raw: Dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return None


def normalize_guest(raw: Any, guest_type: str) -> Optional[Dict[str, Any]]:
    """Normalize one entry from the Proxmox API JSON.

    Returns None when the entry has no usable VMID.
    """
    if not isinstance(raw, dict):
        return None

    vmid = _optional_int(raw.get("vmid"))
    if vmid is None or vmid <= 0:
        return None

    status = str(
        raw.get("qmpstatus") or raw.get("status") or "unknown"
    ).strip().lower() or "unknown"
    lock = raw.get("lock")
    name = str(raw.get("name") or "").strip()

    return {
        "vmid": vmid,
        "name": name,
        "type": guest_type,
        "status": status,
        "cpus": _optional_int(raw.get("cpus")),
        "memory_bytes": _optional_int(_first_present(raw, "memory", "mem")),
        "max_memory_bytes": _optional_int(
            _first_present(raw, "maxmem", "max_memory")
        ),
        "disk_bytes": _optional_int(_first_present(raw, "disk", "disk_usage")),
        "max_disk_bytes": _optional_int(
            _first_present(raw, "maxdisk", "max_disk")
        ),
        "uptime_seconds": _optional_int(raw.get("uptime")),
        "lock": None if lock in (None, "") else str(lock),
        "template": bool(raw.get("template", False)),
    }


def _warn_vm_error(message: str) -> None:
    if message not in _VM_ERROR_WARNINGS:
        LOG.warning("VM status collection problem: %s", message)
        _VM_ERROR_WARNINGS.add(message)


def _run_guest_list(
    path: str,
    guest_type: str,
    timeout: float,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Query one Proxmox API list endpoint and normalize its JSON output."""
    label = "pvesh get %s" % path
    command_line = [PVESH_COMMAND, "get", path, "--output-format", "json"]
    try:
        completed = subprocess.run(
            command_line,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        error = (
            "pvesh command not found; this monitor must run on a Proxmox VE host"
        )
        _warn_vm_error(error)
        return [], [error]
    except subprocess.TimeoutExpired:
        error = "%s timed out after %.1f seconds" % (label, timeout)
        _warn_vm_error(error)
        return [], [error]
    except OSError as exc:
        error = "could not run %s: %s" % (label, exc)
        _warn_vm_error(error)
        return [], [error]

    if completed.returncode != 0:
        detail = (completed.stderr or "").strip().replace("\n", " ")
        if len(detail) > 300:
            detail = detail[:300] + "..."
        error = "%s exited with code %d%s" % (
            label,
            completed.returncode,
            ": " + detail if detail else "",
        )
        _warn_vm_error(error)
        return [], [error]

    output = (completed.stdout or "").lstrip("\ufeff").strip()
    if not output:
        # An empty cluster/node can produce empty stdout in some versions.
        data: Any = []
    else:
        try:
            data = json.loads(output)
        except json.JSONDecodeError as exc:
            error = "invalid JSON from %s: %s" % (label, exc)
            _warn_vm_error(error)
            return [], [error]

    if not isinstance(data, list):
        error = "%s returned %s instead of a JSON array" % (
            label,
            type(data).__name__,
        )
        _warn_vm_error(error)
        return [], [error]

    guests: List[Dict[str, Any]] = []
    invalid = 0
    for entry in data:
        guest = normalize_guest(entry, guest_type)
        if guest is None:
            invalid += 1
            continue
        guests.append(guest)

    errors: List[str] = []
    if invalid:
        error = "%s returned %d entr%s without a usable VMID" % (
            label,
            invalid,
            "y" if invalid == 1 else "ies",
        )
        _warn_vm_error(error)
        errors.append(error)

    return guests, errors


def collect_vms(
    include_containers: bool,
    timeout: float,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Return all QEMU VMs and, optionally, all LXC containers."""
    guests, errors = _run_guest_list(
        "/nodes/localhost/qemu",
        "qemu",
        timeout,
    )

    if include_containers:
        containers, container_errors = _run_guest_list(
            "/nodes/localhost/lxc",
            "lxc",
            timeout,
        )
        guests.extend(containers)
        errors.extend(container_errors)

    guests.sort(key=lambda guest: (guest["vmid"], guest["type"]))
    return guests, errors


def summarize_vms(guests: List[Dict[str, Any]]) -> Dict[str, int]:
    counts = Counter(guest["status"] for guest in guests)
    known = counts.get("running", 0) + counts.get("stopped", 0) + counts.get(
        "paused", 0
    )
    return {
        "total": len(guests),
        "running": counts.get("running", 0),
        "stopped": counts.get("stopped", 0),
        "paused": counts.get("paused", 0),
        "other": len(guests) - known,
    }


# ---------------------------------------------------------------------------
# Host uptime
# ---------------------------------------------------------------------------


def read_uptime() -> Optional[int]:
    content = read_text(PROC_UPTIME)
    if not content:
        return None
    try:
        seconds = float(content.split()[0])
    except (IndexError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return int(seconds)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _as_str(
    value: Any,
    label: str,
    *,
    allow_empty: bool = False,
    strip: bool = True,
) -> str:
    if not isinstance(value, str):
        raise ConfigError("%s must be a string" % label)
    text = value.strip() if strip else value
    if not allow_empty and not text:
        raise ConfigError("%s must not be empty" % label)
    return text


def _as_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError("%s must be true or false" % label)
    return value


def _as_number(
    value: Any,
    label: str,
    minimum: Optional[float] = None,
    maximum: Optional[float] = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError("%s must be a number" % label)
    number = float(value)
    if not math.isfinite(number):
        raise ConfigError("%s must be a finite number" % label)
    if minimum is not None and number < minimum:
        raise ConfigError("%s must be at least %s" % (label, minimum))
    if maximum is not None and number > maximum:
        raise ConfigError("%s must be at most %s" % (label, maximum))
    return number


def _as_int(
    value: Any,
    label: str,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> int:
    number = _as_number(value, label, minimum, maximum)
    if number != int(number):
        raise ConfigError("%s must be an integer" % label)
    return int(number)


def _resolve_path(value: str, base_dir: Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def _validate_topic(topic: str, label: str) -> None:
    if not topic:
        raise ConfigError("%s must not be empty" % label)
    if "#" in topic or "+" in topic:
        raise ConfigError(
            "%s must be a publish topic and cannot contain the wildcards # or +"
            % label
        )
    if "\x00" in topic:
        raise ConfigError("%s cannot contain a NUL character" % label)
    if len(topic.encode("utf-8")) > 65535:
        raise ConfigError("%s is too long for MQTT" % label)


def _load_tls(destination: Dict[str, Any], base_dir: Path) -> Dict[str, Any]:
    raw = destination.get("tls", False)
    if isinstance(raw, bool):
        enabled = raw
        options: Dict[str, Any] = {}
    elif isinstance(raw, dict):
        enabled = _as_bool(raw.get("enabled", True), "destination.tls.enabled")
        options = raw
    else:
        raise ConfigError("destination.tls must be true, false, or an object")

    cert_paths: Dict[str, Optional[Path]] = {
        "ca_cert": None,
        "client_cert": None,
        "client_key": None,
    }
    if enabled:
        for key in cert_paths:
            value = options.get(key)
            if value in (None, ""):
                continue
            path = _resolve_path(
                _as_str(value, "destination.tls.%s" % key),
                base_dir,
            )
            if not path.is_file():
                raise ConfigError(
                    "destination.tls.%s does not exist: %s" % (key, path)
                )
            cert_paths[key] = path
    elif any(options.get(key) not in (None, "") for key in cert_paths):
        LOG.warning(
            "TLS certificate paths are configured but destination.tls.enabled "
            "is false; the certificates will be ignored."
        )

    insecure = _as_bool(
        options.get("insecure", False),
        "destination.tls.insecure",
    )

    if not enabled and insecure:
        LOG.warning(
            "destination.tls.insecure is true but TLS is disabled; ignoring it."
        )

    if enabled and (cert_paths["client_cert"] is None) != (
        cert_paths["client_key"] is None
    ):
        raise ConfigError(
            "destination.tls.client_cert and destination.tls.client_key "
            "must be set together"
        )

    return {
        "enabled": enabled,
        "ca_cert": cert_paths["ca_cert"],
        "client_cert": cert_paths["client_cert"],
        "client_key": cert_paths["client_key"],
        "insecure": insecure,
    }


def load_config(config_path: Path) -> Dict[str, Any]:
    """Load and validate config.json, returning a normalized config."""
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError("Cannot read config file %s: %s" % (config_path, exc))

    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            "Invalid JSON in %s at line %d, column %d: %s"
            % (config_path, exc.lineno, exc.colno, exc.msg)
        )

    if not isinstance(raw, dict):
        raise ConfigError("The top level of the config file must be a JSON object")

    base_dir = config_path.resolve().parent

    destination_raw = raw.get("destination")
    if destination_raw is None:
        destination_raw = raw.get("mqtt")  # Small compatibility alias.
    if not isinstance(destination_raw, dict):
        raise ConfigError(
            "destination must be an object containing the MQTT broker settings"
        )

    host = _as_str(destination_raw.get("host"), "destination.host")
    port = _as_int(
        destination_raw.get("port", 1883),
        "destination.port",
        1,
        65535,
    )
    keepalive = _as_int(
        destination_raw.get("keepalive", 60),
        "destination.keepalive",
        5,
        3600,
    )

    username_raw = destination_raw.get("username")
    username = (
        None
        if username_raw in (None, "")
        else _as_str(username_raw, "destination.username")
    )

    password_raw = destination_raw.get("password")
    if password_raw is None:
        password: Optional[str] = None
    else:
        password = _as_str(
            password_raw,
            "destination.password",
            allow_empty=True,
            strip=False,
        )
        if password == "":
            password = None
    if password is not None and username is None:
        raise ConfigError(
            "destination.password is set but destination.username is empty"
        )

    client_id = destination_raw.get("client_id")
    if client_id in (None, ""):
        client_id = "proxmox-monitor-%s" % socket.gethostname()
    else:
        client_id = _as_str(client_id, "destination.client_id")
    client_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", client_id)[:64]
    if not client_id:
        raise ConfigError("destination.client_id is empty after sanitizing")

    tls = _load_tls(destination_raw, base_dir)
    destination = {
        "host": host,
        "port": port,
        "client_id": client_id,
        "username": username,
        "password": password,
        "keepalive": keepalive,
        "tls": tls,
    }

    raw_targets = raw.get("publish_targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ConfigError("publish_targets must be a non-empty array")

    targets: List[Dict[str, Any]] = []
    seen_topics: Set[str] = set()
    for index, item in enumerate(raw_targets, start=1):
        if isinstance(item, str):
            topic = item
            qos = 0
            retain = False
        elif isinstance(item, dict):
            topic = item.get("topic")
            qos = _as_int(
                item.get("qos", 0),
                "publish_targets[%d].qos" % index,
                0,
                2,
            )
            retain = _as_bool(
                item.get("retain", False),
                "publish_targets[%d].retain" % index,
            )
        else:
            raise ConfigError(
                "publish_targets[%d] must be a topic string or an object" % index
            )

        topic = _as_str(topic, "publish_targets[%d].topic" % index)
        _validate_topic(topic, "publish_targets[%d].topic" % index)
        if topic in seen_topics:
            LOG.warning("Duplicate publish target %r; it will be published twice", topic)
        seen_topics.add(topic)
        targets.append({"topic": topic, "qos": qos, "retain": retain})

    interval = _as_number(
        raw.get("interval_seconds"),
        "interval_seconds",
        1.0,
        86400.0,
    )

    interfaces_raw = raw.get("network_interfaces")
    interfaces: Optional[List[str]]
    if interfaces_raw is None:
        interfaces = None
    elif isinstance(interfaces_raw, str):
        interfaces = [_as_str(interfaces_raw, "network_interfaces")]
    elif isinstance(interfaces_raw, list):
        if not interfaces_raw:
            raise ConfigError(
                "network_interfaces must not be empty; use null for auto-detection"
            )
        interfaces = []
        for index, item in enumerate(interfaces_raw, start=1):
            name = _as_str(item, "network_interfaces[%d]" % index)
            if name not in interfaces:
                interfaces.append(name)
    else:
        raise ConfigError("network_interfaces must be null, a string, or an array")

    temp_path_raw = raw.get("cpu_temperature_path")
    if temp_path_raw in (None, ""):
        temperature_path = None
    else:
        temperature_path = _resolve_path(
            _as_str(temp_path_raw, "cpu_temperature_path"),
            base_dir,
        )

    power_source = _as_str(
        raw.get("power_source", "auto"),
        "power_source",
    ).lower()
    if power_source not in ("auto", "ipmi", "rapl", "none"):
        raise ConfigError(
            "power_source must be one of auto, ipmi, rapl, none"
        )

    ipmi_command_raw = raw.get(
        "power_ipmi_command",
        list(DEFAULT_IPMI_POWER_COMMAND),
    )
    if not isinstance(ipmi_command_raw, list) or not ipmi_command_raw:
        raise ConfigError("power_ipmi_command must be a non-empty array")
    ipmi_command: List[str] = []
    for index, item in enumerate(ipmi_command_raw, start=1):
        ipmi_command.append(
            _as_str(item, "power_ipmi_command[%d]" % index)
        )

    ipmi_timeout = _as_number(
        raw.get("power_ipmi_timeout_seconds", 3),
        "power_ipmi_timeout_seconds",
        1.0,
        60.0,
    )

    rapl_path_raw = raw.get("power_rapl_path")
    if rapl_path_raw in (None, ""):
        rapl_path = None
    else:
        rapl_path = _resolve_path(
            _as_str(rapl_path_raw, "power_rapl_path"),
            base_dir,
        )

    include_containers = _as_bool(
        raw.get("include_containers", False),
        "include_containers",
    )
    vm_timeout = _as_number(
        raw.get("vm_command_timeout_seconds", 5),
        "vm_command_timeout_seconds",
        1.0,
        60.0,
    )

    log_level = _as_str(raw.get("log_level", "INFO"), "log_level").upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ConfigError(
            "log_level must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL"
        )

    known_top_level = {
        "destination",
        "mqtt",
        "publish_targets",
        "interval_seconds",
        "network_interfaces",
        "cpu_temperature_path",
        "power_source",
        "power_ipmi_command",
        "power_ipmi_timeout_seconds",
        "power_rapl_path",
        "include_containers",
        "vm_command_timeout_seconds",
        "log_level",
    }
    unknown_top_level = sorted(set(raw) - known_top_level)
    if unknown_top_level:
        LOG.warning("Ignoring unknown config key(s): %s", ", ".join(unknown_top_level))

    if password is not None and os.name == "posix":
        try:
            mode = config_path.stat().st_mode & 0o777
            if mode & 0o077:
                LOG.warning(
                    "Config contains an MQTT password but is readable by group/"
                    "others (mode %03o); consider: chmod 600 %s",
                    mode,
                    config_path,
                )
        except OSError:
            pass

    return {
        "destination": destination,
        "publish_targets": targets,
        "interval_seconds": interval,
        "network_interfaces": interfaces,
        "cpu_temperature_path": temperature_path,
        "power_source": power_source,
        "power_ipmi_command": ipmi_command,
        "power_ipmi_timeout_seconds": ipmi_timeout,
        "power_rapl_path": rapl_path,
        "include_containers": include_containers,
        "vm_command_timeout_seconds": vm_timeout,
        "log_level": log_level,
        "config_path": config_path,
    }


# ---------------------------------------------------------------------------
# MQTT publishing
# ---------------------------------------------------------------------------


def _create_mqtt_client(client_id: str) -> Any:
    if mqtt is None:
        raise RuntimeError("paho-mqtt is not installed")
    callback_version = getattr(mqtt, "CallbackAPIVersion", None)
    if callback_version is not None:
        # paho-mqtt 2.x.  VERSION1 keeps the classic callback signatures.
        return mqtt.Client(
            callback_version.VERSION1,
            client_id=client_id,
            clean_session=True,
            protocol=mqtt.MQTTv311,
        )
    # paho-mqtt 1.x.
    return mqtt.Client(
        client_id=client_id,
        clean_session=True,
        protocol=mqtt.MQTTv311,
    )


class MqttPublisher:
    """A small reconnecting MQTT publisher."""

    def __init__(
        self,
        destination: Dict[str, Any],
        targets: List[Dict[str, Any]],
    ) -> None:
        self.destination = destination
        self.targets = targets
        self.client: Optional[Any] = None
        self.connected = threading.Event()
        self._loop_started = False
        self._stopping = False
        self._disconnected_warned = False

    def start(self) -> None:
        self.client = _create_mqtt_client(self.destination["client_id"])
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.reconnect_delay_set(min_delay=1, max_delay=60)

        if self.destination["username"] is not None:
            self.client.username_pw_set(
                self.destination["username"],
                self.destination["password"],
            )

        tls = self.destination["tls"]
        if tls["enabled"]:
            tls_kwargs: Dict[str, str] = {}
            if tls["ca_cert"] is not None:
                tls_kwargs["ca_certs"] = str(tls["ca_cert"])
            if tls["client_cert"] is not None:
                tls_kwargs["certfile"] = str(tls["client_cert"])
            if tls["client_key"] is not None:
                tls_kwargs["keyfile"] = str(tls["client_key"])
            self.client.tls_set(**tls_kwargs)
            if tls["insecure"]:
                self.client.tls_insecure_set(True)

        self.client.connect_async(
            self.destination["host"],
            self.destination["port"],
            self.destination["keepalive"],
        )
        self.client.loop_start()
        self._loop_started = True

        # Give the network loop a moment so the first sample has a chance to
        # be delivered, but do not block startup forever if the broker is down.
        if not self.connected.wait(5.0):
            LOG.warning(
                "MQTT broker %s:%d is not reachable yet; publishing will start "
                "automatically when the connection is established.",
                self.destination["host"],
                self.destination["port"],
            )

    def _on_connect(self, client: Any, userdata: Any, flags: Any, rc: int) -> None:
        if rc == 0:
            self.connected.set()
            self._disconnected_warned = False
            LOG.info(
                "MQTT connection established to %s:%d",
                self.destination["host"],
                self.destination["port"],
            )
        else:
            self.connected.clear()
            try:
                reason = mqtt.connack_string(rc) if mqtt is not None else str(rc)
            except Exception:
                reason = str(rc)
            LOG.error("MQTT connection refused (rc=%s): %s", rc, reason)

    def _on_disconnect(self, client: Any, userdata: Any, rc: int) -> None:
        self.connected.clear()
        if self._stopping:
            return
        if rc == 0:
            LOG.info("Disconnected from MQTT broker")
        else:
            LOG.warning(
                "Unexpected MQTT disconnect (rc=%s); reconnecting in the background",
                rc,
            )

    def publish(self, payload: str) -> bool:
        if self.client is None or not self.client.is_connected():
            if not self._disconnected_warned:
                LOG.warning(
                    "MQTT broker is not connected; samples are being skipped "
                    "until the connection returns."
                )
                self._disconnected_warned = True
            else:
                LOG.debug("MQTT broker still disconnected; skipping sample")
            return False

        all_ok = True
        for target in self.targets:
            topic = target["topic"]
            try:
                info = self.client.publish(
                    topic,
                    payload=payload,
                    qos=target["qos"],
                    retain=target["retain"],
                )
            except Exception as exc:
                LOG.error("Publishing to %s failed: %s", topic, exc)
                all_ok = False
                continue

            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                LOG.error(
                    "Publishing to %s failed with MQTT error %s",
                    topic,
                    info.rc,
                )
                all_ok = False
                continue

            # QoS 0 has no acknowledgement, so there is nothing to wait for.
            if target["qos"] > 0:
                try:
                    info.wait_for_publish(timeout=5.0)
                except (RuntimeError, ValueError) as exc:
                    LOG.warning(
                        "Could not confirm delivery to %s (QoS %d): %s",
                        topic,
                        target["qos"],
                        exc,
                    )
                    all_ok = False
                    continue
                try:
                    published = info.is_published()
                except (RuntimeError, ValueError) as exc:
                    LOG.warning(
                        "Could not confirm delivery to %s (QoS %d): %s",
                        topic,
                        target["qos"],
                        exc,
                    )
                    all_ok = False
                    continue
                if not published:
                    LOG.warning(
                        "Message to %s was not acknowledged within 5 seconds",
                        topic,
                    )
                    all_ok = False
                    continue

            LOG.debug(
                "Published %d bytes to %s (QoS %d, retain=%s)",
                len(payload.encode("utf-8")),
                topic,
                target["qos"],
                target["retain"],
            )

        return all_ok

    def stop(self) -> None:
        self._stopping = True
        self.connected.clear()
        if self.client is None:
            return
        try:
            if self.client.is_connected():
                self.client.disconnect()
        except Exception:
            LOG.debug("Error while disconnecting MQTT client", exc_info=True)
        if self._loop_started:
            try:
                self.client.loop_stop()
            except Exception:
                LOG.debug("Error while stopping MQTT network loop", exc_info=True)


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------


def build_payload(
    *,
    cpu_usage_percent: Optional[float],
    cpu_cores: List[Dict[str, Any]],
    memory: Dict[str, Any],
    network: Dict[str, Any],
    power: Dict[str, Any],
    temperature: Tuple[Optional[float], Optional[str]],
    vms: List[Dict[str, Any]],
    errors: List[str],
    elapsed_seconds: float,
    hostname: str,
    uptime_seconds: Optional[int],
) -> Dict[str, Any]:
    now = time.time()
    temperature_c, temperature_source = temperature
    logical_cores = len(cpu_cores) if cpu_cores else os.cpu_count()
    return {
        "schema_version": SCHEMA_VERSION,
        "timestamp": utc_timestamp(now),
        "timestamp_unix": round(now, 3),
        "hostname": hostname,
        "uptime_seconds": uptime_seconds,
        "interval_seconds": round(elapsed_seconds, 2),
        "cpu": {
            "usage_percent": cpu_usage_percent,
            "logical_cores": logical_cores,
            "cores": cpu_cores,
            "temperature_c": temperature_c,
            "temperature_source": temperature_source,
        },
        "memory": memory,
        "network": network,
        "power": power,
        "vms": vms,
        "vm_summary": summarize_vms(vms),
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def _collect_and_emit(
    *,
    previous_cpu: Optional[Tuple[int, int]],
    previous_cores: Dict[int, Tuple[int, int]],
    previous_network: Dict[str, Tuple[int, int]],
    previous_time: float,
    now: float,
    config: Dict[str, Any],
    temperature_reader: CpuTemperatureReader,
    power_reader: PowerReader,
    hostname: str,
    publisher: Optional[MqttPublisher],
    dry_run: bool,
) -> Tuple[
    Optional[Tuple[int, int]],
    Dict[int, Tuple[int, int]],
    Dict[str, Tuple[int, int]],
    float,
]:
    current_cpu, current_cores = read_cpu_snapshot()
    current_network = read_net_counters()
    elapsed = max(now - previous_time, 0.001)

    selected = select_interfaces(current_network, config["network_interfaces"])
    vms, errors = collect_vms(
        config["include_containers"],
        config["vm_command_timeout_seconds"],
    )
    power, power_errors = power_reader.read()
    errors.extend(power_errors)
    payload = build_payload(
        cpu_usage_percent=calculate_cpu_percent(previous_cpu, current_cpu),
        cpu_cores=calculate_core_usage(previous_cores, current_cores),
        memory=read_memory(),
        network=calculate_network(previous_network, current_network, selected, elapsed),
        power=power,
        temperature=temperature_reader.read(),
        vms=vms,
        errors=errors,
        elapsed_seconds=elapsed,
        hostname=hostname,
        uptime_seconds=read_uptime(),
    )

    if dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        sys.stdout.flush()
    else:
        if publisher is None:
            raise RuntimeError("Internal error: no MQTT publisher")
        publisher.publish(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        )

    LOG.debug(
        "Sample: CPU %s%%, RAM %s%%, RX %.0f B/s, TX %.0f B/s, temp %s C, "
        "%d VM(s)",
        payload["cpu"]["usage_percent"],
        payload["memory"]["usage_percent"],
        payload["network"]["rx_bytes_per_sec"],
        payload["network"]["tx_bytes_per_sec"],
        payload["cpu"]["temperature_c"],
        len(payload["vms"]),
    )

    return current_cpu, current_cores, current_network, now


def _install_signal_handlers(stop_event: threading.Event) -> None:
    def handle_signal(signum: int, frame: Any) -> None:
        LOG.info("Received signal %s; shutting down", signum)
        stop_event.set()

    for signal_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, signal_name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handle_signal)
        except (ValueError, OSError):
            # Not running in the main thread (for example, during a test).
            pass


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Publish Proxmox VE CPU, per-core CPU, RAM, network, CPU "
            "temperature and VM status as JSON over MQTT."
        )
    )
    parser.add_argument(
        "--config",
        default=str(Path(__file__).with_name("config.json")),
        help="Path to config.json (default: next to this script)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Take one 1-second sample, publish it, and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the JSON payload to stdout instead of using MQTT",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging (overrides log_level in the config)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version="%(prog)s " + VERSION,
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    config_path = Path(args.config).expanduser()
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        LOG.error("%s", exc)
        return 2

    effective_level = logging.DEBUG if args.verbose else config["log_level"]
    LOG.setLevel(effective_level)
    logging.getLogger().setLevel(effective_level)

    if not args.dry_run and mqtt is None:
        LOG.error(
            "paho-mqtt is not installed. Install it with: "
            "python3 -m pip install -r requirements.txt"
        )
        return 2

    destination = config["destination"]
    LOG.info(
        "Starting monitor: broker=%s:%d, targets=%s, every %.1f s",
        destination["host"],
        destination["port"],
        ", ".join(target["topic"] for target in config["publish_targets"]),
        config["interval_seconds"],
    )
    if destination["tls"]["insecure"]:
        LOG.warning(
            "TLS certificate verification is disabled "
            "(destination.tls.insecure=true)."
        )
    if config["include_containers"]:
        LOG.info("LXC container status collection is enabled")

    stop_event = threading.Event()
    _install_signal_handlers(stop_event)

    publisher: Optional[MqttPublisher] = None
    if not args.dry_run:
        publisher = MqttPublisher(destination, config["publish_targets"])
        try:
            publisher.start()
        except Exception as exc:
            LOG.error("Could not initialize the MQTT client: %s", exc)
            publisher.stop()
            return 2

    temperature_reader = CpuTemperatureReader(config["cpu_temperature_path"])
    power_reader = PowerReader(
        source=config["power_source"],
        ipmi_command=config["power_ipmi_command"],
        ipmi_timeout=config["power_ipmi_timeout_seconds"],
        rapl_path=config["power_rapl_path"],
    )
    hostname = socket.gethostname()

    previous_cpu, previous_cores = read_cpu_snapshot()
    previous_network = read_net_counters()
    previous_time = time.monotonic()

    try:
        if args.once:
            if stop_event.wait(1.0):
                return 0
            _collect_and_emit(
                previous_cpu=previous_cpu,
                previous_cores=previous_cores,
                previous_network=previous_network,
                previous_time=previous_time,
                now=time.monotonic(),
                config=config,
                temperature_reader=temperature_reader,
                power_reader=power_reader,
                hostname=hostname,
                publisher=publisher,
                dry_run=args.dry_run,
            )
            return 0

        interval = config["interval_seconds"]
        next_sample = time.monotonic() + interval

        while not stop_event.is_set():
            wait_seconds = next_sample - time.monotonic()
            if wait_seconds > 0 and stop_event.wait(wait_seconds):
                break
            if stop_event.is_set():
                break

            now = time.monotonic()
            try:
                previous_cpu, previous_cores, previous_network, previous_time = (
                    _collect_and_emit(
                        previous_cpu=previous_cpu,
                        previous_cores=previous_cores,
                        previous_network=previous_network,
                        previous_time=previous_time,
                        now=now,
                        config=config,
                        temperature_reader=temperature_reader,
                        power_reader=power_reader,
                        hostname=hostname,
                        publisher=publisher,
                        dry_run=args.dry_run,
                    )
                )
            except Exception:
                # Keep the daemon alive; the next interval retries.  The
                # previous CPU/network counters are kept, so the next sample
                # simply covers a longer window.
                LOG.exception("Failed to collect or publish a sample")

            next_sample += interval
            if next_sample <= time.monotonic():
                # Sampling or publishing took longer than the interval; skip
                # missed slots instead of spinning to catch up.
                next_sample = time.monotonic() + interval
    except KeyboardInterrupt:
        pass
    finally:
        if publisher is not None:
            publisher.stop()

    LOG.info("Monitor stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
