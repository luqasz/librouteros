import atexit
import shutil
import socket
import ssl
import tempfile
import time
from os import (
    devnull,
)
from pathlib import Path
from random import randint
from subprocess import PIPE, Popen, TimeoutExpired, check_call
from tempfile import NamedTemporaryFile

import pytest
import pytest_asyncio
import stamina

from librouteros import async_connect, connect
from librouteros.exceptions import ConnectionClosed, TrapError
from librouteros.login import (
    async_plain,
    async_token,
    plain,
    token,
)

# Disable stamina WARNING  stamina:_logging.py:23 stamina.retry_scheduled
stamina.instrumentation.set_on_retry_hooks([])

DEV_NULL = open(devnull, "w")  # noqa: SIM115

# All routeros vms which can be launched.
ROUTEROS_VMS = {
    "6.33.3": {
        "sync": token,
        "async": async_token,
        "username": "admin",
        "password": "",
    },
    "7.18.2": {
        "sync": plain,
        "async": async_plain,
        "username": "admin",
        "password": "password",
    },
}

# Routeros vms which differ in login methods.
ROUTEROS_LOGIN_VMS = ("7.18.2", "6.33.3")

# Versions whose guest survives savevm/loadvm reliably. RouterOS 6.33.3
# occasionally wedges its API service on restored VMs, so it is booted
# fresh for every test instead of being restored from a snapshot.
SNAPSHOT_VERSIONS = ("7.18.2",)


def setup_qemu_vm(disk_image, load_snapshot=None, monitor=None):
    port = randint(49152, 65535)
    ssl_port = randint(49152, 65535)
    while ssl_port == port:
        ssl_port = randint(49152, 65535)
    cmd = [
        "qemu-system-x86_64",
        "-m",
        "64",
        "-display",
        "none",
        "-hda",
        disk_image,
        "-net",
        f"user,hostfwd=tcp::{port}-:8728,hostfwd=tcp::{ssl_port}-:8729",
        "-net",
        "nic,model=virtio",
        "-cpu",
        "max",
        "-accel",
        "kvm",
    ]
    if load_snapshot is not None:
        cmd += ["-loadvm", load_snapshot]
    if monitor is not None:
        cmd += ["-monitor", f"unix:{monitor},server,nowait"]
    proc = Popen(cmd, stdout=DEV_NULL, stderr=PIPE, close_fds=True)
    if proc.poll() is not None and proc.poll() != 0:
        raise pytest.fail(f"Failed to execute qemu {proc.stderr}")
    return port, ssl_port, proc


class QemuError(Exception):
    """Raised when the qemu process exits unexpectedly."""


def create_overlay(backing_img):
    """Create a temporary qcow2 image backed by another one."""
    img = NamedTemporaryFile()  # noqa: SIM115
    # Path to backing image must be absolute or relative to new image
    cmd = [
        "qemu-img",
        "create",
        "-f",
        "qcow2",
        "-F",
        "qcow2",
        "-b",
        str(Path(backing_img).absolute()),
        img.name,
    ]
    check_call(cmd, stdout=DEV_NULL)
    return img


def wait_for_api(port, timeout, proc=None):
    """Wait until the API port on localhost accepts connections."""
    for attempt in stamina.retry_context(
        on=(OSError, TimeoutError),
        wait_initial=1,
        timeout=timeout,
    ):
        with attempt:
            if proc is not None and proc.poll() is not None:
                stderr = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
                raise QemuError(f"qemu exited with code {proc.returncode}: {stderr}")
            sock = socket.create_connection(("localhost", port), 1, ("", 0))
            sock.close()


def api_probe(version, port, timeout, proc=None):
    """
    Wait until the API answers a real login and query.

    A bare TCP connect is not enough: a wedged API service can accept
    connections into the kernel backlog without ever responding.
    """
    params = ROUTEROS_VMS[version]
    for attempt in stamina.retry_context(
        on=(OSError, TimeoutError, ConnectionClosed, TrapError),
        wait_initial=1,
        timeout=timeout,
    ):
        with attempt:
            if proc is not None and proc.poll() is not None:
                stderr = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
                raise QemuError(f"qemu exited with code {proc.returncode}: {stderr}")
            api = connect(
                host="localhost",
                port=port,
                username=params["username"],
                password=params["password"],
                login_method=params["sync"],
                timeout=5,
            )
            try:
                next(iter(api("/system/resource/print")))
            finally:
                api.close()


