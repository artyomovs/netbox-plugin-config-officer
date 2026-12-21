"""Talking to devices over SSH/Telnet with scrapli.

One collection opens one CLI session per device and runs a fixed, read-only
command set (:data:`COMMANDS`). The raw text is returned unparsed: parsing is
done by parsers.py and NetBox updates by netbox_sync.py. This module never
touches the database, which is what makes it safe to run in worker threads.

Connection strategy:

1. TCP check of the SSH port (``DEVICE_SSH_PORT`` or the per-device override).
2. SSH session with scrapli's system transport (OpenSSH).
3. If the SSH port is closed or the SSH session fails and ``TELNET_FALLBACK`` is
   enabled: the same on Telnet port 23.

Devices with a route through jump hosts (``SSH_JUMP_HOSTS`` / ``SSH_ROUTES``, see
routing.py) are checked at the first hop instead, and never fall back to Telnet.

Every attempt is recorded in :attr:`DeviceOutput.attempts` / :attr:`CollectionError.attempts`,
which end up in the job log, so it is always visible *why* a device failed.
"""

from __future__ import annotations

import logging
import socket
import time
from dataclasses import dataclass, field

from config_officer.choices import CollectFailChoices, TransportChoices
from config_officer.configuration import PluginSettings

from .routing import Route, bastion_login, route_for, ssh_config_file
from .targets import DeviceTarget

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CommandSet:
    """Read-only commands for one platform; None = not available on that platform."""

    version: str
    interfaces: str | None
    ip_interfaces: str | None
    vlans: str | None = None
    switchport: str | None = None
    inventory: str | None = "show inventory"
    cdp: str | None = "show cdp neighbors detail"
    lldp: str | None = "show lldp neighbors detail"
    bgp: tuple[str, ...] = ()  # several commands: their outputs are concatenated
    bgp_neighbors: tuple[str, ...] = ()  # for the local address of each session
    running_config: str = "show running-config"


COMMANDS = {
    "iosxe": CommandSet(
        "show version",
        "show interfaces",
        "show ip interface",
        vlans="show vlan brief",
        switchport="show interfaces switchport",
        bgp=("show bgp all summary",),
        bgp_neighbors=("show bgp all neighbors | include BGP neighbor is|Local host",),
    ),
    "nxos": CommandSet(
        "show version",
        "show interface",
        None,
        vlans="show vlan brief",
        switchport="show interface switchport",
        bgp=("show bgp ipv4 unicast summary vrf all", "show bgp ipv6 unicast summary vrf all"),
        bgp_neighbors=(
            "show bgp ipv4 unicast neighbors vrf all",
            "show bgp ipv6 unicast neighbors vrf all",
        ),
    ),
    "iosxr": CommandSet(
        "show version",
        "show interfaces",
        None,
        bgp=("show bgp all all summary", "show bgp vrf all summary"),
        bgp_neighbors=("show bgp neighbors", "show bgp vrf all neighbors"),
    ),
}

#: Optional data: (CommandSet attribute, DeviceOutput attribute, setting that enables it).
#: A failing optional command never fails the collection - the config backup matters more.
OPTIONAL_COMMANDS = (
    ("interfaces", "show_interfaces", "collect_interfaces_data"),
    ("ip_interfaces", "show_ip_interface", "collect_interfaces_data"),
    ("vlans", "show_vlan", "collect_vlans"),
    ("switchport", "show_switchport", "collect_vlans"),
    ("inventory", "show_inventory", "collect_inventory"),
    ("cdp", "show_cdp", "collect_neighbors"),
    ("lldp", "show_lldp", "collect_neighbors"),
    ("bgp", "show_bgp", "collect_bgp"),
    ("bgp_neighbors", "show_bgp_neighbors", "collect_bgp"),
)


@dataclass
class DeviceOutput:
    """Raw CLI output of one successful device session."""

    transport: str
    port: int
    show_version: str
    running_config: str
    show_interfaces: str = ""
    show_ip_interface: str = ""
    show_vlan: str = ""
    show_switchport: str = ""
    show_inventory: str = ""
    show_cdp: str = ""
    show_lldp: str = ""
    show_bgp: str = ""
    show_bgp_neighbors: str = ""
    attempts: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)  # optional commands the device rejected
    duration: float = 0.0


