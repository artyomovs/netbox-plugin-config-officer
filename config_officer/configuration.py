"""Plugin settings: one parsed, validated, immutable object.

Where values come from (highest priority first):

1. Environment variable ``CO_<KEY>`` (``CO_GIT_REMOTE_<KEY>`` for keys of the
   ``GIT_REMOTE`` dict). Handy for containers and secrets.
2. ``PLUGINS_CONFIG["config_officer"]`` in NetBox's ``configuration.py``.
3. The defaults in ``_SCHEMA`` below.

Every other module calls :func:`get_settings` instead of reading Django
settings, so parsing and validation live only here. Mistakes (unknown keys,
values of the wrong type, invalid regexes) never crash NetBox: the default is
used and a warning is logged at startup (see ``ConfigOfficerConfig.ready``).
"""

from __future__ import annotations

import functools
import ipaddress
import json
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PLUGIN_NAME = "config_officer"
ENV_PREFIX = "CO_"

#: Platform drivers the collector knows how to talk to (keys of collection.connection.DRIVERS).
SUPPORTED_DRIVERS = ("iosxe", "nxos", "iosxr")

DEFAULT_SENSITIVE_PREFIXES = ("username", "ssh", "snmp-server user", "crypto", "key", "password")
DEFAULT_VOLATILE_LINE_PATTERNS = (
    r"^!Time:",
    r"^!Running configuration last done at:",
    r"^!NVRAM config last updated",
    r"^! Last configuration change",
    r"^ntp clock-period",
)

# key -> (type, default). The type drives parsing of environment variables.
_SCHEMA: dict[str, tuple[type, Any]] = {
    # How to reach devices
    "DEVICE_USERNAME": (str, "cisco"),
    "DEVICE_PASSWORD": (str, "cisco"),
    "DEVICE_ENABLE_PASSWORD": (str, ""),
    "DEVICE_SSH_PORT": (int, 22),
    "DEVICE_SPECIFIC_CONF": (dict, {}),
    "DEFAULT_PLATFORM": (str, "nxos"),
    "PLATFORM_MAP": (dict, {}),
    "TELNET_FALLBACK": (bool, True),
    "SSH_CONFIG_FILE": (str, ""),
    "CONNECT_TIMEOUT": (int, 20),
    "COMMAND_TIMEOUT": (int, 60),
    "SSH_JUMP_HOSTS": (dict, {}),
    "SSH_ROUTES": (list[dict], []),
    # Collection runs
    "COLLECTION_CONCURRENCY": (int, 8),
    "COLLECTION_JOB_TIMEOUT": (int, 7200),
    "RESULT_RETENTION_DAYS": (int, 90),
    "COLLECT_INTERFACES_DATA": (bool, True),
    "COLLECT_PORT_CHANNEL_DATA": (bool, True),
    "COLLECT_VLANS": (bool, True),
    "COLLECT_INVENTORY": (bool, True),
    "COLLECT_NEIGHBORS": (bool, True),
    "CREATE_CABLES": (bool, False),
    "COLLECT_BGP": (bool, True),
    "SYNC_BGP_SESSIONS": (bool, False),
    "BGP_ASN_RIR": (str, ""),
    # Where configs are stored
    "CONFIGS_REPO_DIR": (str, "/device_configs"),
    "CONFIGS_SUBPATH": (str, "netbox"),
    "GIT_REMOTE": (dict, {}),
    "SENSITIVE_PREFIXES": (list, list(DEFAULT_SENSITIVE_PREFIXES)),
    "VOLATILE_LINE_PATTERNS": (list, list(DEFAULT_VOLATILE_LINE_PATTERNS)),
    # Device custom fields updated after each successful collection
    "CF_NAME_SW_VERSION": (str, "version"),
    "CF_NAME_SSH": (str, "ssh"),
    "CF_NAME_LAST_COLLECT_DATE": (str, "last_collect_date"),
    "CF_NAME_LAST_COLLECT_TIME": (str, "last_collect_time"),
    # Compliance
    "COMPLIANCE_MAX_CONFIG_AGE_DAYS": (int, 7),
}

