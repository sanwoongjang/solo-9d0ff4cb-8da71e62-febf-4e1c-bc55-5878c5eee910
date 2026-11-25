from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time

import pytest
import requests as http
from flask import Flask, Response, request
from werkzeug.serving import make_server

from common.config import parse_config
from common.storage import atomic_write_json
from gateway.app import create_app


class ThreadedServer:
    def __init__(self, app, host="127.0.0.1", port=0):
        self.server = make_server(host, port, app, threaded=True)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.thread.join(timeout=5)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


def make_backend(name: str) -> Flask:
    app = Flask(f"backend-{name}")

    @app.get("/")
    @app.get("/<path:path>")
    @app.post("/<path:path>")
    def echo(path: str = ""):
        try:
            delay = int(request.args.get("delay_ms", "0"))
        except ValueError:
            delay = 0
        time.sleep(max(0, min(delay, 10000)) / 1000.0)
        response = Response(
            json.dumps({"service": name, "path": "/" + path}),
            mimetype="application/json",
        )
        response.headers["X-Sample-Service"] = name
        return response

    return app


def make_upload_backend(events: list) -> Flask:
    """Backend that records framing headers and streams the body to disk."""
    app = Flask("backend-upload")

    def handle_upload(path: str = ""):
        length = request.headers.get("Content-Length")
        te = request.headers.get("Transfer-Encoding")
        events.append(
            {"phase": "connected", "content_length": length, "transfer_encoding": te}
        )
        chunks = 0
        digest = hashlib.sha256()
        received = 0
        while True:
            chunk = request.stream.read(65536)
            if not chunk:
                break
            chunks += 1
            received += len(chunk)
            digest.update(chunk)
            events.append({"phase": "chunk", "size": len(chunk), "total": received})
        return Response(
            json.dumps(
                {"bytes": received, "chunks": chunks, "sha256": digest.hexdigest()}
            ),
            mimetype="application/json",
        )

    # The gateway forwards the full raw path; accept both bare and prefixed.
    app.add_url_rule("/uploads", "uploads", handle_upload, methods=["POST", "PUT"])
    app.add_url_rule(
        "/archive/uploads",
        "uploads_prefixed",
        handle_upload,
        methods=["POST", "PUT"],
    )

    @app.get("/healthz")
    def healthz():
        return Response("ok", mimetype="text/plain")

    return app


@pytest.fixture()
def backends():
    with ThreadedServer(make_backend("sample-a")) as a, ThreadedServer(
        make_backend("sample-b")
    ) as b:
        yield {"sample-a": a.url, "sample-b": b.url}


@pytest.fixture()
def gateway(tmp_path, backends, monkeypatch):
    config_path = tmp_path / "routes.json"
    monkeypatch.setenv("CONFIG_PATH", str(config_path))
    # No Compose catalog here: gateway tests may point at arbitrary test URLs.
    monkeypatch.delenv("BACKEND_CATALOG", raising=False)
    app = create_app()
    with ThreadedServer(app) as server:
        yield server, config_path, backends


def write_config(path, backends, routes, version=1):
    data = {
        "version": version,
        "published_at": "2026-01-01T00:00:00+00:00",
        "backends": [
            {"name": name, "url": url} for name, url in backends.items()
        ],
        "routes": routes,
    }
    parse_config(data, catalog=backends)
    atomic_write_json(str(path), data)


def test_request_is_forwarded_and_labelled(gateway):
    server, path, backends = gateway
    write_config(
        path,
        backends,
        [{"path": "/a", "match": "prefix", "backend": "sample-a"}],
    )
    response = http.get(server.url + "/a/x", timeout=10)
    assert response.status_code == 200
    assert response.json()["service"] == "sample-a"
    assert response.headers["X-Gateway-Backend"] == "sample-a"
    assert response.headers["X-Gateway-Route"] == "/a"
    assert response.headers["X-Gateway-Config-Version"] == "1"


