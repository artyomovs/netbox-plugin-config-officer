"""SSH jump hosts and bastions: settings, route selection, login names, OpenSSH config."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from config_officer.collection import routing
from config_officer.configuration import load_settings

PRIVX = {
    "HOST": "privx.example.com",
    "PORT": 2222,
    "USERNAME": "svc-netbox",
    "PRIVATE_KEY_PATH": "/keys/privx",
    "KNOWN_HOSTS_FILE": "/keys/known_hosts",
    "LOGIN_TEMPLATE": "{target_user}%{target_host}%{jump_user}",
    "TARGET_USERNAME": "privx",
}
JUMP = {"HOST": "10.1.0.5", "USERNAME": "jump", "KNOWN_HOSTS_FILE": "/keys/known_hosts"}


def device(name="sw1", host="10.88.1.201", port=22, site="", tags=()):
    return SimpleNamespace(name=name, host=host, port=port, username="admin", site=site, tags=tags)


def test_no_jump_hosts_by_default():
    settings = load_settings({})
    assert settings.jump_hosts == {}
    assert routing.route_for(settings, device()) is None
    assert settings.warnings == ()


def test_routes_first_match_wins_and_criteria_are_anded():
    settings = load_settings(
        {
            "SSH_JUMP_HOSTS": {"privx": PRIVX, "jh": JUMP},
            "SSH_ROUTES": [
                {"VIA": "direct", "DEVICES": ["lab-sw"]},
                {"VIA": "jh", "SITES": ["wa"], "TAGS": ["legacy", "lab"]},
                {"VIA": "privx", "PREFIXES": ["10.88.0.0/16", "10.92.0.0/16"]},
            ],
        }
    )
    assert settings.warnings == ()
    assert settings.jump_host_for("lab-sw", "10.88.1.1") is None
    assert settings.jump_host_for("sw1", "10.88.1.1", "wa", ("legacy",)) == "jh"
    assert settings.jump_host_for("sw1", "10.88.1.1", "wa", ("core",)) == "privx"  # tag differs
    assert settings.jump_host_for("sw1", "10.92.0.5") == "privx"
    assert settings.jump_host_for("sw1", "10.80.1.201") is None  # no rule matches
    assert settings.jump_host_for("sw1", "fd00::1") is None  # other IP version


def test_device_specific_route_wins():
    settings = load_settings(
        {
            "SSH_JUMP_HOSTS": {"privx": PRIVX, "jh": JUMP},
            "SSH_ROUTES": [{"VIA": "privx"}],  # catch-all
            "DEVICE_SPECIFIC_CONF": {"a": {"SSH_ROUTE": "jh"}, "b": {"SSH_ROUTE": "direct"}},
        }
    )
    assert settings.jump_host_for("a", "10.0.0.1") == "jh"
    assert settings.jump_host_for("b", "10.0.0.2") is None
    assert settings.jump_host_for("c", "10.0.0.3") == "privx"


def test_chains_are_in_connection_order():
    settings = load_settings(
        {
            "SSH_JUMP_HOSTS": {
                "dmz": {"HOST": "dmz.example.com", "KNOWN_HOSTS_FILE": "/k"},
                "jh": {**JUMP, "VIA": "dmz"},
                "privx": {**PRIVX, "VIA": "jh"},
            },
            "SSH_ROUTES": [{"VIA": "privx"}],
        }
    )
    route = routing.route_for(settings, device())
    assert [hop.name for hop in route.hops] == ["dmz", "jh", "privx"]
    assert route.first_hop == ("dmz.example.com", 22)
    assert route.bastion.name == "privx"
    assert [hop.name for hop in route.proxy_hops] == ["dmz", "jh"]


def test_broken_settings_are_dropped_with_warnings():
    settings = load_settings(
        {
            "SSH_JUMP_HOSTS": {
                "nohost": {"USERNAME": "x"},
                "loop-a": {"HOST": "a", "VIA": "loop-b", "KNOWN_HOSTS_FILE": "/k"},
                "loop-b": {"HOST": "b", "VIA": "loop-a", "KNOWN_HOSTS_FILE": "/k"},
                "privx": PRIVX,
                "behind-bastion": {"HOST": "c", "VIA": "privx", "KNOWN_HOSTS_FILE": "/k"},
                "bad-template": {**PRIVX, "LOGIN_TEMPLATE": "{target_usr}@{target_host}"},
                "direct": JUMP,
                "typo": {**JUMP, "HOTS": "x"},
            },
            "SSH_ROUTES": [
                {"VIA": "loop-a"},
                {"VIA": "privx", "PREFIXES": ["not-a-prefix"]},
                {"VIA": "privx", "SITE": ["wa"]},
            ],
            "DEVICE_SPECIFIC_CONF": {"sw9": {"SSH_ROUTE": "nope"}},
        }
    )
    text = "\n".join(settings.warnings)
    assert "['nohost']: HOST is empty" in text
    assert "VIA chain loops: loop-a -> loop-b -> loop-a" in text
    assert "VIA 'privx' is a bastion" in text
    assert "['bad-template'].LOGIN_TEMPLATE" in text
    assert "'direct' is reserved" in text
    assert "SSH_JUMP_HOSTS['typo'].HOTS" in text
    assert "SSH_ROUTES[0]: VIA 'loop-a' is not a usable jump host" in text
    assert "SSH_ROUTES[1]" in text and "not-a-prefix" in text
    assert "SSH_ROUTES[2].SITE" in text
    assert "DEVICE_SPECIFIC_CONF['sw9'].SSH_ROUTE 'nope'" in text
    assert set(settings.jump_hosts) == {"privx", "typo"}
    assert settings.jump_host_for("sw9", "10.0.0.1") == "privx"  # rule 2 (unknown key ignored)


def test_routes_and_jump_hosts_from_the_environment():
    env = {
        "CO_SSH_JUMP_HOSTS": '{"jh": {"HOST": "10.1.0.5", "KNOWN_HOSTS_FILE": "/k"}}',
        "CO_SSH_ROUTES": '[{"VIA": "jh", "PREFIXES": "10.88.0.0/16, 10.92.0.0/16"}]',
    }
    settings = load_settings({}, env)
    assert settings.warnings == ()
    assert settings.jump_host_for("sw1", "10.92.1.1") == "jh"


def test_routes_must_be_a_list_of_dicts():
    settings = load_settings({"SSH_ROUTES": ["privx"]})
    assert settings.routes == ()
    assert any("expected a list of dicts" in w for w in settings.warnings)


@pytest.mark.parametrize(
    ("version_text", "expected"),
    [
        ("OpenSSH_9.6p1 Ubuntu-3ubuntu13.5, OpenSSL 3.0.13", (9, 6, 1)),
        ("OpenSSH_10.0p2 Debian-5, OpenSSL 3.5.0", (10, 0, 2)),
        ("OpenSSH_10.2, LibreSSL 3.3.6", (10, 2, 0)),
        ("something else", None),
    ],
)
def test_parse_openssh_version(version_text, expected):
    assert routing._parse_openssh_version(version_text) == expected


@pytest.mark.parametrize(
    ("escape", "version", "expected"),
    [
        ("auto", (9, 6, 1), "privx%10.88.1.201%svc-netbox"),
        ("auto", (10, 0, 1), "privx%10.88.1.201%svc-netbox"),
        ("auto", (10, 0, 2), "privx%%10.88.1.201%%svc-netbox"),
        ("yes", (9, 6, 1), "privx%%10.88.1.201%%svc-netbox"),
        ("no", (10, 2, 0), "privx%10.88.1.201%svc-netbox"),
    ],
)
def test_privx_login_and_percent_escaping(escape, version, expected):
    settings = load_settings({"SSH_JUMP_HOSTS": {"privx": {**PRIVX, "ESCAPE_PERCENT": escape}}})
    bastion = settings.jump_hosts["privx"]
    assert routing.bastion_login(bastion, device(), ssh_version=version) == expected


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        # CyberArk PSM for SSH
        ("{jump_user}@{target_user}@{target_host}", "svc-netbox@admin@10.88.1.201"),
        # PrivX with an Extender and an explicit port
        ("{target_user}%ext-wa%{target_host}%{target_port}%{jump_user}", None),
        ("{device}", "sw1"),
    ],
)
def test_other_login_templates(template, expected):
    jump = {**PRIVX, "LOGIN_TEMPLATE": template, "TARGET_USERNAME": "", "ESCAPE_PERCENT": "no"}
    bastion = load_settings({"SSH_JUMP_HOSTS": {"b": jump}}).jump_hosts["b"]
    login = routing.bastion_login(bastion, device(port=2200))
    assert login == (expected or "admin%ext-wa%10.88.1.201%2200%svc-netbox")


def test_ssh_config_for_a_chain_ending_in_a_bastion():
    settings = load_settings(
        {
            "SSH_JUMP_HOSTS": {
                "dmz": {"HOST": "dmz.example.com", "PORT": 2022, "PRIVATE_KEY_PATH": "/keys/dmz"},
                "privx": {**PRIVX, "VIA": "dmz"},
            },
            "SSH_ROUTES": [{"VIA": "privx"}],
        }
    )
    route = routing.route_for(settings, device())
    text = routing.ssh_config_text(route, "privx.example.com", include="/etc/co/ssh_config")
    assert text.splitlines()[1:] == [
        "Host config-officer-jump-dmz",
        "    HostName dmz.example.com",
        "    Port 2022",
        "    IdentityFile /keys/dmz",
        "    IdentitiesOnly yes",
        "    UserKnownHostsFile /dev/null",
        "    StrictHostKeyChecking no",
        "    BatchMode yes",
        "Host privx.example.com",
        "    ProxyJump config-officer-jump-dmz",
        "Host *",
        "    Include /etc/co/ssh_config",
    ]


def test_ssh_config_file_only_when_there_are_proxy_hops(tmp_path, monkeypatch):
    monkeypatch.setattr(routing.tempfile, "gettempdir", lambda: str(tmp_path))
    settings = load_settings(
        {"SSH_JUMP_HOSTS": {"privx": PRIVX, "jh": JUMP}, "SSH_ROUTES": [{"VIA": "privx"}]}
    )
    route = routing.route_for(settings, device())
    assert routing.ssh_config_file(route, "privx.example.com") is None  # bastion only
    route = routing.Route(settings.jump_chain("jh"))
    first = routing.ssh_config_file(route, "10.88.1.201")
    second = routing.ssh_config_file(route, "10.88.1.201")
    assert first == second
    assert "ProxyJump config-officer-jump-jh" in Path(first).read_text()
    assert len(list((tmp_path / "config_officer_ssh").iterdir())) == 1
