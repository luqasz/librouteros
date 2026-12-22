"""Test connecting through a socket provided by an external relay process.

The parent opens a socketpair, spawns a relay program with one end attached to
its stdio, and hands the other end to connect()/async_connect() as ``sock``.

Relays:
* ``nc``: plain TCP proxy. ``-N`` (OpenBSD) or ``-c`` (GNU) closes the TCP
  connection once stdin reaches EOF.
* ``ssh -W host:port localhost``: direct-tcpip forwarding through the local
  ssh daemon. Requires passwordless (key) access to localhost.
"""

import shutil
import socket
import ssl
import subprocess
from collections.abc import Callable
from functools import lru_cache

import pytest

from librouteros import async_connect, connect

RelayCommand = Callable[[str, int], list[str]]


def _tls_context() -> ssl.SSLContext:
    """Accept the self-signed certificate provisioned on the device."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _nc_close_flag() -> tuple[str, str]:
    """Return (nc path, close-connection-on-EOF flag) supported by installed nc."""
    nc = shutil.which("nc")
    if nc is None:
        pytest.skip("nc not found")
    help_text = subprocess.run([nc, "-h"], check=False, capture_output=True, text=True).stdout
    if "-N" in help_text:
        return nc, "-N"  # OpenBSD netcat
    if "-c" in help_text:
        return nc, "-c"  # GNU netcat
    pytest.skip("nc lacks -N/-c: requires OpenBSD or GNU netcat")


@lru_cache
def _ssh_ready() -> bool:
    """Check sshd on localhost accepts key-based logins in batch mode."""
    ssh = shutil.which("ssh")
    if ssh is None:
        return False
    base = [
        ssh,
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ConnectTimeout=5",
    ]
    try:
        result = subprocess.run(
            [*base, "localhost", "true"],
            check=False,
            capture_output=True,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        return False
    if result.returncode != 0:
        return False
    # Login is not enough: the relay also needs direct-tcpip forwarding.
    try:
        forward = subprocess.run(
            [*base, "-W", "localhost:22", "localhost"],
            check=False,
            capture_output=True,
            timeout=15,
            input=b"",
        )
    except subprocess.TimeoutExpired:
        return False
    return forward.returncode == 0


@pytest.fixture(params=("nc", "ssh"))
def relay_command(request) -> RelayCommand:
    """Return a callable building the relay argv for the given host and port."""
    if request.param == "nc":
        nc, flag = _nc_close_flag()
        return lambda host, port: [nc, flag, host, str(port)]
    if not _ssh_ready():
        pytest.skip("ssh to localhost with key auth is required")
    ssh = shutil.which("ssh")
    assert ssh is not None
    return lambda host, port: [
        ssh,
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-W",
        f"{host}:{port}",
        "localhost",
    ]


def _open_relay(command: RelayCommand, host: str, port: int):
    """Spawn the relay with one socketpair end as stdio, return the other end."""
    parent, child = socket.socketpair()
    proc = subprocess.Popen(command(host, port), stdin=child, stdout=child, stderr=subprocess.PIPE)
    child.close()
    return parent, proc


def _close_relay(sock: socket.socket, proc: subprocess.Popen) -> None:
    sock.close()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.terminate()


def _add_relay_output(proc: subprocess.Popen, error: BaseException) -> None:
    """Attach the relay's stderr to the exception for diagnosis."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    stderr = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
    if stderr:
        error.add_note(f"relay stderr:\n{stderr}")


def test_connect_with_sock_relay(routeros_vm, relay_command):
    params = routeros_vm("sync")
    sock, proc = _open_relay(relay_command, params["host"], params["port"])
    api = None
    try:
        api = connect(
            host=params["host"],
            username=params["username"],
            password=params["password"],
            login_method=params["login_method"],
            timeout=params["timeout"],
            sock=sock,
        )
        resource = next(iter(api("/system/resource/print")))
        assert "version" in resource
        assert proc.poll() is None  # relay was alive during the query
    except Exception as error:
        _add_relay_output(proc, error)
        raise
    finally:
        if api is not None:
            api.close()
        _close_relay(sock, proc)


@pytest.mark.asyncio
async def test_async_connect_with_sock_relay(routeros_vm, relay_command):
    params = routeros_vm("async")
    sock, proc = _open_relay(relay_command, params["host"], params["port"])
    api = None
    try:
        api = await async_connect(
            host=params["host"],
            username=params["username"],
            password=params["password"],
            login_method=params["login_method"],
            timeout=params["timeout"],
            sock=sock,
        )
        resource = await anext(api("/system/resource/print"))
        assert "version" in resource
        assert proc.poll() is None  # relay was alive during the query
    except Exception as error:
        _add_relay_output(proc, error)
        raise
    finally:
        if api is not None:
            await api.close()
        _close_relay(sock, proc)


@pytest.mark.requires_ros(7)
def test_connect_with_sock_relay_tls(routeros_vm, relay_command, routeros_ssl_port, routeros_api_ssl_certificate):
    """TLS negotiated end-to-end through a relay-provided socket."""
    params = routeros_vm("sync")
    sock, proc = _open_relay(relay_command, params["host"], routeros_ssl_port)
    api = None
    try:
        api = connect(
            host=params["host"],
            username=params["username"],
            password=params["password"],
            login_method=params["login_method"],
            timeout=params["timeout"],
            ssl_wrapper=_tls_context().wrap_socket,
            sock=sock,
        )
        resource = next(iter(api("/system/resource/print")))
        assert "version" in resource
        assert proc.poll() is None  # relay was alive during the query
    except Exception as error:
        _add_relay_output(proc, error)
        raise
    finally:
        if api is not None:
            api.close()
        _close_relay(sock, proc)


@pytest.mark.asyncio
@pytest.mark.requires_ros(7)
async def test_async_connect_with_sock_relay_tls(
    routeros_vm, relay_command, routeros_ssl_port, routeros_api_ssl_certificate
):
    params = routeros_vm("async")
    sock, proc = _open_relay(relay_command, params["host"], routeros_ssl_port)
    api = None
    try:
        api = await async_connect(
            host=params["host"],
            username=params["username"],
            password=params["password"],
            login_method=params["login_method"],
            timeout=params["timeout"],
            ssl_wrapper=_tls_context(),
            sock=sock,
        )
        resource = await anext(api("/system/resource/print"))
        assert "version" in resource
        assert proc.poll() is None  # relay was alive during the query
    except Exception as error:
        _add_relay_output(proc, error)
        raise
    finally:
        if api is not None:
            await api.close()
        _close_relay(sock, proc)