def test_unmatched_path_returns_404(gateway):
    server, path, backends = gateway
    write_config(
        path,
        backends,
        [{"path": "/a", "match": "prefix", "backend": "sample-a"}],
    )
    response = http.get(server.url + "/removed", timeout=10)
    assert response.status_code == 404
    assert response.json()["error"] == "route_not_found"
    assert "X-Gateway-Backend" not in response.headers


def test_in_flight_request_survives_route_removal(gateway):
    server, path, backends = gateway
    write_config(
        path,
        backends,
        [{"path": "/slow", "match": "prefix", "backend": "sample-a"}],
        version=1,
    )
    results = {}

    def slow_call():
        results["response"] = http.get(
            server.url + "/slow?delay_ms=2000", timeout=30
        )

    thread = threading.Thread(target=slow_call)
    thread.start()
    time.sleep(0.5)  # request is now being handled by sample-a
    write_config(
        path,
        backends,
        [{"path": "/other", "match": "prefix", "backend": "sample-b"}],
        version=2,
    )
    # A new request after the publish sees the removal immediately...
    new_response = http.get(server.url + "/slow", timeout=10)
    assert new_response.status_code == 404
    # ...while the in-flight request completes against its original snapshot.
    thread.join(timeout=30)
    response = results["response"]
    assert response.status_code == 200
    assert response.json()["service"] == "sample-a"
    assert response.headers["X-Gateway-Backend"] == "sample-a"
    assert response.headers["X-Gateway-Config-Version"] == "1"


def test_in_flight_request_keeps_old_backend_after_repoint(gateway):
    """A publish that repoints a route must not affect a request already sent."""
    server, path, backends = gateway
    write_config(
        path,
        backends,
        [{"path": "/slow", "match": "prefix", "backend": "sample-a"}],
        version=1,
    )
    results = {}

    def slow_call():
        results["response"] = http.get(
            server.url + "/slow?delay_ms=1500", timeout=30
        )

    thread = threading.Thread(target=slow_call)
    thread.start()
    time.sleep(0.4)
    write_config(
        path,
        backends,
        [{"path": "/slow", "match": "prefix", "backend": "sample-b"}],
        version=2,
    )
    fresh = http.get(server.url + "/slow", timeout=10)
    assert fresh.headers["X-Gateway-Backend"] == "sample-b"
    assert fresh.headers["X-Gateway-Config-Version"] == "2"

    thread.join(timeout=30)
    response = results["response"]
    assert response.status_code == 200
    assert response.json()["service"] == "sample-a"
    assert response.headers["X-Gateway-Backend"] == "sample-a"
    assert response.headers["X-Gateway-Config-Version"] == "1"


def test_bad_config_file_keeps_serving_old_config(gateway):
    server, path, backends = gateway
    write_config(
        path,
        backends,
        [{"path": "/a", "match": "prefix", "backend": "sample-a"}],
        version=1,
    )
    first = http.get(server.url + "/a", timeout=10)
    assert first.status_code == 200
    assert first.headers["X-Gateway-Config-Version"] == "1"

    path.write_text("{ broken json", encoding="utf-8")
    second = http.get(server.url + "/a", timeout=10)
    assert second.status_code == 200
    assert second.headers["X-Gateway-Config-Version"] == "1"

    status = http.get(server.url + "/__gateway/status", timeout=10).json()
    assert status["active_version"] == 1
    assert status["config_file_error"]


def test_config_with_dangling_backend_reference_is_rejected(gateway):
    server, path, backends = gateway
    write_config(
        path,
        backends,
        [{"path": "/a", "match": "prefix", "backend": "sample-a"}],
        version=1,
    )
    assert http.get(server.url + "/a", timeout=10).headers[
        "X-Gateway-Config-Version"
    ] == "1"
    broken = {
        "version": 2,
        "backends": [{"name": n, "url": u} for n, u in backends.items()],
        "routes": [{"path": "/a", "match": "prefix", "backend": "ghost"}],
    }
    atomic_write_json(str(path), broken)
    response = http.get(server.url + "/a", timeout=10)
    assert response.headers["X-Gateway-Config-Version"] == "1"

    status = http.get(server.url + "/__gateway/status", timeout=10).json()
    assert status["active_version"] == 1
    assert "ghost" in status["config_file_error"]