_GIT_REMOTE_SCHEMA: dict[str, tuple[type, Any]] = {
    "ENABLED": (bool, True),
    "URL": (str, ""),
    "NAME": (str, "origin"),
    "BRANCH": (str, "netbox"),
    "SSH_KEY_PATH": (str, ""),
    "AUTHOR": (str, "Netbox <netbox@example.com>"),
}

#: One entry of SSH_JUMP_HOSTS. Without LOGIN_TEMPLATE the host is a plain SSH jump
#: host (OpenSSH ProxyJump): the session goes through it and logs in to the device
#: with the device credentials. With LOGIN_TEMPLATE it is a bastion that logs in to
#: the device itself (PrivX, CyberArk PSM for SSH, ...): the session ends at the
#: bastion, with the device named in the login. Hosts are chained with VIA.
_JUMP_HOST_SCHEMA: dict[str, tuple[type, Any]] = {
    "HOST": (str, ""),
    "PORT": (int, 22),
    "USERNAME": (str, ""),
    "PRIVATE_KEY_PATH": (str, ""),
    "KNOWN_HOSTS_FILE": (str, ""),  # empty = the host key is not verified
    "VIA": (str, ""),  # name of the jump host to reach this one through
    "LOGIN_TEMPLATE": (str, ""),
    "TARGET_USERNAME": (str, ""),  # {target_user}; empty = DEVICE_USERNAME
    "ESCAPE_PERCENT": (str, "auto"),  # write '%' as '%%' (OpenSSH >= 10.0p2): auto/yes/no
}
_ESCAPE_PERCENT_VALUES = ("auto", "yes", "no")
#: Placeholders a LOGIN_TEMPLATE may use.
LOGIN_TEMPLATE_FIELDS = ("target_user", "target_host", "target_port", "device", "jump_user")
_ROUTE_KEYS = ("VIA", "PREFIXES", "SITES", "TAGS", "DEVICES")
#: SSH_ROUTE value (per device) / VIA value (in SSH_ROUTES) for "no jump host".
DIRECT = "direct"

# Keys people commonly set by mistake, with a hint that explains what to do instead.
_KNOWN_MISTAKES = {
    "NETBOX_DEVICES_CONFIGS_REPO_DIR": (
        "'NETBOX_DEVICES_CONFIGS_REPO_DIR' is not a setting of this plugin and is ignored "
        "(older README versions mentioned it by mistake). Use 'CONFIGS_REPO_DIR'. "
        "Configs are currently stored in {repo_dir!r}."
    ),
}

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


class _InvalidValue(ValueError):
    pass


@dataclass(frozen=True)
class GitRemoteSettings:
    """Optional remote the configs repository is pushed to after each run."""

    enabled: bool
    url: str
    name: str
    branch: str
    ssh_key_path: str
    author: str

    @property
    def is_configured(self) -> bool:
        return self.enabled and bool(self.url)


@dataclass(frozen=True)
class JumpHost:
    name: str
    host: str
    port: int
    username: str
    private_key_path: str
    known_hosts_file: str
    via: str
    login_template: str
    target_username: str
    escape_percent: str

    @property
    def is_bastion(self) -> bool:
        """The session ends here; the bastion logs in to the device itself."""
        return bool(self.login_template)

    def describe(self) -> str:
        return f"{self.name} ({self.host}:{self.port})"


@dataclass(frozen=True)
class RouteRule:
    """First matching rule picks the jump host. Criteria are ANDed; values within one ORed."""

    via: str  # jump host name, or DIRECT
    prefixes: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    sites: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    devices: tuple[str, ...] = ()

    def matches(self, name: str, address: str, site: str, tags: tuple[str, ...]) -> bool:
        if self.devices and name not in self.devices:
            return False
        if self.sites and site not in self.sites:
            return False
        if self.tags and not set(self.tags) & set(tags):
            return False
        if self.prefixes:
            try:
                ip = ipaddress.ip_address(address)
            except ValueError:
                return False
            if not any(ip in prefix for prefix in self.prefixes if prefix.version == ip.version):
                return False
        return True


@dataclass(frozen=True)
class DeviceCredentials:
    username: str
    password: str
    enable_password: str
    port: int