def start_vm_with_retries(version, disk_image, *, load_snapshot=None, monitor=None, timeout=120, attempts=2):
    """
    Start a VM and wait until its API is ready, retrying on failures.

    Snapshot versions are checked with a real login, as a wedged API
    service can accept connections into the kernel backlog without ever
    responding. Freshly booted versions only get a connect probe.

    qemu exits as soon as a hostfwd port is already in use, so port
    collisions among parallel workers are retried with fresh ports.
    """
    login_probe = version in SNAPSHOT_VERSIONS
    last_error = None
    for _ in range(attempts):
        port, ssl_port, proc = setup_qemu_vm(disk_image, load_snapshot=load_snapshot, monitor=monitor)
        try:
            if login_probe:
                api_probe(version, port, timeout=timeout, proc=proc)
            else:
                wait_for_api(port, timeout=timeout, proc=proc)
            if proc.poll() is not None:  # qemu died just after the probe succeeded
                stderr = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
                raise QemuError(f"qemu exited with code {proc.returncode}: {stderr}")
        except QemuError as error:
            last_error = error  # qemu died (e.g. port collision), retry
        except (OSError, TimeoutError, ConnectionClosed, TrapError) as error:
            last_error = error
            proc.kill()
            try:
                proc.wait(timeout=10)
            except TimeoutExpired:
                proc.kill()
        else:
            return port, ssl_port, proc
    raise last_error


def _read_until_prompt(sock):
    data = b""
    while b"(qemu)" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return data


def monitor_command(sock_path, command, wait=True):
    """Send an HMP command over QEMU's unix monitor socket."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(sock_path)
        _read_until_prompt(sock)  # greeting and first prompt
        sock.sendall(f"{command}\n".encode())
        if wait:
            _read_until_prompt(sock)  # command output and next prompt


# Snapshot overlays booted and saved once per version and worker.
_SNAPSHOT_DIRS = []
_SNAPSHOTS = {}
_SNAPSHOT_ERRORS = {}


def _cleanup_snapshots():
    for path in _SNAPSHOT_DIRS:
        shutil.rmtree(path, ignore_errors=True)


atexit.register(_cleanup_snapshots)


def get_snapshot(version):
    """
    Boot the VM once, save its ready-to-use state with QEMU savevm and
    return the overlay containing the snapshot. Subsequent calls reuse it.

    The overlay is copied for every test, as loadvm only searches the
    top-level image for snapshots, not the backing chain.

    A failed snapshot creation is cached too, so subsequent tests skip
    with the original error instead of repeating the expensive boot.
    """
    if version in _SNAPSHOTS:
        return _SNAPSHOTS[version]
    if version in _SNAPSHOT_ERRORS:
        pytest.skip(_SNAPSHOT_ERRORS[version])
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"librouteros-{version}-"))
    _SNAPSHOT_DIRS.append(tmp_dir)
    overlay = tmp_dir / "snapshot.qcow2"
    backing_img = Path().joinpath(f"images/routeros_{version}.qcow2")
    try:
        cmd = [
            "qemu-img",
            "create",
            "-f",
            "qcow2",
            "-F",
            "qcow2",
            "-b",
            str(backing_img.absolute()),
            str(overlay),
        ]
        check_call(cmd, stdout=DEV_NULL)
        monitor = str(tmp_dir / "monitor.sock")
        _port, _, proc = start_vm_with_retries(version, str(overlay), monitor=monitor, timeout=150)
        try:
            # Let the guest settle after boot before snapshotting.
            time.sleep(5)
            monitor_command(monitor, "savevm ready")
            monitor_command(monitor, "quit", wait=False)
            try:
                proc.wait(timeout=10)
            except TimeoutExpired:
                proc.kill()
        finally:
            if proc.poll() is None:
                proc.kill()
    except BaseException as error:
        _SNAPSHOT_ERRORS[version] = f"VM snapshot creation failed: {error}"
        raise
    _SNAPSHOTS[version] = overlay
    return overlay


@pytest.fixture(params=ROUTEROS_VMS.keys())
def routeros_vm(request):
    """
    Setup routeros VM and return connect() arguments callable.
    """
    version = request.param
    marker = request.node.get_closest_marker("requires_ros")
    if marker and int(version.split(".", 1)[0]) < marker.args[0]:
        pytest.skip(f"requires RouterOS {marker.args[0]}+, got {version}")
    host = "localhost"
    if version in SNAPSHOT_VERSIONS:
        # Restore the saved VM state instead of booting from scratch.
        image = NamedTemporaryFile()  # noqa: SIM115
        shutil.copyfile(get_snapshot(version), image.name)
        port, ssl_port, proc = start_vm_with_retries(version, image.name, load_snapshot="ready")
    else:
        # Boot a fresh VM for versions that do not restore reliably.
        image = create_overlay(f"images/routeros_{version}.qcow2")
        port, ssl_port, proc = start_vm_with_retries(version, image.name, timeout=150)
    request.addfinalizer(proc.kill)
    request.addfinalizer(image.close)  # noqa PT021

    def params(ltype):
        return {
            "host": host,
            "port": port,
            "login_method": ROUTEROS_VMS[version][ltype],
            "timeout": 90,
            "username": ROUTEROS_VMS[version]["username"],
            "password": ROUTEROS_VMS[version]["password"],
        }

    params.ssl_port = ssl_port

    return params


@pytest.fixture()
def routeros_api_sync(request, routeros_vm):
    try:
        api = connect(**routeros_vm("sync"))
    except ConnectionResetError as e:
        pytest.skip(f"Skipped due to {e}")
    return api


@pytest_asyncio.fixture()
async def routeros_api_async(request, routeros_vm):
    try:
        api = await async_connect(**routeros_vm("async"))
    except ConnectionResetError as e:
        pytest.skip(f"Skipped due to {e}")
    return api


def ssl_context() -> ssl.SSLContext:
    """Accept the self-signed certificate generated on the device."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


