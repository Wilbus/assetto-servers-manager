"""DockerController pieces that need no daemon: the log cap a container is made
with, why a container must be recreated, and reading its start time."""

from __future__ import annotations

import shlex
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from docker.errors import APIError
from docker.models.containers import ExecResult
from requests.exceptions import ReadTimeout

from app.docker_ctl import (
    DockerController,
    DockerError,
    _parse_docker_time,
    log_config,
)
from app.games.acevo import MODS_BIND, PROXY_PORT
from app.instances import Instance
from fakes import StubDockerClient


def instance(log_max_mb: int = 250) -> Instance:
    return Instance(id="x", name="x", created="", log_max_mb=log_max_mb)


def json_file(max_size: str, max_file: str = "5", **extra: str) -> dict:
    return {"Type": "json-file",
            "Config": {"max-size": max_size, "max-file": max_file, **extra}}


PORTS = {"9700/tcp": 9700, "9700/udp": 9700, f"{PROXY_PORT}/tcp": 8081}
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
    # Made before there was a proxy: the game's HTTP port is published as it is.
    bare = container(ports={"9700/tcp": 9700, "9700/udp": 9700, "8081/tcp": 8081})
    assert recreate_reason(settings, bare, instance()) == "its ports changed"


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
    # Its own network stack, with the config's ports published under their own
    # numbers, and the HTTP one leading to the proxy rather than the game.
    assert "network_mode" not in client.created
    assert client.created["network"] == "acevo-servers"
    server = services.store.load_config(inst)["Server"]
    assert client.created["ports"] == {
        f"{server['TcpPort']}/tcp": server["TcpPort"],
        f"{server['UdpPort']}/udp": server["UdpPort"],
        f"{PROXY_PORT}/tcp": server["HttpPort"]}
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


# -- announcing ------------------------------------------------------------------ #


def announcing(settings, *, exit_code: int = 0, stdout: bytes = b"",
               stderr: bytes = b"", exists: bool = True):
    """A controller whose container records what it was asked to exec.

    The result is docker-py's own ExecResult, so a test cannot pass against a
    stand-in that has drifted from the real one -- it has exit_code and output,
    and with demux output is the (stdout, stderr) pair.
    """
    calls: list = []

    def exec_run(command, **kwargs):
        calls.append((command, kwargs))
        return ExecResult(exit_code, (stdout, stderr))

    box = SimpleNamespace(exec_run=exec_run) if exists else None
    controller = DockerController(settings, store=None)
    controller.find = lambda _instance: box
    return controller, calls


def test_a_line_goes_into_the_container_log_through_the_entrypoints_pipe(settings) -> None:
    """The pipe the entrypoint reads the server's output through is the one place
    a line can be added to a running server's log from outside it."""
    controller, calls = announcing(settings)
    controller.announce(instance(), "Scheduled restart in 5 minutes.")

    (command, kwargs), = calls
    assert command[:3] == ["timeout", "10", "sh"]
    assert kwargs["demux"] is True
    # The pipe is checked for first: on a container from an older image there is
    # nothing there, and `>` would create an ordinary file and call it a success.
    assert command[4] == ("[ -p /tmp/acevo-server-output ] || exit 3; "
                          "printf '%s\\n' 'Scheduled restart in 5 minutes.' "
                          "> /tmp/acevo-server-output")
    # Written as the user the pipe belongs to: the kernel will not let another
    # user write into /tmp's files, root included.
    assert kwargs["user"] == str(settings.server_uid)


def test_a_server_name_never_reaches_the_shell(settings) -> None:
    """A name is typed by a user. `Ann "Quick` must not break the command, and
    `$HOME` in one must not be expanded inside the server, so the name is not in
    the command at all: the failure that would mention it is raised here."""
    controller, calls = announcing(settings)
    controller.announce(Instance(id="x", name='Ann "Quick $HOME `id`',
                                 created=""), "hello")

    (command, _), = calls
    assert "Ann" not in " ".join(command)
    assert "$HOME" not in command[4] and "`" not in command[4]


def test_a_message_cannot_run_a_second_command(settings) -> None:
    line = "Back in 5 minutes; and again"
    controller, calls = announcing(settings)
    controller.announce(instance(), line)

    assert shlex.quote(line) in calls[0][0][4]
    assert f" {line} " not in calls[0][0][4]


def test_a_container_without_the_pipe_is_told_what_to_do(settings) -> None:
    controller, _ = announcing(settings, exit_code=3)
    with pytest.raises(DockerError,
                       match="Restart it to pick up the new server image"):
        controller.announce(instance(), "hello")


def test_a_container_that_is_silent_about_failing_still_says_something(settings) -> None:
    controller, _ = announcing(settings, exit_code=1, stderr=b"sh: not found")
    with pytest.raises(DockerError, match="sh: not found"):
        controller.announce(instance(), "hello")


def test_a_write_nobody_took_says_who_did_not(settings) -> None:
    """`timeout` exits 124 when nothing read the pipe, and says nothing itself:
    "(no output)" would leave an administrator guessing."""
    controller, _ = announcing(settings, exit_code=124)
    with pytest.raises(DockerError, match="nothing read its log for 10 seconds"):
        controller.announce(instance(), "hello")


def test_announcing_to_a_server_that_is_not_running_says_so(settings) -> None:
    controller, calls = announcing(settings, exists=False)
    with pytest.raises(DockerError, match="no container"):
        controller.announce(instance(), "hello")
    assert calls == []