@dataclass(frozen=True)
class PluginSettings:
    # Device access
    device_username: str
    device_password: str
    device_enable_password: str
    device_ssh_port: int
    device_specific_conf: dict
    default_platform: str
    platform_map: dict
    telnet_fallback: bool
    ssh_config_file: str
    connect_timeout: int
    command_timeout: int
    jump_hosts: dict[str, JumpHost]
    routes: tuple[RouteRule, ...]
    # Collection runs
    collection_concurrency: int
    collection_job_timeout: int
    result_retention_days: int
    collect_interfaces_data: bool
    collect_port_channel_data: bool
    collect_vlans: bool
    collect_inventory: bool
    collect_neighbors: bool
    create_cables: bool
    collect_bgp: bool
    sync_bgp_sessions: bool
    bgp_asn_rir: str
    # Storage
    configs_repo_dir: str
    configs_subpath: str
    git_remote: GitRemoteSettings
    sensitive_prefixes: tuple[str, ...]
    volatile_line_patterns: tuple[str, ...]
    # Custom field names (an empty name disables that field)
    cf_sw_version: str
    cf_ssh: str
    cf_last_collect_date: str
    cf_last_collect_time: str
    # Compliance
    compliance_max_config_age_days: int
    # Problems found while parsing; logged once at startup
    warnings: tuple[str, ...] = field(default=(), compare=False)

    @property
    def configs_path(self) -> Path:
        """Directory holding the ``<hostname>_running.txt`` files."""
        return Path(self.configs_repo_dir) / self.configs_subpath

    @functools.cached_property
    def volatile_regexes(self) -> tuple[re.Pattern, ...]:
        return tuple(re.compile(p) for p in self.volatile_line_patterns)

    def credentials_for(self, hostname: str) -> DeviceCredentials:
        """Global credentials, overridden per device by ``DEVICE_SPECIFIC_CONF[hostname]``."""
        override = self.device_specific_conf.get(hostname) or {}
        return DeviceCredentials(
            username=override.get("DEVICE_USERNAME", self.device_username),
            password=override.get("DEVICE_PASSWORD", self.device_password),
            enable_password=override.get("DEVICE_ENABLE_PASSWORD", self.device_enable_password),
            port=int(override.get("DEVICE_SSH_PORT", self.device_ssh_port)),
        )

    def jump_chain(self, name: str) -> tuple[JumpHost, ...]:
        """``name`` and the hosts it is reached through, in connection order (first hop first).

        Chains are validated when the settings are loaded, so this cannot loop.
        """
        chain: list[JumpHost] = []
        while name:
            jump = self.jump_hosts[name]
            chain.insert(0, jump)
            name = jump.via
        return tuple(chain)

    def jump_host_for(
        self, name: str, address: str, site: str = "", tags: tuple[str, ...] = ()
    ) -> str | None:
        """Name of the jump host a device is reached through, or None (direct).

        ``DEVICE_SPECIFIC_CONF[name]["SSH_ROUTE"]`` wins over ``SSH_ROUTES``.
        """
        override = (self.device_specific_conf.get(name) or {}).get("SSH_ROUTE")
        if override in self.jump_hosts:
            return override
        if override == DIRECT:
            return None
        for rule in self.routes:
            if rule.matches(name, address, site, tags):
                return None if rule.via == DIRECT else rule.via
        return None

    def log_warnings(self) -> None:
        for message in self.warnings:
            logger.warning("[config_officer] %s", message)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise _InvalidValue(f"expected a boolean, got {value!r}")


def _to_int(value: Any) -> int:
    if isinstance(value, bool):  # bool is an int subclass; reject it explicitly
        raise _InvalidValue(f"expected an integer, got {value!r}")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise _InvalidValue(f"expected an integer, got {value!r}") from None


def _to_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str | int | float):
        return str(value)
    raise _InvalidValue(f"expected a string, got {value!r}")


def _to_list(value: Any) -> list[str]:
    """A list, or a comma-separated / JSON string (environment variables)."""
    if isinstance(value, str):
        text = value.strip()
        value = (
            _parse_json(text, list)
            if text.startswith("[")
            else [item.strip() for item in text.split(",")]
        )
    if not isinstance(value, list | tuple):
        raise _InvalidValue(f"expected a list, got {value!r}")
    return [str(item) for item in value if str(item).strip()]


def _to_dict(value: Any) -> dict:
    """A dict, or a JSON object string (environment variables)."""
    if isinstance(value, str):
        value = _parse_json(value, dict)
    if not isinstance(value, Mapping):
        raise _InvalidValue(f"expected a dict, got {value!r}")
    return dict(value)


