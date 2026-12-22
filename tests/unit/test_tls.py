"""Unit tests for TLS transport and connect paths against a local TLS server.

A self-signed certificate for CN=localhost (SAN DNS:localhost and
IP:127.0.0.1) is generated at session start with openssl. Tests are skipped
when openssl is unavailable.
"""

import asyncio
import shutil
import socket
import ssl
import subprocess
import threading
import time
from functools import partial
from pathlib import Path

import pytest

from librouteros import async_connect, async_create_transport, connect, create_transport
from librouteros.protocol import decode_length, determine_length, encode_sentence

BIND_ADDRESS = "0.0.0.0"  # noqa: S104 -- ephemeral test server; also reachable as 127.0.0.2


@pytest.fixture(scope="session")
def tls_certificates(tmp_path_factory) -> tuple[Path, Path]:
    """Generate a self-signed test certificate; skip if openssl is unavailable."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl is required to generate a test certificate")
    cert_dir = tmp_path_factory.mktemp("tls-certs")
    cert_path = cert_dir / "cert.pem"
    key_path = cert_dir / "key.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "36500",
            "-nodes",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return cert_path, key_path


@pytest.fixture(scope="module")
def server_ctx(tls_certificates):
    """TLS server context using the generated test certificate."""
    cert_path, key_path = tls_certificates
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert_path), str(key_path))
    return ctx


@pytest.fixture(scope="module")
def client_ctx(tls_certificates):
    """TLS client context trusting only the test certificate, with hostname checking."""
    cert_path, _ = tls_certificates
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(str(cert_path))
    return ctx


@pytest.fixture()
def tls_echo_server(server_ctx):
    """One-shot TLS echo server in a thread."""
    listener = socket.socket()
    listener.bind((BIND_ADDRESS, 0))
    listener.listen(1)
    errors = []

    def serve():
        try:
            conn, _ = listener.accept()
            with server_ctx.wrap_socket(conn, server_side=True) as tls:
                while True:
                    data = tls.recv(4096)
                    if not data:
                        return
                    tls.sendall(b"echo:" + data)
        except OSError:
            pass  # client may abort the handshake on purpose in negative tests
        except BaseException as e:  # noqa BLE001
            errors.append(e)
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield listener.getsockname()[1]
    thread.join(timeout=5)
    assert errors == []


@pytest.fixture()
async def tls_echo_server_async(server_ctx):
    """One-shot TLS echo server on asyncio streams."""

    async def handle(reader, writer):
        data = await reader.read(4096)
        writer.write(b"echo:" + data)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, BIND_ADDRESS, 0, ssl=server_ctx)
    yield server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()


@pytest.fixture()
def stalling_server():
    """Server accepting TCP but never performing a TLS handshake."""
    listener = socket.socket()
    listener.bind((BIND_ADDRESS, 0))
    listener.listen(1)
    stop = threading.Event()

    def serve():
        conn, _ = listener.accept()
        stop.wait(10)  # hold the connection open, never answer the ClientHello
        conn.close()
        listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield listener.getsockname()[1]
    stop.set()
    thread.join(timeout=5)


def _read_word(stream):
    """Read one API word (mirrors librouteros.protocol.ApiProtocol.readWord)."""
    byte = stream.read(1)
    if not byte:
        raise EOFError
    if byte == b"\x00":
        return ""
    byte += stream.read(determine_length(byte))
    return stream.read(decode_length(byte)).decode("ASCII", errors="strict")


def _read_sentence(stream):
    words = []
    while (word := _read_word(stream)) != "":
        words.append(word)
    if not words:
        raise EOFError
    return tuple(words)


def _reply_bytes(sentence):
    """Minimal RouterOS API server responses."""
    if sentence[0] == "/login":
        return [encode_sentence("!done", encoding="ASCII")]
    if sentence[0] == "/system/resource/print":
        return [
            encode_sentence("!re", "=version=7.0.0", encoding="ASCII"),
            encode_sentence("!done", encoding="ASCII"),
        ]
    return [encode_sentence("!done", encoding="ASCII")]


@pytest.fixture()
def tls_api_server(server_ctx):
    """One-shot fake RouterOS API server over TLS, in a thread."""
    listener = socket.socket()
    listener.bind((BIND_ADDRESS, 0))
    listener.listen(1)
    errors = []

    def serve():
        try:
            conn, _ = listener.accept()
            with server_ctx.wrap_socket(conn, server_side=True) as tls:
                while True:
                    try:
                        sentence = _read_sentence(tls)
                    except (EOFError, OSError):
                        return
                    for chunk in _reply_bytes(sentence):
                        tls.sendall(chunk)
        except OSError:
            pass  # client may abort the handshake on purpose in negative tests
        except BaseException as e:  # noqa BLE001
            errors.append(e)
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield listener.getsockname()[1]
    thread.join(timeout=5)
    assert errors == []


@pytest.fixture()
async def tls_api_server_async(server_ctx):
    """One-shot fake RouterOS API server over TLS, on asyncio streams."""

    async def read_word(reader):
        byte = await reader.read(1)
        if not byte:
            raise EOFError
        if byte == b"\x00":
            return ""
        byte += await reader.read(determine_length(byte))
        return (await reader.read(decode_length(byte))).decode("ASCII", errors="strict")

    async def read_sentence(reader):
        words = []
        while (word := await read_word(reader)) != "":
            words.append(word)
        if not words:
            raise EOFError
        return tuple(words)

    async def handle(reader, writer):
        while True:
            try:
                sentence = await read_sentence(reader)
            except (EOFError, OSError):
                return
            for chunk in _reply_bytes(sentence):
                writer.write(chunk)
            await writer.drain()

    server = await asyncio.start_server(handle, BIND_ADDRESS, 0, ssl=server_ctx)
    yield server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()


def test_create_transport_tls_roundtrip(client_ctx, tls_echo_server):
    transport = create_transport(
        host="127.0.0.1",
        port=tls_echo_server,
        saddr=None,
        timeout=5,
        ssl_wrapper=partial(client_ctx.wrap_socket, server_hostname="127.0.0.1"),
    )
    try:
        transport.sock.sendall(b"ping")
        assert transport.sock.recv(100) == b"echo:ping"
    finally:
        transport.close()


def test_create_transport_tls_hostname_mismatch_fails(client_ctx, tls_echo_server):
    with pytest.raises(ssl.SSLCertVerificationError):
        create_transport(
            host="127.0.0.1",
            port=tls_echo_server,
            saddr=None,
            timeout=5,
            ssl_wrapper=partial(client_ctx.wrap_socket, server_hostname="127.0.0.2"),
        )


def test_create_transport_tls_handshake_timeout(client_ctx, stalling_server):
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        create_transport(
            host="127.0.0.1",
            port=stalling_server,
            saddr=None,
            timeout=1,
            ssl_wrapper=partial(client_ctx.wrap_socket, server_hostname="127.0.0.1"),
        )
    assert time.monotonic() - start < 5


@pytest.mark.asyncio
async def test_async_create_transport_tls_roundtrip(client_ctx, tls_echo_server_async):
    transport = await async_create_transport(
        host="127.0.0.1",
        port=tls_echo_server_async,
        saddr=None,
        timeout=5,
        ssl_wrapper=client_ctx,
    )
    try:
        transport.writer.write(b"ping")
        await transport.writer.drain()
        assert await transport.reader.read(100) == b"echo:ping"
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_async_create_transport_tls_hostname_mismatch_fails(client_ctx, tls_echo_server_async):
    with pytest.raises(ssl.SSLCertVerificationError):
        await async_create_transport(
            host="127.0.0.2",
            port=tls_echo_server_async,
            saddr=None,
            timeout=5,
            ssl_wrapper=client_ctx,
        )


@pytest.mark.asyncio
async def test_async_create_transport_tls_handshake_timeout(client_ctx, stalling_server):
    start = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await async_create_transport(
            host="127.0.0.1",
            port=stalling_server,
            saddr=None,
            timeout=1,
            ssl_wrapper=client_ctx,
        )
    assert time.monotonic() - start < 5


def test_connect_tls_login_and_query(client_ctx, tls_api_server):
    api = connect(
        host="127.0.0.1",
        port=tls_api_server,
        username="admin",
        password="secret",  # noqa: S106
        timeout=5,
        ssl_wrapper=partial(client_ctx.wrap_socket, server_hostname="127.0.0.1"),
    )
    try:
        resource = next(iter(api("/system/resource/print")))
        assert resource["version"] == "7.0.0"
    finally:
        api.close()


@pytest.mark.asyncio
async def test_async_connect_tls_login_and_query(client_ctx, tls_api_server_async):
    api = await async_connect(
        host="127.0.0.1",
        port=tls_api_server_async,
        username="admin",
        password="secret",  # noqa: S106
        timeout=5,
        ssl_wrapper=client_ctx,
    )
    try:
        resource = await anext(api("/system/resource/print"))
        assert resource["version"] == "7.0.0"
    finally:
        await api.close()


def test_create_transport_tls_roundtrip_with_sock(client_ctx, tls_echo_server):
    sock = socket.create_connection(("127.0.0.1", tls_echo_server), timeout=5)
    transport = create_transport(
        host="127.0.0.1",
        port=tls_echo_server,
        saddr=None,
        timeout=5,
        ssl_wrapper=partial(client_ctx.wrap_socket, server_hostname="127.0.0.1"),
        sock=sock,
    )
    try:
        transport.sock.sendall(b"ping")
        assert transport.sock.recv(100) == b"echo:ping"
    finally:
        transport.close()


def test_create_transport_tls_hostname_mismatch_with_sock(client_ctx, tls_echo_server):
    sock = socket.create_connection(("127.0.0.1", tls_echo_server), timeout=5)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            create_transport(
                host="127.0.0.1",
                port=tls_echo_server,
                saddr=None,
                timeout=5,
                ssl_wrapper=partial(client_ctx.wrap_socket, server_hostname="127.0.0.2"),
                sock=sock,
            )
    finally:
        sock.close()


def test_create_transport_tls_handshake_timeout_with_sock(client_ctx, stalling_server):
    sock = socket.create_connection(("127.0.0.1", stalling_server), timeout=5)
    start = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            create_transport(
                host="127.0.0.1",
                port=stalling_server,
                saddr=None,
                timeout=1,
                ssl_wrapper=partial(client_ctx.wrap_socket, server_hostname="127.0.0.1"),
                sock=sock,
            )
        assert time.monotonic() - start < 5
    finally:
        sock.close()


@pytest.mark.asyncio
async def test_async_create_transport_tls_roundtrip_with_sock(client_ctx, tls_echo_server_async):
    sock = socket.create_connection(("127.0.0.1", tls_echo_server_async), timeout=5)
    transport = await async_create_transport(
        host="127.0.0.1",
        port=tls_echo_server_async,
        saddr=None,
        timeout=5,
        ssl_wrapper=client_ctx,
        sock=sock,
    )
    try:
        transport.writer.write(b"ping")
        await transport.writer.drain()
        assert await transport.reader.read(100) == b"echo:ping"
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_async_create_transport_tls_hostname_mismatch_with_sock(client_ctx, tls_echo_server_async):
    sock = socket.create_connection(("127.0.0.1", tls_echo_server_async), timeout=5)
    try:
        with pytest.raises(ssl.SSLCertVerificationError):
            await async_create_transport(
                host="127.0.0.2",  # forwarded as server_hostname; not in the certificate SAN
                port=tls_echo_server_async,
                saddr=None,
                timeout=5,
                ssl_wrapper=client_ctx,
                sock=sock,
            )
    finally:
        sock.close()


@pytest.mark.asyncio
async def test_async_create_transport_tls_handshake_timeout_with_sock(client_ctx, stalling_server):
    sock = socket.create_connection(("127.0.0.1", stalling_server), timeout=5)
    start = time.monotonic()
    try:
        with pytest.raises(asyncio.TimeoutError):
            await async_create_transport(
                host="127.0.0.1",
                port=stalling_server,
                saddr=None,
                timeout=1,
                ssl_wrapper=client_ctx,
                sock=sock,
            )
        assert time.monotonic() - start < 5
    finally:
        sock.close()


def test_connect_tls_with_sock_login_and_query(client_ctx, tls_api_server):
    sock = socket.create_connection(("127.0.0.1", tls_api_server), timeout=5)
    api = connect(
        host="127.0.0.1",
        port=tls_api_server,
        username="admin",
        password="secret",  # noqa: S106
        timeout=5,
        ssl_wrapper=partial(client_ctx.wrap_socket, server_hostname="127.0.0.1"),
        sock=sock,
    )
    try:
        resource = next(iter(api("/system/resource/print")))
        assert resource["version"] == "7.0.0"
    finally:
        api.close()


@pytest.mark.asyncio
async def test_async_connect_tls_with_sock_login_and_query(client_ctx, tls_api_server_async):
    sock = socket.create_connection(("127.0.0.1", tls_api_server_async), timeout=5)
    api = await async_connect(
        host="127.0.0.1",
        port=tls_api_server_async,
        username="admin",
        password="secret",  # noqa: S106
        timeout=5,
        ssl_wrapper=client_ctx,
        sock=sock,
    )
    try:
        resource = await anext(api("/system/resource/print"))
        assert resource["version"] == "7.0.0"
    finally:
        await api.close()
