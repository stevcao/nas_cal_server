"""Run a NAS compute worker on a machine with local media tools."""

import argparse
import logging
import os
import signal
import subprocess
import threading
import time
from urllib.error import HTTPError

from analysis import Vision, analyze, representative
from cache import Cache, CacheFull
from media import IMAGE_RESERVE, PROXY_RESERVE, VIDEO_RESERVE, UnsupportedMedia, encode_proxy, prepare
from transfer import NasClient, TransferError, temporary_network_error

LOG = logging.getLogger("nas-compute")


class LeaseLost(RuntimeError):
    pass


class Lease:
    def __init__(self, client, job, shutdown):
        self.client, self.job, self.shutdown = client, job, shutdown
        self.finished, self.lost = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self.heartbeat, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.finished.set()
        self.thread.join()

    def check(self):
        if self.shutdown.is_set() or self.lost.is_set():
            raise LeaseLost("Worker is stopping or the job lease has been lost")

    def heartbeat(self):
        ttl = self.job["lease_seconds"]
        deadline = time.monotonic() + ttl
        delay = ttl / 4
        while not self.finished.wait(delay):
            try:
                sent = time.monotonic()
                self.client.json("POST", "/heartbeat", self.job)
                deadline = sent + ttl
                delay = ttl / 4
            except Exception as exc:
                if not temporary_network_error(exc) or time.monotonic() >= deadline:
                    self.lost.set()
                    return
                delay = min(2, max(0, deadline - time.monotonic()))


def execute(client, cache, job, lease, vision, hardware):
    kind = job["media_kind"]
    proxy_job = job["profile"] == "proxy-v1"
    reserve = VIDEO_RESERVE if kind == "video" else IMAGE_RESERVE
    directory = cache.allocate(job["sha256"], job["size_bytes"], reserve + (PROXY_RESERVE if proxy_job else 0))
    source = client.download(job, directory / "source", lease.check)
    workspace = directory / (kind + "-frames-v1")
    metadata, frames = prepare(source, kind, workspace, lease.check, hardware)
    analysis = analyze(job["profile"], frames, metadata, workspace, lease.check, vision)
    artifacts = []
    for timestamp, path in representative(frames, 12):
        digest = client.upload(job, path, lease.check)
        artifacts.append({"time_ms": timestamp, "sha256": digest, "media_type": "image/jpeg"})
    payload = {
        "analysis": {"schema_version": 1, "media_kind": kind, "metadata": metadata, "revision": job["revision"],
                     "source_sha256": job["sha256"], "keyframes": artifacts, **analysis},
        "artifacts": list(dict.fromkeys(artifact["sha256"] for artifact in artifacts)),
    }
    if proxy_job:
        lease.check()
        path = encode_proxy(source, workspace, metadata)
        digest = client.upload(job, path, lease.check)
        payload["analysis"]["proxy"] = {"sha256": digest, "media_type": "video/mp4"}
        payload["artifacts"].append(digest)
    for attempt in range(3):
        lease.check()
        try:
            client.json("POST", "/complete", job, payload=payload)
            return
        except Exception as exc:
            if attempt == 2 or not temporary_network_error(exc):
                raise


def handle(client, cache, job, shutdown, vision, hardware):
    with Lease(client, job, shutdown) as lease:
        try:
            execute(client, cache, job, lease, vision, hardware)
            LOG.info("Completed %s (%s)", job["id"], job["profile"])
        except LeaseLost:
            LOG.info("Stopped work on %s; NAS can reclaim it after lease expiry", job["id"])
        except Exception as exc:
            LOG.warning("Job %s: %s", job["id"], exc)
            if (isinstance(exc, HTTPError) and exc.code == 409) or shutdown.is_set() or lease.lost.is_set():
                return
            retryable = temporary_network_error(exc) or isinstance(exc, (TransferError, subprocess.TimeoutExpired, OSError))
            if isinstance(exc, (UnsupportedMedia, CacheFull)):
                retryable = False
            try:
                client.json("POST", "/fail", job, payload={"message": str(exc)[-1500:], "retryable": retryable})
            except Exception as report:
                LOG.warning("Could not record failure for %s: %s", job["id"], report)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="Claim and process at most one job")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    shutdown = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: shutdown.set())
    client = NasClient(os.environ["NAS_COMPUTE_URL"], os.environ["NAS_COMPUTE_TOKEN"])
    cache = Cache(os.getenv("NAS_COMPUTE_CACHE", ".cache"), int(os.getenv("NAS_CACHE_GIB", "64")) * 1024 ** 3)
    hardware = os.getenv("NAS_NVDEC", "0") == "1"
    vision = Vision() if os.getenv("NAS_CLIP_WEIGHTS") else None
    if vision:
        vision.load()
    profiles = ["basic-v1", "similarity-v1", "proxy-v1"] + (["vision-v1"] if vision else [])
    with cache.exclusive():
        while not shutdown.is_set():
            try:
                job = client.json("POST", "/compute/jobs/claim", payload={"profiles": profiles})
            except Exception as exc:
                if args.once or not temporary_network_error(exc):
                    raise
                LOG.warning("NAS unavailable: %s", exc)
                shutdown.wait(5)
                continue
            if job:
                handle(client, cache, job, shutdown, vision, hardware)
            if args.once:
                return
            if not job:
                shutdown.wait(3)


if __name__ == "__main__":
    main()
