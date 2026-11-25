from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time

import pytest
import requests as http
from werkzeug.serving import make_server

from samples.archive import create_app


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


@pytest.fixture()
def archive(tmp_path, monkeypatch):
    monkeypatch.setenv("ARCHIVE_DATA", str(tmp_path / "archive"))
    monkeypatch.setenv("ARCHIVE_PREFIX", "/archive")
    with ThreadedServer(create_app()) as server:
        yield server, tmp_path / "archive"


def test_full_upload_replaces_package_and_returns_receipt(archive):
    server, data_dir = archive
    payload = os.urandom(120_000)
    response = http.post(server.url + "/uploads", data=payload, timeout=20)
    assert response.status_code == 200
    receipt = response.json()
    assert receipt["state"] == "received"
    assert receipt["bytes_received"] == len(payload)
    assert receipt["sha256"] == hashlib.sha256(payload).hexdigest()

    package = data_dir / "package.bin"
    assert package.read_bytes() == payload
    # No temporary files are left behind.
    leftovers = [p.name for p in data_dir.iterdir() if p.name.endswith(".part")]
    assert leftovers == []


def test_second_upload_replaces_previous_package(archive):
    server, data_dir = archive
    first = b"first-package"
    second = b"second-package-much-longer"
    r1 = http.post(server.url + "/uploads", data=first, timeout=10)
    assert r1.json()["state"] == "received"
    assert (data_dir / "package.bin").read_bytes() == first

    r2 = http.post(server.url + "/uploads", data=second, timeout=10)
    assert r2.json()["state"] == "received"
    assert (data_dir / "package.bin").read_bytes() == second
    current = http.get(server.url + "/receipts", timeout=10).json()["current"]
    assert current["sha256"] == hashlib.sha256(second).hexdigest()


def test_aborted_upload_keeps_previous_package_and_records_receipt(archive):
    server, data_dir = archive
    first = b"keep-me"
    assert http.post(server.url + "/uploads", data=first, timeout=10).status_code == 200

    raw = socket.create_connection(("127.0.0.1", server.port), timeout=10)
    try:
        raw.sendall(
            b"POST /uploads HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Length: 200000\r\n\r\n"
        )
        raw.sendall(b"z" * 8192)
        time.sleep(0.5)
    finally:
        raw.close()

    # The previous package and its receipt are still queryable.
    deadline = time.time() + 10
    receipts = None
    while time.time() < deadline:
        receipts = http.get(server.url + "/receipts", timeout=10).json()
        if any(item["state"] == "aborted" for item in receipts["receipts"]):
            break
        time.sleep(0.2)
    assert receipts is not None
    aborted = [item for item in receipts["receipts"] if item["state"] == "aborted"]
    assert aborted and aborted[0]["bytes_received"] >= 8192
    assert (data_dir / "package.bin").read_bytes() == first
    # The current receipt still describes the last fully received package.
    assert receipts["current"]["state"] == "received"
    assert receipts["current"]["sha256"] == hashlib.sha256(first).hexdigest()
    leftovers = [p.name for p in data_dir.iterdir() if p.name.endswith(".part")]
    assert leftovers == []


def test_prefixed_routes_and_page(archive):
    server, _data_dir = archive
    page = http.get(server.url + "/archive/", timeout=10)
    assert page.status_code == 200
    assert "CI 构建包归档" in page.text
    response = http.post(server.url + "/archive/uploads", data=b"abc", timeout=10)
    assert response.status_code == 200
    assert response.json()["bytes_received"] == 3
    receipts = http.get(server.url + "/archive/receipts", timeout=10)
    assert receipts.status_code == 200
    assert receipts.json()["current"]["state"] == "received"


def test_healthz(archive):
    server, _data_dir = archive
    assert http.get(server.url + "/healthz", timeout=10).json()["status"] == "ok"
    assert http.get(server.url + "/archive/healthz", timeout=10).status_code == 200


def test_empty_upload_is_rejected_and_keeps_previous_package(archive):
    server, data_dir = archive
    assert http.post(server.url + "/uploads", data=b"real", timeout=10).status_code == 200
    response = http.post(
        server.url + "/uploads", data=b"", headers={"Content-Length": "0"}, timeout=10
    )
    assert response.status_code == 400
    receipt = response.json()
    assert receipt["state"] == "aborted"
    assert (data_dir / "package.bin").read_bytes() == b"real"
    current = http.get(server.url + "/receipts", timeout=10).json()["current"]
    assert current["state"] == "received"
    assert current["bytes_received"] == 4


def test_download_package(archive):
    server, _data_dir = archive
    payload = b"downloadable"
    http.post(server.url + "/uploads", data=payload, timeout=10)
    downloaded = http.get(server.url + "/package", timeout=10)
    assert downloaded.status_code == 200
    assert downloaded.content == payload


def test_receipts_survive_restart(tmp_path, monkeypatch):
    data_dir = tmp_path / "archive"
    monkeypatch.setenv("ARCHIVE_DATA", str(data_dir))
    monkeypatch.setenv("ARCHIVE_PREFIX", "")
    with ThreadedServer(create_app()) as first:
        http.post(first.url + "/uploads", data=b"persist-me", timeout=10)
    with ThreadedServer(create_app()) as second:
        current = http.get(second.url + "/receipts", timeout=10).json()["current"]
    assert current is not None
    assert current["sha256"] == hashlib.sha256(b"persist-me").hexdigest()


def test_orphan_temp_files_are_swept_at_startup(tmp_path, monkeypatch):
    data_dir = tmp_path / "archive"
    data_dir.mkdir(parents=True)
    orphan = data_dir / ".upload-deadbeef.part"
    orphan.write_bytes(b"half-upload")
    keep = data_dir / "package.bin"
    keep.write_bytes(b"current")
    monkeypatch.setenv("ARCHIVE_DATA", str(data_dir))
    monkeypatch.setenv("ARCHIVE_PREFIX", "")
    with ThreadedServer(create_app()):
        assert not orphan.exists()
        assert keep.read_bytes() == b"current"
