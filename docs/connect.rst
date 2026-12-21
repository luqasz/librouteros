Connect
=======

Unencrypted
-----------

.. code-block:: python

    from librouteros import connect, async_connect
    api = connect(
        username='admin',
        password='abc',
        host='some.address.com',
        )

    # For async version use async_connect
    api = await async_connect(
        username='admin',
        password='abc',
        host='some.address.com',
        )

Encrypted
---------

Before connecting, ``api-ssl`` service must be enabled.
For more information on how to generate certificates see
`MikroTik wiki <https://wiki.mikrotik.com/wiki/Manual:Create_Certificates>`_.
After that, create your default `SSLContext <https://docs.python.org/library/ssl.html#ssl.create_default_context>`_
and fine tune for your needs.

.. code-block:: python

    import ssl
    from librouteros import connect

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    api = connect(
        username='admin',
        password='abc',
        host='some.address.com',
        ssl_wrapper=ctx.wrap_socket,
        port=8729
        )

If you need to pass any other parameters like ``server_name``,
use `partial <https://docs.python.org/3/library/functools.html#functools.partial>`_.

.. code-block:: python

    from functools import partial
    ssl_wrapper=partial(
        ctx.wrap_socket,
        server_hostname='some.address.com',
        )

For async version, just pass `ssl.SSLContext` instance.

.. code-block:: python

    import ssl
    from librouteros import async_connect

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    api = async_connect(
        username='admin',
        password='abc',
        host='some.address.com',
        ssl_wrapper=ctx,
        port=8729
        )

Pre-connected socket
--------------------

Both ``connect`` and ``async_connect`` accept a ``sock`` parameter. When given,
the library uses this already-connected socket instead of opening a new
connection. The ``host``, ``port`` and ``saddr`` parameters are then ignored.

This is useful for connecting through proxies or tunnels, e.g. with
`ssh -W <https://man.openbsd.org/ssh#W>`_:

.. code-block:: python

    import socket
    from subprocess import Popen, DEVNULL

    from librouteros import connect

    # Create a tunnel: ssh's stdio is relayed to the router.
    parent, child = socket.socketpair()
    proc = Popen(
        ['ssh', '-o', 'BatchMode=yes', '-W', 'router.address.com:8728', 'bastion'],
        stdin=child,
        stdout=child,
        stderr=DEVNULL,
        )
    child.close()

    api = connect(
        username='admin',
        password='abc',
        host='router.address.com',
        sock=parent,
        )

For async version, use ``async_connect`` with the same ``sock`` parameter.

.. note::

    For sync connections, ``timeout`` is applied to the provided socket,
    including the TLS handshake when ``ssl_wrapper`` is used. For async
    connections, ``timeout`` covers the TLS handshake and all subsequent
    operations. The socket is set to non-blocking mode when passed to
    ``async_connect``.

    ``ssl_wrapper`` is still applied to a provided socket, so TLS can be
    negotiated end-to-end through a tunnel.

    The caller is responsible for terminating the relay process when the
    connection is no longer needed.

Auth methods
------------

Starting from routeros ``6.43``, token auth method was replaced by plain text.
By default library will use plain text method. You can force library to use token method:

.. code-block:: python

    from librouteros.login import plain, token

    # for post 6.42 (plain text password)
    method = plain
    # for pre 6.43 (with token)
    method = token
    api = connect(
        username='admin',
        password='abc',
        host='some.address.com',
        login_method=method,
        )

.. note::

    Library will not try auto login with different auth methods.

String encoding
---------------

By default, library uses ``ASCII`` encoding. It ignores any encode/decode errors. You can provide
different encoding with ``encoding`` param to both ``connect`` and ``async_connect`` functions.

.. code-block:: python

    api = connect(
        username='admin',
        password='abc',
        host='some.address.com',
        encoding='UTF-8',
        )
