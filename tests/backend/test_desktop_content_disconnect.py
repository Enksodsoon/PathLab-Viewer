import builtins
import gc
import io
import os
import socket
import threading
import time

import anyio
import uvicorn
from test_desktop_sync import _client, _pair, _ready_slide
from wsi_viewer.database import session_factory
from wsi_viewer.models import Slide
from wsi_viewer.storage import StorageLayout


def test_desktop_content_early_disconnect_closes_source_without_gc(tmp_path, monkeypatch):
    with _client(tmp_path) as client:
        token = _pair(client)
        slide = _ready_slide(client)
        target = StorageLayout(client.app.state.settings.data_root).for_slide(slide.id).original
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as output:
            for _ in range(8):
                output.write(b"x" * 1024 * 1024)
        with session_factory(client.app.state.settings)() as database:
            database.get(Slide, slide.id).source_bytes = target.stat().st_size
            database.commit()

        target_stat = target.stat()
        sources = []
        original_open_file = anyio.open_file

        async def observed_open_file(file, *args, **kwargs):
            # FileResponse can pass a path or an already-open file descriptor.
            opened = await original_open_file(file, *args, **kwargs)
            if os.path.samestat(os.fstat(opened.wrapped.fileno()), target_stat):
                sources.append(opened.wrapped)
            return opened

        monkeypatch.setattr(anyio, "open_file", observed_open_file)
        content_url = f"/api/v2/desktop/slides/{slide.id}/content"

        # Also catch a direct open that never reaches the async response wrapper.
        direct_opens = []

        def watch_open(opener):
            def observed(*args, **kwargs):
                file = args[0] if args else kwargs.get("file", kwargs.get("path"))
                if isinstance(file, (str, bytes, os.PathLike)) and os.fsdecode(file) == str(target):
                    direct_opens.append(opener)
                return opener(*args, **kwargs)

            return observed

        with monkeypatch.context() as controls:
            for module in (builtins, io, os):
                controls.setattr(module, "open", watch_open(module.open))
            for method in ("GET", "HEAD"):
                unauthorized = client.request(method, content_url)
                assert unauthorized.status_code == 401
                assert not direct_opens and not sources, f"Unauthorized {method} opened the source"
            headers_only = client.head(
                content_url,
                headers={"Authorization": f"Bearer {token['accessToken']}"},
            )
            assert headers_only.status_code == 200
            assert headers_only.headers.get("content-length") == str(target_stat.st_size)
            assert not direct_opens and not sources, "Authorized HEAD opened the source"

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        body_started = threading.Event()
        resume_body = threading.Event()
        body_resumed = threading.Event()

        async def gated_app(scope, receive, send):
            async def gated_send(message):
                await send(message)
                if (
                    message["type"] == "http.response.body"
                    and message.get("body")
                    and message.get("more_body")
                    and not body_started.is_set()
                ):
                    body_started.set()
                    if not resume_body.wait(3):
                        raise TimeoutError("Response body gate was not released")
                    body_resumed.set()

            await client.app(scope, receive, gated_send)

        server = uvicorn.Server(
            uvicorn.Config(
                gated_app,
                log_level="error",
                lifespan="off",
                http="h11",
            )
        )
        thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
        collection_enabled = gc.isenabled()
        connection = None
        gc.disable()
        try:
            thread.start()
            deadline = time.monotonic() + 3
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started, "Loopback server did not start"
            connection = socket.create_connection(("127.0.0.1", port), timeout=3)
            connection.settimeout(3)
            request = (
                f"GET /api/v2/desktop/slides/{slide.id}/content HTTP/1.1\r\n"
                f"Host: localhost\r\nAuthorization: Bearer {token['accessToken']}\r\n\r\n"
            )
            connection.sendall(request.encode())
            received = bytearray()
            body_start = None
            while body_start is None or len(received) == body_start:
                chunk = connection.recv(4096)
                assert chunk, "Connection closed before response body started"
                received.extend(chunk)
                header_end = received.find(b"\r\n\r\n")
                if header_end >= 0:
                    body_start = header_end + 4
            assert received[:body_start].startswith(b"HTTP/1.1 200")
            body_bytes = len(received) - body_start
            assert 0 < body_bytes < target_stat.st_size
            assert received[body_start:] == b"x" * body_bytes
            # The socket can receive bytes before send() returns to the ASGI wrapper.
            assert body_started.wait(3), "No partial ASGI body in flight"
            assert sources, "Actual source descriptor was never opened"
            assert all(not source.closed for source in sources), "Source closed before disconnect"
            assert all(os.path.samestat(os.fstat(s.fileno()), target_stat) for s in sources)
            connection.close()
            connection = None
            resume_body.set()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if sources and all(source.closed for source in sources):
                    break
                time.sleep(0.02)
            assert sources, "Actual source descriptor was never opened"
            assert body_resumed.is_set(), "ASGI gate timed out before the client released it"
            assert all(source.closed for source in sources), "Source retained after disconnect"
        finally:
            if connection is not None:
                connection.close()
            resume_body.set()
            server.should_exit = True
            thread.join(3)
            if thread.is_alive():
                server.force_exit = True
                thread.join(1)
            listener.close()
            if collection_enabled:
                gc.enable()
        assert not thread.is_alive(), "Loopback server failed to shut down"