def test_catalog_pinning_rejects_unknown_backend(tmp_path, monkeypatch):
    config_path = tmp_path / "routes.json"
    monkeypatch.setenv("CONFIG_PATH", str(config_path))
    monkeypatch.setenv(
        "BACKEND_CATALOG", '{"sample-a": "http://127.0.0.1:9"}'
    )
    app = create_app()
    with ThreadedServer(app) as server:
        broken = {
            "version": 1,
            "backends": [{"name": "rogue", "url": "http://127.0.0.1:9"}],
            "routes": [{"path": "/a", "match": "prefix", "backend": "rogue"}],
        }
        atomic_write_json(str(config_path), broken)
        response = http.get(server.url + "/a", timeout=10)
        assert response.status_code == 503
        assert response.json()["error"] == "no_config"


def test_healthz_and_reserved_prefix(gateway):
    server, path, backends = gateway
    write_config(
        path,
        backends,
        [{"path": "/a", "match": "prefix", "backend": "sample-a"}],
    )
    health = http.get(server.url + "/__gateway/healthz", timeout=10)
    assert health.status_code == 200
    assert health.json()["status"] == "ok"


def test_upstream_failure_returns_502(gateway):
    server, path, _backends = gateway
    write_config(
        path,
        {"sample-a": "http://127.0.0.1:1"},
        [{"path": "/a", "match": "prefix", "backend": "sample-a"}],
    )
    response = http.get(server.url + "/a", timeout=10)
    assert response.status_code == 502
    assert response.headers["X-Gateway-Backend"] == "sample-a"


def test_query_string_and_method_forwarded(gateway):
    server, path, backends = gateway
    write_config(
        path,
        backends,
        [{"path": "/a", "match": "prefix", "backend": "sample-b"}],
    )
    response = http.post(server.url + "/a/deep?x=1&y=2", data=b"hi", timeout=10)
    assert response.status_code == 200
    assert response.headers["X-Gateway-Backend"] == "sample-b"


@pytest.fixture()
def upload_gateway(tmp_path, monkeypatch):
    config_path = tmp_path / "routes.json"
    events: list = []
    monkeypatch.setenv("CONFIG_PATH", str(config_path))
    monkeypatch.delenv("BACKEND_CATALOG", raising=False)
    # Keep the limit tiny so tests do not move real 128 MiB payloads.
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "1048576")
    with ThreadedServer(make_upload_backend(events)) as upload:
        app = create_app()
        with ThreadedServer(app) as server:
            yield server, config_path, upload, events


def write_upload_route(path, upload_url, *, upload=True, version=1):
    write_config(
        path,
        {"archive": upload_url},
        [
            {
                "path": "/archive",
                "match": "prefix",
                "backend": "archive",
                "upload": upload,
            }
        ],
        version=version,
    )


