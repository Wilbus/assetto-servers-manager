"""DockerController pieces that need no daemon: the log cap a container is made
with, why a container must be recreated, and reading its start time."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from docker.errors import APIError
from requests.exceptions import ReadTimeout

from app.docker_ctl import (
    MODS_BIND,
    DockerController,
    DockerError,
    _parse_docker_time,
    log_config,
)
from app.instances import Instance
from fakes import StubDockerClient


def instance(log_max_mb: int = 250) -> Instance:
    return Instance(id="x", name="x", created="", log_max_mb=log_max_mb)


def json_file(max_size: str, max_file: str = "5", **extra: str) -> dict:
    return {"Type": "json-file",
            "Config": {"max-size": max_size, "max-file": max_file, **extra}}


PORTS = {"9700/tcp": 9700, "9700/udp": 9700, "8081/tcp": 8081}
SERVER = {"TcpPort": 9700, "UdpPort": 9700, "HttpPort": 8081}


def bindings(ports: dict[str, int]) -> dict:
    return {key: [{"HostIp": "", "HostPort": str(port)}]
            for key, port in ports.items()}


def container(logging: dict | None = None, *, network_mode: str = "acevo-servers",
              ports: dict[str, int] = PORTS,
              image: str = StubDockerClient.IMAGE, mods: bool = True,
              sudo: bool = False):
    """A container as inspect describes it. By default it matches instance()."""
    host_config = {"NetworkMode": network_mode,
                   "PortBindings": bindings(ports),
                   "LogConfig": json_file("50m") if logging is None else logging}
    return SimpleNamespace(attrs={
        "HostConfig": host_config, "Image": image,
        "Config": {"Env": [] if sudo else ["USER_SUDO=no"]},
        "Mounts": [{"Destination": MODS_BIND}] if mods else []})


def recreate_reason(settings, box, inst: Instance,
                    image_id: str | None = StubDockerClient.IMAGE) -> str | None:
    store = SimpleNamespace(load_config=lambda _instance: {"Server": SERVER})
    ctl = DockerController(settings, store)
    ctl._client = StubDockerClient(image_id=image_id)
    ctl.find = lambda _instance: box
    return ctl.needs_recreate(inst)


@pytest.mark.parametrize("mb, size", [(250, "50m"), (12, "3m"), (10, "2m"),
                                      (100_000, "20000m")])
def test_log_cap_is_split_across_five_files(mb: int, size: str) -> None:
    assert log_config(instance(mb)) == {"max-size": size, "max-file": "5"}


def test_a_matching_container_is_only_restarted(settings) -> None:
    assert recreate_reason(settings, container(), instance()) is None


def test_log_options_the_daemon_adds_are_no_reason_to_recreate(settings) -> None:
    # The daemon merges its own log-opts (daemon.json) into the container's.
    box = container(json_file("50m", compress="true", mode="non-blocking"))
    assert recreate_reason(settings, box, instance()) is None


@pytest.mark.parametrize("logging", [
    {"Type": "json-file", "Config": {}},     # every container made before the cap
    json_file("20m"),                        # the limit was changed
    json_file("50m", max_file="3"),
    {"Type": "local", "Config": {"max-size": "50m", "max-file": "5"}},
    {},
])
def test_a_different_log_cap_means_recreate(settings, logging) -> None:
    assert recreate_reason(settings, container(logging), instance()) == \
        "its log size limit changed"


def test_a_rebuilt_server_image_means_recreate(settings) -> None:
    # The launch flags are built inside the server image: a restart would keep
    # the container on the old one.
    box = container(image="sha256:before-the-rebuild")
    assert recreate_reason(settings, box, instance()) == "the server image was rebuilt"


def test_an_unknown_image_is_no_reason_to_recreate(settings) -> None:
    box = container(image="sha256:before-the-rebuild")
    assert recreate_reason(settings, box, instance(), image_id=None) is None


def test_each_reason_is_named(settings) -> None:
    assert recreate_reason(settings, container(mods=False), instance()) == \
        "it has no mods folder mounted"
    assert recreate_reason(settings, container(network_mode="host"), instance()) == \
        "it uses host networking"
    assert recreate_reason(settings, container(sudo=True), instance()) == \
        "it lets the game use sudo"
    assert recreate_reason(settings, container(network_mode="bridge"),
                           instance()) == "it is not on the isolated server network"
    old = container(ports={**PORTS, "9700/udp": 9701})
    assert recreate_reason(settings, old, instance()) == "its ports changed"


def test_no_container_needs_no_recreate(settings) -> None:
    assert recreate_reason(settings, None, instance()) is None


def test_containers_are_created_with_published_ports_and_the_log_cap(services, new_instance) -> None:
    inst = new_instance()
    inst.log_max_mb = 12
    client = StubDockerClient()
    controller = DockerController(services.settings, services.store)
    controller._client = client
    controller.create(inst)
    logging = client.created["log_config"]
    assert logging["Type"] == "json-file"
    assert logging["Config"] == {"max-size": "3m", "max-file": "5"}
    # Its own network stack, with the config's ports published one to one.
    assert "network_mode" not in client.created
    assert client.created["network"] == "acevo-servers"
    server = services.store.load_config(inst)["Server"]
    assert client.created["ports"] == {
        f"{server['TcpPort']}/tcp": server["TcpPort"],
        f"{server['UdpPort']}/udp": server["UdpPort"],
        f"{server['HttpPort']}/tcp": server["HttpPort"]}
    assert client.created["environment"] == [
        f"GAME_DIR={services.store.host_game_dir(inst)}", "USER_SUDO=no"]


def test_the_server_network_is_created_isolated_and_once(services,
                                                       new_instance) -> None:
    client = StubDockerClient()
    controller = DockerController(services.settings, services.store)
    controller._client = client
    controller.create(new_instance())
    controller.create(new_instance())
    network = client.network_attrs["acevo-servers"]
    assert network["Driver"] == "bridge"
    assert network["Options"] == {"com.docker.network.bridge.enable_icc": "false"}
    assert network["Labels"] == {"acevo.managed": "1"}


@pytest.mark.parametrize("attrs", [
    {"Driver": "bridge", "Options": {}},     # made by hand: containers can talk
    {"Driver": "bridge",
     "Options": {"com.docker.network.bridge.enable_icc": "true"}},
    {"Driver": "overlay",
     "Options": {"com.docker.network.bridge.enable_icc": "false"}},
])
def test_an_existing_network_that_is_not_isolated_is_refused(services, new_instance,
                                                             attrs) -> None:
    client = StubDockerClient(networks={"acevo-servers": attrs})
    controller = DockerController(services.settings, services.store)
    controller._client = client
    with pytest.raises(DockerError, match="docker network rm acevo-servers"):
        controller.create(new_instance())
    assert client.created == {}


@pytest.mark.parametrize("value, expected", [
    ("2026-12-12T08:02:35.382489864Z",
     datetime(2026, 12, 12, 8, 2, 35, 382489, tzinfo=timezone.utc)),
    ("2026-12-12T08:02:35Z", datetime(2026, 12, 12, 8, 2, 35, tzinfo=timezone.utc)),
    ("2026-12-12T09:02:35.5+01:00",
     datetime(2026, 12, 12, 8, 2, 35, 500000, tzinfo=timezone.utc)),
    ("0001-01-01T00:00:00Z", None),   # never started
    ("", None),
    (None, None),
    ("yesterday", None),
])
def test_docker_times_parse(value, expected) -> None:
    assert _parse_docker_time(value) == expected


def test_status_carries_the_start_time(settings) -> None:
    controller = DockerController(settings, store=None)
    box = SimpleNamespace(short_id="abc123", status="running", attrs={"State": {
        "Status": "running", "StartedAt": "2026-12-12T08:02:35.382489864Z"}})
    controller.find = lambda _instance: box
    assert controller.status(instance()).started_at == datetime(
        2026, 12, 12, 8, 2, 35, 382489, tzinfo=timezone.utc)


@pytest.mark.parametrize("action", ["stop", "remove"])
@pytest.mark.parametrize("error", [APIError("removal already in progress"),
                                   ReadTimeout("read timed out")])
def test_a_failed_recreate_is_a_docker_error(services, new_instance, action,
                                             error) -> None:
    """Not a raw exception, which would reach the user as a 500."""
    inst = new_instance()

    def fail(**_kwargs):
        raise error

    old = SimpleNamespace(status="running", stop=lambda **_: None,
                          remove=lambda **_: None)
    setattr(old, action, fail)
    controller = DockerController(services.settings, services.store)
    controller.find = lambda _instance: old
    with pytest.raises(DockerError, match=str(error)):
        controller.create(inst, recreate=True)
