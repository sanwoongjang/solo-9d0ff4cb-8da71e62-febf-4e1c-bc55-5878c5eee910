"""Sample archive backend for streaming CI build package uploads.

The service stores one "current" package.  An upload is written to a unique
temporary file while it is being received and only replaces the previous
package via ``os.replace`` once the whole body has arrived and been checksummed.
If the client (or the gateway) disconnects halfway, the temporary file is
removed and the previous package — together with its stored receipt — stays
intact and queryable.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from flask import Flask, Response, abort, render_template, request, send_file
from werkzeug.exceptions import ClientDisconnected

LOG = logging.getLogger("archive")

ALL_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]
RECEIPT_HISTORY = 20
RECEIPT_FILE = "receipts.json"
PACKAGE_NAME = "package.bin"
TEMP_PREFIX = ".upload-"
TEMP_SUFFIX = ".part"
COPY_CHUNK = 64 * 1024


@dataclass
class Receipt:
    upload_id: str
    received_at: str
    bytes_received: int
    sha256: str
    content_type: str | None
    state: str  # "received" or "aborted"
    note: str | None = None
    client_aborted: bool = False


class ArchiveStore:
    """File-backed package storage with file-persisted receipt history.

    Receipts live on disk (not only in process memory) because the container
    runs several WSGI workers: the worker that serves a status query may not
    be the one that handled the upload.  A lock serializes publishes.
    """

    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        self.package_path = os.path.join(data_dir, PACKAGE_NAME)
        self.receipt_path = os.path.join(data_dir, RECEIPT_FILE)
        self._lock = threading.Lock()

    def _load_receipts(self) -> list[Receipt]:
        try:
            with open(self.receipt_path, encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            return []
        if not isinstance(raw, list):
            return []
        receipts = []
        for item in raw:
            if isinstance(item, dict):
                try:
                    receipts.append(
                        Receipt(**{k: item.get(k) for k in Receipt.__annotations__})
                    )
                except TypeError:
                    continue
        return receipts

    def _persist_receipts_locked(self, receipts: list[Receipt]) -> None:
        payload = [asdict(receipt) for receipt in receipts]
        tmp_path = self.receipt_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, self.receipt_path)

    def _add_receipt(self, receipt: Receipt) -> None:
        with self._lock:
            receipts = self._load_receipts()
            receipts.append(receipt)
            del receipts[:-RECEIPT_HISTORY]
            try:
                self._persist_receipts_locked(receipts)
            except OSError:
                LOG.exception("could not persist receipts")

    def receipts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [asdict(item) for item in reversed(self._load_receipts())]

    def current(self) -> dict[str, Any] | None:
        # The "current" receipt describes the package on disk, i.e. the last
        # fully received upload; aborted uploads never replace it.
        with self._lock:
            for receipt in reversed(self._load_receipts()):
                if receipt.state == "received":
                    return asdict(receipt)
            return None

    def has_package(self) -> bool:
        return os.path.exists(self.package_path)

    def sweep_orphan_parts(self) -> int:
        """Remove temp files left by a crashed process before this one started.

        Temp files are only ever renamed into the package once an upload is
        complete, so any ``.part`` present at startup belongs to an upload
        that never finished and cannot be the current package.
        """
        removed = 0
        try:
            names = os.listdir(self.data_dir)
        except OSError:
            return 0
        for name in names:
            if name.startswith(TEMP_PREFIX) and name.endswith(TEMP_SUFFIX):
                self._safe_unlink(os.path.join(self.data_dir, name))
                removed += 1
        if removed:
            LOG.warning("removed %d orphaned upload temp file(s) at startup", removed)
        return removed

    def save_upload(self, stream, declared_length: int | None) -> Receipt:
        """Stream *stream* into a temp file, then atomically publish it."""
        upload_id = uuid.uuid4().hex
        tmp_path = os.path.join(
            self.data_dir, f"{TEMP_PREFIX}{upload_id}{TEMP_SUFFIX}"
        )
        digest = hashlib.sha256()
        received = 0
        completed = False
        aborted = False
        try:
            with open(tmp_path, "wb") as handle:
                while True:
                    chunk = stream.read(COPY_CHUNK)
                    if not chunk:
                        break
                    received += len(chunk)
                    digest.update(chunk)
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            completed = True
        except (ConnectionError, OSError, ClientDisconnected) as exc:
            # The WSGI server surfaces a client/gateway disconnect while
            # reading the body as OSError (gunicorn) or werkzeug's
            # ClientDisconnected (the bundled development server).
            aborted = True
            LOG.warning(
                "upload %s aborted after %d bytes: %s", upload_id, received, exc
            )
        finally:
            if not completed:
                self._safe_unlink(tmp_path)

        if aborted:
            receipt = Receipt(
                upload_id=upload_id,
                received_at=_utc_now_iso(),
                bytes_received=received,
                sha256=digest.hexdigest(),
                content_type=request.content_type,
                state="aborted",
                note="连接中途断开，临时文件已清理，上一份包未改动",
                client_aborted=True,
            )
            self._add_receipt(receipt)
            return receipt

        if declared_length is not None and received != declared_length:
            self._safe_unlink(tmp_path)
            receipt = Receipt(
                upload_id=upload_id,
                received_at=_utc_now_iso(),
                bytes_received=received,
                sha256=digest.hexdigest(),
                content_type=request.content_type,
                state="aborted",
                note=(
                    f"实际收到 {received} 字节与 Content-Length {declared_length} "
                    "不一致，临时文件已清理"
                ),
                client_aborted=False,
            )
            self._add_receipt(receipt)
            return receipt

        if received == 0:
            # An empty build package is never a valid replacement; treat it
            # as a rejected upload so the previous package is preserved.
            self._safe_unlink(tmp_path)
            receipt = Receipt(
                upload_id=upload_id,
                received_at=_utc_now_iso(),
                bytes_received=0,
                sha256=digest.hexdigest(),
                content_type=request.content_type,
                state="aborted",
                note="空上传体已拒绝，临时文件已清理，上一份包未改动",
                client_aborted=False,
            )
            self._add_receipt(receipt)
            return receipt

        # Only a fully received, non-empty upload reaches this point;
        # replace the previous package in one atomic rename.
        with self._lock:
            os.replace(tmp_path, self.package_path)
        receipt = Receipt(
            upload_id=upload_id,
            received_at=_utc_now_iso(),
            bytes_received=received,
            sha256=digest.hexdigest(),
            content_type=request.content_type,
            state="received",
        )
        self._add_receipt(receipt)
        LOG.info(
            "upload %s received bytes=%d sha256=%s",
            upload_id,
            received,
            receipt.sha256,
        )
        return receipt

    @staticmethod
    def _safe_unlink(path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def create_app() -> Flask:
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=os.environ.get("LOG_LEVEL", "INFO"),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
    app = Flask(__name__)
    data_dir = os.environ.get("ARCHIVE_DATA", "/data/archive")
    prefix = os.environ.get("ARCHIVE_PREFIX", "").rstrip("/")
    try:
        os.makedirs(data_dir, exist_ok=True)
    except OSError:
        # Import time (e.g. module-level ``app = create_app()``) may run in an
        # environment where the volume is not mounted yet.  Request handlers
        # surface the real error; tests always set ARCHIVE_DATA to a tmp dir.
        LOG.exception("cannot create archive data directory %s", data_dir)
    store = ArchiveStore(data_dir)
    store.sweep_orphan_parts()
    app.extensions["archive_store"] = store
    app.extensions["archive_prefix"] = prefix

    def upload_page() -> Response:
        return Response(
            render_template(
                "archive.html",
                prefix=prefix,
                current=store.current(),
                receipts=store.receipts(),
                has_package=store.has_package(),
            )
        )

    def upload_package() -> Response:
        declared_length = request.content_length
        receipt = store.save_upload(request.stream, declared_length)
        if receipt.state == "received":
            status = 200
        elif receipt.client_aborted:
            # The connection vanished mid-upload; the gateway relays this as a
            # transport failure rather than a normal client error.
            status = 502
        else:
            status = 400
        payload = asdict(receipt)
        if receipt.state == "received":
            payload["download_url"] = f"{prefix}/package"
        return Response(
            json.dumps(payload, ensure_ascii=False) + "\n",
            status=status,
            mimetype="application/json",
        )

    def receipts_list() -> Response:
        return Response(
            json.dumps(
                {"current": store.current(), "receipts": store.receipts()},
                ensure_ascii=False,
            )
            + "\n",
            mimetype="application/json",
        )

    def download_package() -> Response:
        if not store.has_package():
            abort(404)
        return send_file(
            store.package_path,
            mimetype="application/octet-stream",
            as_attachment=True,
            download_name=PACKAGE_NAME,
        )

    def healthz() -> Response:
        return Response(
            json.dumps({"status": "ok", "service": "archive"}),
            mimetype="application/json",
        )

    # Routes are registered both at the bare path and behind the configured
    # prefix so the same container works via the gateway (/archive/...) and
    # on its published port.
    app.add_url_rule("/", "index", upload_page, methods=["GET"])
    app.add_url_rule(
        "/uploads", "upload", upload_package, methods=["POST", "PUT"]
    )
    app.add_url_rule("/receipts", "receipts", receipts_list, methods=["GET"])
    app.add_url_rule("/package", "download", download_package, methods=["GET"])
    app.add_url_rule("/healthz", "healthz", healthz, methods=["GET"])
    if prefix:
        app.add_url_rule(prefix + "/", "index_prefixed", upload_page, methods=["GET"])
        app.add_url_rule(
            prefix + "/uploads",
            "upload_prefixed",
            upload_package,
            methods=["POST", "PUT"],
        )
        app.add_url_rule(
            prefix + "/receipts",
            "receipts_prefixed",
            receipts_list,
            methods=["GET"],
        )
        app.add_url_rule(
            prefix + "/package",
            "download_prefixed",
            download_package,
            methods=["GET"],
        )
        app.add_url_rule(
            prefix + "/healthz",
            "healthz_prefixed",
            healthz,
            methods=["GET"],
        )
    return app


app = create_app()
