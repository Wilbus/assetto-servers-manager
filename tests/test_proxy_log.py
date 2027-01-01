"""What strangers can get into an AC EVO server's log through the HTTP port's proxy."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

IMAGE = Path(__file__).parents[1] / "images/acevo-server"
START = b"[2027-01-01 04:00:00.000] [server] [info] Start Server x"


def logged(raw: bytes) -> list[bytes]:
    return subprocess.run(["sed", "-u", "-f", IMAGE / "proxy_log.sed"], input=raw,
                          env={**os.environ, "LC_ALL": "C"}, timeout=10, check=True,
                          capture_output=True).stdout.splitlines()


@pytest.mark.parametrize("raw", [
    b'a "GET /' + b"\\xFF" * 1020 + START + b'" 400\n',
    b"client sent invalid header line: \"" + b"a" * 4070 + START + b'" while\n',
    b"x\r" + START + b"\n", b"x\x1b[2J\x00" + START + b"\n", START + b"\n",
])
def test_every_line_is_labelled_short_and_printable(raw: bytes) -> None:
    [line] = logged(raw)
    assert line.startswith(b"[proxy] ")
    assert len(line) < 400      # a write of up to 4096 bytes is never split
    assert line.decode("ascii").isprintable()


def test_the_address_and_the_reason_are_kept_but_not_the_request() -> None:
    raw = (b"2027/01/01 04:13:46 [info] 170#170: *4 client sent invalid method while "
           b"reading client request line, client: 192.0.2.1, server: , request: \"HELLO\"\n")
    assert logged(raw) == [
        b"[proxy] 2027/01/01 04:13:46 [info] 170#170: *4 client sent invalid method "
        b"while reading client request line, client: 192.0.2.1"]


def test_nginx_is_not_told_to_log_what_a_client_sent() -> None:
    conf = (IMAGE / "status_proxy.conf").read_text()
    [log_format] = [line for line in conf.splitlines() if "log_format" in line]
    assert log_format.split(maxsplit=2)[2] == "'$remote_addr $status';"
