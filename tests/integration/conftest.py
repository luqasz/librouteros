import socket
import ssl
import time
from os import (
    devnull,
)
from pathlib import Path
from random import randint
from subprocess import PIPE, Popen, check_call
from tempfile import NamedTemporaryFile

import pytest
import pytest_asyncio
import stamina

from librouteros import async_connect, connect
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


def setup_qemu_disk(version):
    """Create a temporary disk image backed by original one."""
    img = NamedTemporaryFile()  # noqa: SIM115
    # Path to backing image must be absolute or relative to new image
    backing_img = Path().joinpath(f"images/routeros_{version}.qcow2").absolute()
    cmd = [
        "qemu-img",
        "create",
        "-f",
        "qcow2",
        "-F",
        "qcow2",
        "-b",
        str(backing_img),
        img.name,
    ]
    check_call(cmd, stdout=DEV_NULL)
    return img


def setup_qemu_vm(disk_image):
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
        disk_image.name,
        "-net",
        f"user,hostfwd=tcp::{port}-:8728,hostfwd=tcp::{ssl_port}-:8729",
        "-net",
        "nic,model=virtio",
        "-cpu",
        "max",
        "-accel",
        "kvm",
    ]
    proc = Popen(cmd, stdout=DEV_NULL, stderr=PIPE, close_fds=True)
    if proc.poll() is not None and proc.poll() != 0:
        raise pytest.fail(f"Failed to execute qemu {proc.stderr}")
    return port, ssl_port, proc


@pytest.fixture(params=ROUTEROS_VMS.keys())
def routeros_vm(request):
    """
    Setup routeros VM and return connect() arguments callable.
    """
    version = request.param
    host = "localhost"
    image = setup_qemu_disk(version)
    port, ssl_port, proc = setup_qemu_vm(image)
    request.addfinalizer(proc.kill)
    request.addfinalizer(image.close)  # noqa PT021
    for attempt in stamina.retry_context(
        on=(socket.error, socket.timeout),
        wait_initial=1,
        timeout=90,
    ):
        with attempt:
            sock = socket.create_connection((host, port), 1, ("", 0))
            sock.close()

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
