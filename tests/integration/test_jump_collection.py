"""Collection sessions routed through jump hosts and bastions (SSH_JUMP_HOSTS / SSH_ROUTES)."""

from pathlib import Path

import pytest

from config_officer.collection import connection, routing
from config_officer.collection.targets import DeviceTarget, build_target
from config_officer.configuration import load_settings

JUMP_HOSTS = {
    "jh": {"HOST": "10.1.0.5", "USERNAME": "jump", "KNOWN_HOSTS_FILE": "/keys/known_hosts"},
    "privx": {
        "HOST": "privx.example.com",
        "PORT": 2222,
        "USERNAME": "svc-netbox",
        "PRIVATE_KEY_PATH": "/keys/privx",
        "KNOWN_HOSTS_FILE": "/keys/known_hosts",
        "LOGIN_TEMPLATE": "{target_user}%{target_host}%{jump_user}",
        "TARGET_USERNAME": "privx",
        "ESCAPE_PERCENT": "no",
    },
}


def target(name="sw1", host="10.0.0.1", site="", tags=()):
    return DeviceTarget(
        device_id=1,
        name=name,
        host=host,
        driver="iosxe",
        port=22,
        username="admin",
        password="device-secret",
        site=site,
        tags=tags,
    )


def settings_with(*routes, **extra):
    return load_settings(
        {"SSH_JUMP_HOSTS": JUMP_HOSTS, "SSH_ROUTES": list(routes), "TELNET_FALLBACK": True, **extra}
    )


def test_bastion_route_checks_the_bastion_and_never_uses_telnet(fake_network):
    settings = settings_with({"VIA": "privx"})
    output = connection.collect_output(target(), settings)
    assert fake_network.checked == [("privx.example.com", 2222)]
    assert [hop.name for hop in fake_network.routes[0].hops] == ["privx"]
    assert output.attempts == ["ssh 10.0.0.1:22 via privx (privx.example.com:2222): OK"]

    fake_network.checked.clear()
    fake_network.unreachable.add("privx.example.com")
    with pytest.raises(connection.CollectionError) as excinfo:
        connection.collect_output(target(), settings)
    assert fake_network.checked == [("privx.example.com", 2222)]
    assert "telnet" not in excinfo.value.message


def test_route_is_picked_by_site_and_tag(fake_network):
    settings = settings_with({"VIA": "jh", "SITES": ["wa"]}, {"VIA": "privx", "TAGS": ["core"]})
    connection.collect_output(target(site="wa"), settings)
    connection.collect_output(target(tags=("core",)), settings)
    connection.collect_output(target(), settings)
    assert fake_network.checked == [("10.1.0.5", 22), ("privx.example.com", 2222), ("10.0.0.1", 22)]
    assert fake_network.routes[2] is None


@pytest.mark.django_db
def test_build_target_carries_site_and_tags(make_device):
    from extras.models import Tag

    device = make_device("sw1", ip="10.0.0.1/24")
    device.tags.add(Tag.objects.create(name="Core", slug="core"))
    built, _ = build_target(device, load_settings({}))
    assert built.site == device.site.slug
    assert built.tags == ("core",)


@pytest.fixture
def captured(monkeypatch, tmp_path):
    kwargs = {}

    class FakeDriver:
        def __init__(self, **values):
            kwargs.update(values)

        def open(self):
            pass

    from scrapli.driver import core

    monkeypatch.setattr(core, "IOSXEDriver", FakeDriver)
    monkeypatch.setattr(routing.tempfile, "gettempdir", lambda: str(tmp_path))
    return kwargs


def test_bastion_session_sends_no_device_password(captured):
    settings = settings_with({"VIA": "privx"})
    route = routing.route_for(settings, target())
    connection.open_connection(target(), "ssh", 22, settings, route=route)
    assert captured["host"] == "privx.example.com"
    assert captured["port"] == 2222
    assert captured["auth_username"] == "privx%10.0.0.1%svc-netbox"
    assert captured["auth_password"] == ""
    assert captured["auth_private_key"] == "/keys/privx"
    assert captured["auth_strict_key"] is True
    assert captured["ssh_known_hosts_file"] == "/keys/known_hosts"
    assert "ssh_config_file" not in captured  # no proxy hops


def test_jump_host_session_logs_in_to_the_device(captured):
    settings = settings_with({"VIA": "jh"})
    route = routing.route_for(settings, target())
    connection.open_connection(target(), "ssh", 22, settings, route=route)
    assert (captured["host"], captured["port"]) == ("10.0.0.1", 22)
    assert captured["auth_username"] == "admin"
    assert captured["auth_password"] == "device-secret"
    config = Path(captured["ssh_config_file"]).read_text()
    assert "Host 10.0.0.1\n    ProxyJump config-officer-jump-jh" in config