@pytest.fixture()
def routeros_api_ssl_certificate(routeros_api_sync):
    """
    Ensure the api-ssl service has a self-signed certificate assigned.

    TLS is only tested on RouterOS 7.x. RouterOS 6 is skipped for two
    reasons: it has no certificate templates, so a certificate cannot be
    provisioned through the API, and its TLS implementation predates
    TLS 1.2, which is the minimum protocol version modern Python defaults
    to.
    """
    api = routeros_api_sync
    version = str(next(iter(api("/system/resource/print")))["version"])
    if int(version.split(".", 1)[0]) < 7:
        pytest.skip("TLS tests require RouterOS 7 (no certificate templates, legacy TLS)")

    name = "librouteros-test"
    template_id = next(
        iter(
            api(
                "/certificate/add",
                name=name,
                **{"common-name": "localhost", "days-valid": 3650, "key-size": "2048"},
            )
        )
    )["ret"]
    tuple(api("/certificate/sign", **{".id": template_id}))
    for _ in range(120):
        if any(
            row.get("name") == name and row.get("invalid-after")
            for row in api("/certificate/print", **{".proplist": "name,invalid-after"})
        ):
            break
        time.sleep(0.5)
    else:
        pytest.fail("certificate was not signed")
    tuple(api("/ip/service/set", numbers="api-ssl", certificate=name))


@pytest.fixture()
def routeros_ssl_port(routeros_vm):
    """Host port forwarded to the VM's api-ssl service (8729)."""
    return routeros_vm.ssl_port


@pytest.fixture()
def routeros_api_ssl_sync(routeros_vm, routeros_ssl_port, routeros_api_ssl_certificate):
    params = routeros_vm("sync")
    return connect(
        host=params["host"],
        port=routeros_ssl_port,
        username=params["username"],
        password=params["password"],
        login_method=params["login_method"],
        timeout=params["timeout"],
        ssl_wrapper=ssl_context().wrap_socket,
    )


@pytest_asyncio.fixture()
async def routeros_api_ssl_async(routeros_vm, routeros_ssl_port, routeros_api_ssl_certificate):
    params = routeros_vm("async")
    return await async_connect(
        host=params["host"],
        port=routeros_ssl_port,
        username=params["username"],
        password=params["password"],
        login_method=params["login_method"],
        timeout=params["timeout"],
        ssl_wrapper=ssl_context(),
    )
