"""
Network metrics collector.

Gathers network throughput (bytes/packets sent and received, errors, drops),
interface configurations (IP addresses, link speeds, MTU), and connection states.
"""

from __future__ import annotations

import json
import logging
import socket
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import psutil

from mingmu.display.formatters import bytes_to_human, count
from mingmu.display.table import MetricRow, Section
from mingmu.i18n import t
from mingmu.utils.thresholds import Status

log = logging.getLogger(__name__)


# ── Data containers ──────────────────────────────────────────

@dataclass(slots=True)
class NetworkInterfaceInfo:
    """Configuration and state of a single network interface."""

    name: str
    ip_address: str = "N/A"
    netmask: str = "N/A"
    is_up: bool = False
    speed_mbps: int = 0
    mtu: int = 0


@dataclass(slots=True)
class NetworkInfo:
    """Aggregated network telemetry."""

    bytes_sent: int = 0
    bytes_recv: int = 0
    packets_sent: int = 0
    packets_recv: int = 0
    errin: int = 0
    errout: int = 0
    dropin: int = 0
    dropout: int = 0
    interfaces: list[NetworkInterfaceInfo] = field(default_factory=list)
    connections_count: int | None = None


# ── Collector ────────────────────────────────────────────────

def collect_network() -> NetworkInfo:
    """Collect network I/O counters, interface configurations, and connection stats."""
    info = NetworkInfo()

    # 1. Total I/O counters
    try:
        io_total = psutil.net_io_counters()
        if io_total:
            info.bytes_sent = io_total.bytes_sent
            info.bytes_recv = io_total.bytes_recv
            info.packets_sent = io_total.packets_sent
            info.packets_recv = io_total.packets_recv
            info.errin = io_total.errin
            info.errout = io_total.errout
            info.dropin = io_total.dropin
            info.dropout = io_total.dropout
    except Exception as exc:
        log.debug("Failed to read network I/O counters: %s", exc)

    # 2. Interface addresses & stats
    try:
        addrs = psutil.net_if_addrs()
        stats = psutil.net_if_stats()

        for if_name, addr_list in addrs.items():
            # Skip loopback interface from primary list
            if if_name in ("lo", "lo0"):
                continue

            ipv4 = "N/A"
            mask = "N/A"
            for snic in addr_list:
                if snic.family == socket.AF_INET:
                    ipv4 = snic.address
                    mask = snic.netmask or "N/A"
                    break

            # Interface operational parameters
            if_stat = stats.get(if_name)
            is_up = if_stat.isup if if_stat else False
            speed = if_stat.speed if if_stat else 0
            mtu = if_stat.mtu if if_stat else 0

            # Only include interfaces that have an assigned IP or are up
            if is_up or ipv4 != "N/A":
                info.interfaces.append(NetworkInterfaceInfo(
                    name=if_name,
                    ip_address=ipv4,
                    netmask=mask,
                    is_up=is_up,
                    speed_mbps=speed,
                    mtu=mtu,
                ))
    except Exception as exc:
        log.debug("Failed to list network interfaces: %s", exc)

    # 3. Connection count (requires permissions, catch gracefully)
    try:
        conns = psutil.net_connections(kind="inet")
        info.connections_count = len(conns)
    except (psutil.AccessDenied, PermissionError, OSError):
        info.connections_count = None
    except Exception as exc:
        log.debug("Failed to list network connections: %s", exc)
        info.connections_count = None

    return info


# ── Table Section Builders ───────────────────────────────────