def _to_records(value: Any) -> list[dict]:
    """A list of dicts, or a JSON array of objects (environment variables)."""
    if isinstance(value, str):
        value = _parse_json(value, list)
    if not isinstance(value, list | tuple) or not all(isinstance(v, Mapping) for v in value):
        raise _InvalidValue(f"expected a list of dicts, got {value!r}")
    return [dict(v) for v in value]


_COERCERS = {
    bool: _to_bool,
    int: _to_int,
    str: _to_str,
    list: _to_list,
    dict: _to_dict,
    list[dict]: _to_records,
}


def _coerce(value: Any, expected: type) -> Any:
    """Convert a PLUGINS_CONFIG or environment value to ``expected``; raise _InvalidValue."""
    return _COERCERS[expected](value)


def _parse_json(text: str, expected: type) -> Any:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _InvalidValue(f"invalid JSON ({exc})") from None
    if not isinstance(value, expected):
        raise _InvalidValue(f"expected a JSON {expected.__name__}")
    return value


def _resolve(
    schema: dict[str, tuple[type, Any]],
    configured: Mapping,
    environ: Mapping,
    env_prefix: str,
    label_prefix: str,
    warnings: list[str],
) -> dict[str, Any]:
    values = {}
    for key, (expected, default) in schema.items():
        env_name = f"{env_prefix}{key}"
        if env_name in environ:
            raw, source = environ[env_name], f"environment variable {env_name}"
        elif key in configured:
            raw, source = configured[key], f"setting {label_prefix}{key}"
        else:
            values[key] = default
            continue
        try:
            values[key] = _coerce(raw, expected)
        except _InvalidValue as exc:
            warnings.append(f"Invalid {source}: {exc}. Using the default {default!r}.")
            values[key] = default
    return values


def _jump_host(name: str, raw: Any, warnings: list[str]) -> JumpHost | None:
    """One SSH_JUMP_HOSTS entry, or None (with a warning) if it cannot be used."""
    label = f"SSH_JUMP_HOSTS[{name!r}]"
    if not isinstance(raw, Mapping):
        warnings.append(f"{label} must be a dict; ignored.")
        return None
    if name == DIRECT:
        warnings.append(f"{label}: {DIRECT!r} is reserved (no jump host); ignored.")
        return None
    values = _resolve(_JUMP_HOST_SCHEMA, raw, {}, "", f"{label}.", warnings)
    for key in sorted(raw.keys() - _JUMP_HOST_SCHEMA.keys()):
        warnings.append(f"Unknown setting '{label}.{key}' is ignored (typo?).")
    if not values["HOST"]:
        warnings.append(f"{label}: HOST is empty; jump host ignored.")
        return None
    template = values["LOGIN_TEMPLATE"]
    try:
        template.format(**dict.fromkeys(LOGIN_TEMPLATE_FIELDS, "x"))
    except (KeyError, IndexError, ValueError) as exc:
        warnings.append(
            f"{label}.LOGIN_TEMPLATE {template!r} is invalid ({exc!r}); "
            f"placeholders: {', '.join(LOGIN_TEMPLATE_FIELDS)}. Jump host ignored."
        )
        return None
    escape = values["ESCAPE_PERCENT"].strip().lower()
    if escape not in _ESCAPE_PERCENT_VALUES:
        warnings.append(f"{label}.ESCAPE_PERCENT must be one of {_ESCAPE_PERCENT_VALUES}.")
        escape = "auto"
    if not values["KNOWN_HOSTS_FILE"]:
        warnings.append(f"{label}: KNOWN_HOSTS_FILE is empty, the host key is not verified.")
    return JumpHost(
        name=name,
        host=values["HOST"],
        port=values["PORT"],
        username=values["USERNAME"],
        private_key_path=values["PRIVATE_KEY_PATH"],
        known_hosts_file=values["KNOWN_HOSTS_FILE"],
        via=values["VIA"],
        login_template=template,
        target_username=values["TARGET_USERNAME"],
        escape_percent=escape,
    )