def test_upload_is_streamed_with_content_length_and_intact_body(upload_gateway):
    server, path, upload, events = upload_gateway
    write_upload_route(path, upload.url)
    payload = os.urandom(500_000)
    response = http.post(
        server.url + "/archive/uploads",
        data=payload,
        headers={"Content-Type": "application/octet-stream"},
        timeout=30,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["bytes"] == len(payload)
    assert body["sha256"] == hashlib.sha256(payload).hexdigest()
    # The backend must see the same framing as the client declared.
    assert events[0]["phase"] == "connected"
    assert events[0]["content_length"] == str(len(payload))
    assert events[0]["transfer_encoding"] is None
    # The body reached the backend in several bounded reads, not one big blob.
    chunk_events = [event for event in events if event["phase"] == "chunk"]
    assert len(chunk_events) > 1
    assert all(event["size"] <= 64 * 1024 for event in chunk_events)


def test_upload_over_limit_rejected_before_backend_connects(upload_gateway):
    server, path, upload, events = upload_gateway
    write_upload_route(path, upload.url)
    payload = b"x" * (1_048_576 + 1)
    response = http.post(
        server.url + "/archive/uploads", data=payload, timeout=30
    )
    assert response.status_code == 413
    assert response.json()["error"] == "upload_too_large"
    assert response.headers["X-Gateway-Backend"] == "archive"
    # No backend connection may have been opened for the oversized request.
    assert events == []


def test_upload_without_content_length_is_rejected(upload_gateway):
    server, path, upload, events = upload_gateway
    write_upload_route(path, upload.url)

    def chunked_body():
        yield b"chunk-one"
        yield b"chunk-two"

    response = http.post(
        server.url + "/archive/uploads", data=chunked_body(), timeout=10
    )
    assert response.status_code == 411
    assert response.json()["error"] == "length_required"
    assert events == []


def test_non_upload_route_keeps_buffered_proxy(upload_gateway):
    server, path, upload, events = upload_gateway
    # Route exists but the upload flag is off: ordinary proxying still works.
    write_upload_route(path, upload.url, upload=False)
    response = http.post(
        server.url + "/archive/uploads", data=b"small", timeout=10
    )
    assert response.status_code == 200
    assert response.json()["bytes"] == 5


def test_client_abort_mid_upload_does_not_corrupt_gateway(upload_gateway):
    server, path, upload, events = upload_gateway
    write_upload_route(path, upload.url)
    raw = socket.create_connection(("127.0.0.1", server.port), timeout=10)
    try:
        raw.sendall(
            b"POST /archive/uploads HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: 100000\r\n"
            b"Content-Type: application/octet-stream\r\n\r\n"
        )
        raw.sendall(b"a" * 4096)
        # Give the gateway time to forward the first bytes, then hang up.
        deadline = time.time() + 5
        while not events and time.time() < deadline:
            time.sleep(0.05)
        assert events and events[0]["phase"] == "connected"
    finally:
        raw.close()

    # The gateway worker survives and serves the next request normally.
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            follow_up = http.post(
                server.url + "/archive/uploads", data=b"ok", timeout=10
            )
            if follow_up.status_code == 200:
                break
        except http.RequestException:
            time.sleep(0.2)
    else:
        pytest.fail("gateway did not recover after client abort")
    assert follow_up.json()["bytes"] == 2


def test_bounded_reader_raises_on_early_eof_and_caps_oversize_stream():
    from gateway.app import UploadClientAborted, _BoundedRequestBody

    class FakeStream:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        def read(self, size):
            chunk = self._chunks.pop(0) if self._chunks else b""
            return chunk[:size]

    # Early EOF before the declared length is reached -> explicit abort.
    reader = _BoundedRequestBody(FakeStream([b"ab", b"cd"]), 10)
    assert reader.read(2) == b"ab"
    assert reader.read(2) == b"cd"
    with pytest.raises(UploadClientAborted):
        reader.read(2)

    # A stream returning more than asked never exposes past the declared size.
    reader = _BoundedRequestBody(FakeStream([b"abcdefghij"]), 4)
    assert reader.read(1024) == b"abcd"
    assert reader.read(1024) == b""
    assert reader.remaining == 0


def test_client_abort_detection_unwraps_requests_exceptions():
    import requests
    from urllib3.exceptions import ProtocolError

    from gateway.app import UploadClientAborted, _is_client_abort

    assert _is_client_abort(UploadClientAborted("early"))

    # Mirror how requests/adapters.py wraps urllib3 errors:
    # ``raise ConnectionError(err)`` inside the handler keeps ``__context__``.
    try:
        try:
            raise UploadClientAborted("x")
        except UploadClientAborted as inner:
            raise ProtocolError("connection aborted") from inner
    except ProtocolError as protocol_error:
        try:
            raise requests.ConnectionError(protocol_error)
        except requests.ConnectionError as wrapped:
            assert _is_client_abort(wrapped)

    assert not _is_client_abort(requests.ConnectionError("ordinary failure"))


def test_put_upload_uses_streaming_path(upload_gateway):
    server, path, upload, events = upload_gateway
    write_upload_route(path, upload.url)
    response = http.put(server.url + "/archive/uploads", data=b"put-body", timeout=10)
    assert response.status_code == 200
    assert response.json()["bytes"] == 8
    assert events[0]["content_length"] == "8"