def build_network_section(info: NetworkInfo | None = None) -> Section:
    """Build a compact overview table ``Section`` for network activity."""
    if info is None:
        info = collect_network()
    _record_network_sample(info, minimum_interval=timedelta(minutes=15))

    rows: list[MetricRow] = []

    # Traffic summary
    rows.append(MetricRow(
        t("bytes_received"),
        bytes_to_human(info.bytes_recv),
        Status.INFO,
    ))
    rows.append(MetricRow(
        t("bytes_sent"),
        bytes_to_human(info.bytes_sent),
        Status.INFO,
    ))

    # Active interfaces summary
    active_ifs = [iface for iface in info.interfaces if iface.is_up and iface.ip_address != "N/A"]
    if active_ifs:
        primary = active_ifs[0]
        rows.append(MetricRow(
            f"{t('net_interface')} ({primary.name})",
            primary.ip_address,
            Status.GOOD,
        ))

    rows.append(MetricRow(
        t("net_active_interfaces"),
        str(len(active_ifs)),
        Status.INFO,
    ))

    # Error status check (elevated errors/drops warrant WARNING)
    overall = Status.GOOD
    if (info.errin + info.errout) > 1000 or (info.dropin + info.dropout) > 1000:
        overall = Status.WARNING

    return Section(title=t("sec_network"), icon="NET", overall_status=overall, rows=rows)


def build_advanced_network_section() -> Section:
    """Build an expanded, detailed diagnostics table for network adapters & stats."""
    info = collect_network()
    _record_network_sample(info, minimum_interval=timedelta(minutes=15))
    rows: list[MetricRow] = []

    # Traffic I/O
    rows.append(MetricRow(t("bytes_received"), bytes_to_human(info.bytes_recv), Status.INFO))
    rows.append(MetricRow(t("bytes_sent"), bytes_to_human(info.bytes_sent), Status.INFO))
    rows.append(MetricRow(t("packets_received"), count(info.packets_recv), Status.INFO))
    rows.append(MetricRow(t("packets_sent"), count(info.packets_sent), Status.INFO))

    # Errors & Drops
    err_str = f"In: {count(info.errin)} · Out: {count(info.errout)}"
    err_stat = Status.WARNING if (info.errin + info.errout) > 0 else Status.GOOD
    rows.append(MetricRow(t("net_errors"), err_str, err_stat))

    drop_str = f"In: {count(info.dropin)} · Out: {count(info.dropout)}"
    drop_stat = Status.WARNING if (info.dropin + info.dropout) > 0 else Status.GOOD
    rows.append(MetricRow(t("net_drops"), drop_str, drop_stat))

    # Active connections count
    if info.connections_count is not None:
        rows.append(MetricRow(t("net_connections"), count(info.connections_count), Status.INFO))

    # Interface breakdown
    for iface in info.interfaces:
        up_badge = Status.GOOD if iface.is_up else Status.UNKNOWN
        speed_str = f" · {iface.speed_mbps} Mbps" if iface.speed_mbps > 0 else ""
        mtu_str = f" · MTU {iface.mtu}" if iface.mtu > 0 else ""
        rows.append(MetricRow(
            f"  net> {iface.name}",
            f"{iface.ip_address}{speed_str}{mtu_str}",
            up_badge,
        ))

    overall = Status.GOOD
    if (info.errin + info.errout) > 1000 or (info.dropin + info.dropout) > 1000:
        overall = Status.WARNING

    return Section(
        title=t("sec_adv_network"),
        icon="NET",
        overall_status=overall,
        rows=rows,
    )


def _history_path() -> Path:
    """Return the per-user location used for persisted network samples."""
    return Path.home() / ".mingmu" / "network_history.json"