class CollectionError(Exception):
    """A device could not be collected. ``reason`` is a CollectFailChoices value."""

    def __init__(self, reason: str, message: str, attempts: list[str] | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.attempts = attempts or []


class _SessionError(Exception):
    """Internal: a session attempt failed; ``reason`` says at which stage."""

    def __init__(self, reason: str, error: Exception):
        super().__init__(f"{type(error).__name__}: {error}")
        self.reason = reason


def port_is_open(host: str, port: int, timeout: float) -> tuple[bool, str]:
    """TCP connect check. Returns ``(open, explanation)``."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, "port open"
    except TimeoutError:
        return False, f"timeout after {timeout}s"
    except ConnectionRefusedError:
        return False, "connection refused"
    except OSError as exc:
        return False, str(exc)


def open_connection(
    target: DeviceTarget,
    transport: str,
    port: int,
    settings: PluginSettings,
    route: Route | None = None,
):
    """Open a scrapli session; tests replace this function with a fake."""
    from scrapli.driver.core import IOSXEDriver, IOSXRDriver, NXOSDriver

    drivers = {"iosxe": IOSXEDriver, "nxos": NXOSDriver, "iosxr": IOSXRDriver}
    kwargs = {
        "host": target.host,
        "port": port,
        "auth_username": target.username,
        "auth_password": target.password,
        "auth_secondary": target.enable_password,
        "auth_strict_key": False,
        "timeout_socket": settings.connect_timeout,
        "timeout_transport": settings.command_timeout,
        "timeout_ops": settings.command_timeout,
        "transport": "telnet" if transport == TransportChoices.TRANSPORT_TELNET else "system",
    }
    if transport == TransportChoices.TRANSPORT_SSH and settings.ssh_config_file:
        kwargs["ssh_config_file"] = settings.ssh_config_file
    if route is not None:
        kwargs.update(_route_kwargs(target, route, settings))
    connection = drivers[target.driver](**kwargs)
    connection.open()
    return connection


def _route_kwargs(target: DeviceTarget, route: Route, settings: PluginSettings) -> dict:
    """scrapli arguments that send the session along ``route``."""
    kwargs: dict = {}
    bastion = route.bastion
    if bastion is not None:
        # The session ends at the bastion: it authenticates NetBox by key and logs in
        # to the device itself, so the device password is never sent to it.
        kwargs.update(
            host=bastion.host,
            port=bastion.port,
            auth_username=bastion_login(bastion, target),
            auth_password="",
            auth_private_key=bastion.private_key_path,
            auth_strict_key=bool(bastion.known_hosts_file),
        )
        if bastion.known_hosts_file:
            kwargs["ssh_known_hosts_file"] = bastion.known_hosts_file
    config = ssh_config_file(route, kwargs.get("host", target.host), settings.ssh_config_file)
    if config:
        kwargs["ssh_config_file"] = config
    return kwargs


class CommandRejected(RuntimeError):
    """The device answered with an error such as '% Invalid input detected'."""


def _send(connection, command: str) -> str:
    response = connection.send_command(command)
    if getattr(response, "failed", False):
        raise CommandRejected(
            f"{command!r} was rejected by the device: {response.result.strip()[:200]}"
        )
    return response.result


def _run_session(
    target: DeviceTarget,
    transport: str,
    port: int,
    settings: PluginSettings,
    route: Route | None = None,
) -> DeviceOutput:
    commands = COMMANDS[target.driver]
    try:
        connection = open_connection(target, transport, port, settings, route=route)
    except Exception as exc:
        raise _SessionError(CollectFailChoices.FAIL_LOGIN, exc) from exc

    warnings: list[str] = []
    unsupported: list[str] = []
    optional: dict[str, str] = {}
    try:
        try:
            show_version = _send(connection, commands.version)
            running_config = _send(connection, commands.running_config)
        except Exception as exc:
            raise _SessionError(CollectFailChoices.FAIL_CONFIG, exc) from exc

        for command_attr, output_attr, setting in OPTIONAL_COMMANDS:
            configured = getattr(commands, command_attr)
            if not configured or not getattr(settings, setting):
                continue
            outputs = []
            for command in (configured,) if isinstance(configured, str) else configured:
                try:
                    outputs.append(_send(connection, command))
                except CommandRejected:
                    unsupported.append(command)
                except Exception as exc:
                    warnings.append(f"{command!r} failed: {exc}")
            if outputs:
                optional[output_attr] = "\n".join(outputs)
    finally:
        try:
            connection.close()
        except Exception:  # closing a broken session must never hide the real result
            logger.debug("Error while closing the session to %s", target.host, exc_info=True)

    return DeviceOutput(
        transport=transport,
        port=port,
        show_version=show_version,
        running_config=running_config,
        warnings=warnings,
        unsupported=unsupported,
        **optional,
    )


def collect_output(target: DeviceTarget, settings: PluginSettings) -> DeviceOutput:
    """Connect to ``target`` and return its raw output, or raise :class:`CollectionError`."""
    started = time.monotonic()
    route = route_for(settings, target)
    plans = [(TransportChoices.TRANSPORT_SSH, target.port)]
    if route is None and settings.telnet_fallback and target.port != 23:
        plans.append((TransportChoices.TRANSPORT_TELNET, 23))

    attempts: list[str] = []
    session_error: _SessionError | None = None
    for transport, port in plans:
        label = f"{transport} {target.host}:{port}"
        check_host, check_port = target.host, port
        if route is not None:  # the device itself may not be reachable from NetBox
            label += f" {route.describe()}"
            check_host, check_port = route.first_hop
        reachable, explanation = port_is_open(check_host, check_port, settings.connect_timeout)
        if not reachable:
            attempts.append(f"{label}: {explanation}")
            continue
        try:
            output = _run_session(target, transport, port, settings, route=route)
        except _SessionError as exc:
            attempts.append(f"{label}: {exc}")
            session_error = exc
            logger.info("[%s] %s failed: %s", target.name, label, exc)
            continue
        attempts.append(f"{label}: OK")
        output.attempts = attempts
        output.duration = time.monotonic() - started
        return output

    if session_error is None:
        raise CollectionError(
            CollectFailChoices.FAIL_CONNECT,
            "Device unreachable: " + "; ".join(attempts),
            attempts,
        )
    stage = (
        "Login failed"
        if session_error.reason == CollectFailChoices.FAIL_LOGIN
        else "Command failed"
    )
    raise CollectionError(session_error.reason, f"{stage}: " + "; ".join(attempts), attempts)
