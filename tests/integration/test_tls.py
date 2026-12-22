"""Integration tests for TLS (api-ssl) connections to RouterOS.

Only RouterOS 7.x is tested. RouterOS 6 is skipped because it has no
certificate templates (a certificate cannot be provisioned through the API)
and its TLS implementation predates TLS 1.2, which is the minimum protocol
version modern Python defaults to. See the ``routeros_api_ssl_certificate``
fixture in ``tests/integration/conftest.py``.
"""

import ssl
from functools import partial

import pytest

from librouteros import connect

# TLS is only tested on RouterOS 7.x: RouterOS 6 has no certificate templates
# and its TLS implementation predates TLS 1.2. Skip before the VM boots.
pytestmark = pytest.mark.requires_ros(7)


def test_connect_tls(routeros_api_ssl_sync):
    resource = next(iter(routeros_api_ssl_sync("/system/resource/print")))
    assert "version" in resource


@pytest.mark.asyncio
async def test_async_connect_tls(routeros_api_ssl_async):
    resource = await anext(routeros_api_ssl_async("/system/resource/print"))
    assert "version" in resource


def test_connect_tls_verification_fails(routeros_vm, routeros_ssl_port, routeros_api_ssl_certificate):
    """A strict context must reject the self-signed device certificate."""
    params = routeros_vm("sync")
    strict = ssl.create_default_context()  # system trust store only
    with pytest.raises(ssl.SSLCertVerificationError):
        connect(
            host=params["host"],
            port=routeros_ssl_port,
            username=params["username"],
            password=params["password"],
            login_method=params["login_method"],
            timeout=10,
            ssl_wrapper=partial(strict.wrap_socket, server_hostname=params["host"]),
        )