def _load_history(path: Path) -> list[dict[str, int | str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [
                item for item in data
                if isinstance(item, dict)
                and isinstance(item.get("timestamp"), str)
                and isinstance(item.get("sent"), int)
                and isinstance(item.get("recv"), int)
            ]
    except (OSError, json.JSONDecodeError):
        pass
    return []


def _record_network_sample(
    info: NetworkInfo,
    path: Path | None = None,
    minimum_interval: timedelta = timedelta(0),
) -> list[dict[str, int | str]]:
    """Persist a traffic-counter snapshot and return retained samples."""
    target = path or _history_path()
    samples = _load_history(target)
    now = datetime.now().astimezone()
    if samples and minimum_interval:
        try:
            most_recent = datetime.fromisoformat(str(samples[-1]["timestamp"]))
            if now - most_recent < minimum_interval:
                return samples
        except (ValueError, TypeError, KeyError):
            pass
    samples.append({
        "timestamp": now.isoformat(),
        "sent": info.bytes_sent,
        "recv": info.bytes_recv,
    })
    cutoff = now - timedelta(days=32)
    retained = []
    for sample in samples:
        try:
            sampled_at = datetime.fromisoformat(str(sample["timestamp"]))
            if sampled_at >= cutoff:
                retained.append(sample)
        except (ValueError, TypeError):
            continue

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(retained, indent=2), encoding="utf-8")
        temporary.replace(target)
    except OSError as exc:
        log.debug("Could not save network history: %s", exc)
    return retained


def build_professional_network_section(info: NetworkInfo | None = None) -> Section:
    """Build rolling 30-day and daily traffic estimates from saved samples.

    Counter deltas are attributed to the local calendar day of the later sample.
    Days without a sample interval are shown as untracked instead of zero.
    """
    if info is None:
        info = collect_network()
    samples = _record_network_sample(info)
    today = datetime.now().astimezone().date()
    daily: dict[date, dict[str, int | bool]] = {}

    for previous, current in zip(samples, samples[1:]):
        try:
            previous_at = datetime.fromisoformat(str(previous["timestamp"]))
            sampled_at = datetime.fromisoformat(str(current["timestamp"]))
            day = sampled_at.astimezone().date()
            sent_before, recv_before = int(previous["sent"]), int(previous["recv"])
            sent_now, recv_now = int(current["sent"]), int(current["recv"])
        except (ValueError, TypeError, KeyError):
            continue
        # Do not assign multi-day gaps to one day; their daily split is unknowable.
        if sampled_at - previous_at > timedelta(hours=36):
            continue
        if day < today - timedelta(days=29) or day > today:
            continue
        # A counter may reset after a reboot; the new value is a lower-bound estimate.
        sent_delta = sent_now - sent_before if sent_now >= sent_before else sent_now
        recv_delta = recv_now - recv_before if recv_now >= recv_before else recv_now
        bucket = daily.setdefault(day, {"sent": 0, "recv": 0, "tracked": False})
        bucket["sent"] = int(bucket["sent"]) + sent_delta
        bucket["recv"] = int(bucket["recv"]) + recv_delta
        bucket["tracked"] = True

    since_30 = today - timedelta(days=29)
    last_30 = [
        values for day, values in daily.items()
        if since_30 <= day <= today and values["tracked"]
    ]
    rows: list[MetricRow] = []
    total_sent = sum(int(item["sent"]) for item in last_30)
    total_recv = sum(int(item["recv"]) for item in last_30)
    rows.append(MetricRow(t("net_history_30d"), bytes_to_human(total_sent + total_recv), Status.INFO))
    rows.append(MetricRow(t("net_history_30d_down"), bytes_to_human(total_recv), Status.INFO))
    rows.append(MetricRow(t("net_history_30d_up"), bytes_to_human(total_sent), Status.INFO))

    for week in range(3, -1, -1):
        end_day = today - timedelta(days=week * 7)
        start_day = end_day - timedelta(days=6)
        week_values = [
            values for day, values in daily.items()
            if start_day <= day <= end_day and values["tracked"]
        ]
        week_total = sum(int(item["sent"]) + int(item["recv"]) for item in week_values)
        label = t("net_history_week", week=4 - week, start=start_day.strftime("%m-%d"), end=end_day.strftime("%m-%d"))
        value = bytes_to_human(week_total) if week_values else t("net_history_untracked")
        rows.append(MetricRow(label, value, Status.INFO))

    rows.append(MetricRow(t("net_history_daily_heading"), t("net_history_daily_hint"), Status.INFO))
    for offset in range(29, -1, -1):
        day = today - timedelta(days=offset)
        values = daily.get(day)
        if values and values["tracked"]:
            value = bytes_to_human(int(values["sent"]) + int(values["recv"]))
        else:
            value = t("net_history_untracked")
        rows.append(MetricRow(day.isoformat(), value, Status.INFO))

    return Section(
        title=t("sec_net_history"),
        icon="NET",
        overall_status=Status.INFO if last_30 else Status.UNKNOWN,
        rows=rows,
    )
