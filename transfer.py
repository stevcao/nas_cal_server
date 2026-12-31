"""Version-checked downloads and resumable, content-addressed uploads."""

import hashlib
import http.client
import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

CHUNK = 4 * 1024 * 1024


class TransferError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class NasClient:
    def __init__(self, base_url, token):
        self.base_url = base_url.rstrip("/")
        self.headers = {"Authorization": "Bearer " + token}
        self.opener = build_opener(NoRedirect())

    def open(self, method, path, job=None, headers=None, data=None):
        request_headers = {**self.headers, **(headers or {})}
        if job:
            path = "/compute/jobs/" + job["id"] + path
            request_headers["X-Lease-Token"] = job["lease_token"]
        return self.opener.open(
            Request(self.base_url + path, data=data, headers=request_headers, method=method), timeout=15
        )

    def json(self, method, path, job=None, *, payload=None, headers=None, data=None):
        if payload is not None:
            headers = {**(headers or {}), "Content-Type": "application/json"}
            data = json.dumps(payload, allow_nan=False).encode()
        with self.open(method, path, job, headers, data) as response:
            return None if response.status == 204 else json.load(response)

    def download(self, job, path, stop):
        size = job["size_bytes"]
        digest = job["sha256"]
        partial = path.with_suffix(".part")
        if path.is_file() and path.stat().st_size == size:
            os.utime(path)
            return path
        path.unlink(missing_ok=True)
        offset = partial.stat().st_size if partial.exists() else 0
        if offset > size:
            partial.unlink()
            offset = 0
        etag = '"' + digest + '"'
        while offset < size:
            stop()
            end = min(offset + CHUNK, size) - 1
            headers = {"Range": f"bytes={offset}-{end}", "If-Range": etag}
            with self.open("GET", "/source", job, headers) as response:
                expected_range = f"bytes {offset}-{end}/{size}"
                if (response.headers.get("ETag") != etag or response.status != 206
                        or response.headers.get("Content-Range") != expected_range):
                    partial.unlink(missing_ok=True)
                    raise TransferError("Server returned a different source version or byte range")
                chunk = response.read(end - offset + 2)
                if len(chunk) != end - offset + 1:
                    raise TransferError("Incomplete source chunk")
            with partial.open("ab") as out:
                out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            offset += len(chunk)
        if sha256(partial) != digest:
            partial.unlink(missing_ok=True)
            raise TransferError("Source checksum mismatch")
        partial.replace(path)
        return path

    def upload(self, job, path, stop):
        digest = sha256(path)
        endpoint = "/uploads/" + digest
        size = path.stat().st_size
        state = self.json("GET", endpoint, job)
        with path.open("rb") as stream:
            while not state["complete"]:
                stop()
                offset = state["offset_bytes"]
                if not 0 <= offset < size:
                    raise TransferError("Server returned an invalid upload offset")
                stream.seek(offset)
                chunk = stream.read(CHUNK)
                progress = self.json("PUT", endpoint, job, data=chunk, headers={
                    "Content-Type": "application/octet-stream",
                    "Upload-Offset": str(offset), "Upload-Length": str(size),
                })
                if progress["offset_bytes"] == offset and not progress["complete"]:
                    raise TransferError("Upload did not advance")
                state = progress
        if state["offset_bytes"] != size:
            raise TransferError("Completed upload size differs from local file")
        return digest


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def temporary_network_error(exc):
    if isinstance(exc, HTTPError):
        return exc.code in (408, 429) or exc.code >= 500
    return isinstance(exc, (URLError, TimeoutError, ConnectionError, http.client.HTTPException))