def _chain_problem(name: str, hosts: Mapping[str, JumpHost]) -> str:
    """Why the VIA chain of ``name`` cannot be used ("" if it can).

    Unknown names, loops, and a bastion in the middle (a bastion ends the session,
    nothing can be reached *through* it) break a chain.
    """
    seen, current = [name], hosts[name].via
    while current:
        if current not in hosts:
            return f"VIA {current!r} is not a usable jump host"
        if current in seen:
            return "VIA chain loops: " + " -> ".join([*seen, current])
        if hosts[current].is_bastion:
            return f"VIA {current!r} is a bastion (LOGIN_TEMPLATE); it cannot be a hop"
        seen.append(current)
        current = hosts[current].via
    return ""


def _jump_hosts(configured: Mapping, warnings: list[str]) -> dict[str, JumpHost]:
    """Parse SSH_JUMP_HOSTS; drop (with a warning) hosts that cannot be used."""
    parsed = {}
    for name, raw in configured.items():
        jump = _jump_host(str(name), raw, warnings)
        if jump is not None:
            parsed[jump.name] = jump
    usable = {}
    for name, jump in parsed.items():
        problem = _chain_problem(name, parsed)
        if problem:
            warnings.append(f"SSH_JUMP_HOSTS[{name!r}]: {problem}; jump host ignored.")
        else:
            usable[name] = jump
    return usable


def _routes(
    configured: list[dict], jump_hosts: Mapping, warnings: list[str]
) -> tuple[RouteRule, ...]:
    rules = []
    for index, raw in enumerate(configured):
        label = f"SSH_ROUTES[{index}]"
        for key in sorted(raw.keys() - set(_ROUTE_KEYS)):
            warnings.append(f"Unknown setting '{label}.{key}' is ignored (typo?).")
        via = str(raw.get("VIA") or DIRECT)
        if via != DIRECT and via not in jump_hosts:
            warnings.append(f"{label}: VIA {via!r} is not a usable jump host; rule ignored.")
            continue
        try:
            lists = {key: _to_list(raw.get(key) or []) for key in _ROUTE_KEYS[1:]}
            prefixes = tuple(ipaddress.ip_network(p, strict=False) for p in lists["PREFIXES"])
        except (_InvalidValue, ValueError) as exc:
            warnings.append(f"{label}: {exc}; rule ignored.")
            continue
        rules.append(
            RouteRule(
                via=via,
                prefixes=prefixes,
                sites=tuple(lists["SITES"]),
                tags=tuple(lists["TAGS"]),
                devices=tuple(lists["DEVICES"]),
            )
        )
    return tuple(rules)


def load_settings(plugin_config: Mapping | None, environ: Mapping | None = None) -> PluginSettings:
    """Build :class:`PluginSettings` from a PLUGINS_CONFIG dict and an environment mapping.

    Pure function (no Django access) so it can be unit tested directly.
    """
    plugin_config = dict(plugin_config or {})
    environ = environ if environ is not None else {}
    warnings: list[str] = []

    values = _resolve(_SCHEMA, plugin_config, environ, ENV_PREFIX, "", warnings)
    remote = _resolve(
        _GIT_REMOTE_SCHEMA,
        values["GIT_REMOTE"],
        environ,
        f"{ENV_PREFIX}GIT_REMOTE_",
        "GIT_REMOTE.",
        warnings,
    )

    jump_hosts = _jump_hosts(values["SSH_JUMP_HOSTS"], warnings)
    routes = _routes(values["SSH_ROUTES"], jump_hosts, warnings)
    for name, override in values["DEVICE_SPECIFIC_CONF"].items():
        route = (override or {}).get("SSH_ROUTE") if isinstance(override, Mapping) else None
        if route is not None and route != DIRECT and route not in jump_hosts:
            warnings.append(
                f"DEVICE_SPECIFIC_CONF[{name!r}].SSH_ROUTE {route!r} is not a usable jump host; "
                "SSH_ROUTES decide for this device."
            )

    for key in sorted(plugin_config.keys() - _SCHEMA.keys()):
        hint = _KNOWN_MISTAKES.get(key, "Unknown setting {key!r} is ignored (typo?).")
        warnings.append(hint.format(key=key, repo_dir=values["CONFIGS_REPO_DIR"]))
    for key in sorted(values["GIT_REMOTE"].keys() - _GIT_REMOTE_SCHEMA.keys()):
        warnings.append(f"Unknown setting 'GIT_REMOTE.{key}' is ignored (typo?).")

    default_platform = values["DEFAULT_PLATFORM"].lower()
    if default_platform not in SUPPORTED_DRIVERS:
        warnings.append(
            f"DEFAULT_PLATFORM {default_platform!r} is not one of {SUPPORTED_DRIVERS}; using 'nxos'."
        )
        default_platform = "nxos"

    platform_map = {}
    for platform, driver in values["PLATFORM_MAP"].items():
        if str(driver).lower() in SUPPORTED_DRIVERS:
            platform_map[str(platform).lower()] = str(driver).lower()
        else:
            warnings.append(
                f"PLATFORM_MAP[{platform!r}]: unknown driver {driver!r}; entry ignored."
            )

    volatile_patterns = []
    for pattern in values["VOLATILE_LINE_PATTERNS"]:
        try:
            re.compile(pattern)
            volatile_patterns.append(pattern)
        except re.error as exc:
            warnings.append(f"VOLATILE_LINE_PATTERNS: invalid regex {pattern!r} ({exc}); ignored.")

    concurrency = values["COLLECTION_CONCURRENCY"]
    if not 1 <= concurrency <= 64:
        warnings.append(
            f"COLLECTION_CONCURRENCY must be between 1 and 64, got {concurrency}; using 8."
        )
        concurrency = 8

    return PluginSettings(
        device_username=values["DEVICE_USERNAME"],
        device_password=values["DEVICE_PASSWORD"],
        device_enable_password=values["DEVICE_ENABLE_PASSWORD"],
        device_ssh_port=values["DEVICE_SSH_PORT"],
        device_specific_conf=values["DEVICE_SPECIFIC_CONF"],
        default_platform=default_platform,
        platform_map=platform_map,
        telnet_fallback=values["TELNET_FALLBACK"],
        ssh_config_file=values["SSH_CONFIG_FILE"],
        connect_timeout=values["CONNECT_TIMEOUT"],
        command_timeout=values["COMMAND_TIMEOUT"],
        jump_hosts=jump_hosts,
        routes=routes,
        collection_concurrency=concurrency,
        collection_job_timeout=max(values["COLLECTION_JOB_TIMEOUT"], 60),
        result_retention_days=max(values["RESULT_RETENTION_DAYS"], 0),
        collect_interfaces_data=values["COLLECT_INTERFACES_DATA"],
        collect_port_channel_data=values["COLLECT_PORT_CHANNEL_DATA"],
        collect_vlans=values["COLLECT_VLANS"],
        collect_inventory=values["COLLECT_INVENTORY"],
        collect_neighbors=values["COLLECT_NEIGHBORS"],
        create_cables=values["CREATE_CABLES"],
        collect_bgp=values["COLLECT_BGP"],
        sync_bgp_sessions=values["SYNC_BGP_SESSIONS"],
        bgp_asn_rir=values["BGP_ASN_RIR"],
        configs_repo_dir=values["CONFIGS_REPO_DIR"],
        configs_subpath=values["CONFIGS_SUBPATH"],
        git_remote=GitRemoteSettings(
            enabled=remote["ENABLED"],
            url=remote["URL"],
            name=remote["NAME"],
            branch=remote["BRANCH"],
            ssh_key_path=remote["SSH_KEY_PATH"],
            author=remote["AUTHOR"],
        ),
        sensitive_prefixes=tuple(values["SENSITIVE_PREFIXES"]),
        volatile_line_patterns=tuple(volatile_patterns),
        cf_sw_version=values["CF_NAME_SW_VERSION"],
        cf_ssh=values["CF_NAME_SSH"],
        cf_last_collect_date=values["CF_NAME_LAST_COLLECT_DATE"],
        cf_last_collect_time=values["CF_NAME_LAST_COLLECT_TIME"],
        compliance_max_config_age_days=values["COMPLIANCE_MAX_CONFIG_AGE_DAYS"],
        warnings=tuple(warnings),
    )


@functools.cache
def get_settings() -> PluginSettings:
    """Settings of the running NetBox instance (parsed once per process)."""
    from django.conf import settings

    return load_settings(settings.PLUGINS_CONFIG.get(PLUGIN_NAME, {}), os.environ)
