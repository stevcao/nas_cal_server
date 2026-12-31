"""Cross-repository tests against a disposable PostgreSQL database and an HTTP server."""

import hashlib
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from PIL import Image

CAL = Path(__file__).resolve().parents[1]
STORE = Path(os.getenv("NAS_TEST_STORE_DIR", CAL.parent / "nas_store_server")).resolve()
sys.path.insert(0, str(CAL))
sys.path.insert(0, str(STORE))

from analysis import group_faces
from cache import Cache, CacheFull
from media import prepare, probe
from similarity import compare
from transfer import CHUNK, NasClient
from worker_setup import check_nas


class SimilarityTest(unittest.TestCase):
    def test_aligns_shifted_segment_in_order(self):
        hashes = ["0000000000000000", "ffffffffffffffff", "aaaaaaaaaaaaaaaa", "5555555555555555"]

        def video(offset, fingerprints):
            return {"media_kind": "video", "fingerprints": [
                {"time_ms": offset + index * 2000, "phash": value} for index, value in enumerate(fingerprints)
            ]}

        left = video(0, hashes)
        right = video(5000, hashes)
        self.assertEqual(compare(left, right)["matching_segment"]["right_ms"], [5000, 11000])
        self.assertIsNone(compare(left, video(5000, hashes[::-1]))["matching_segment"])

    def test_groups_recurring_faces_and_keeps_cooccurring_faces_distinct(self):
        def face(x, y):
            return {"confidence": 0.9, "embedding": [x, y]}

        first = [face(1, 0), face(1, 0)]
        second = [face(1, 0), face(0, 1)]
        group_faces([{"faces": first}, {"faces": second}])
        self.assertEqual([item["candidate_id"] for item in first], [1, 2])
        self.assertEqual(second[0]["candidate_id"], 2)
        self.assertEqual(second[1]["candidate_id"], 3)

    def test_cache_reserves_space_evicting_only_other_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = Cache(directory, 10)
            with cache.exclusive():
                old = cache.allocate("old", 6, 0)
                (old / "source").write_bytes(b"123456")
                active = cache.allocate("active", 6, 2)
                self.assertFalse(old.exists())
                (active / "source.part").write_bytes(b"123")
                with self.assertRaises(CacheFull):
                    cache.allocate("active", 11, 2)
                self.assertTrue((active / "source.part").is_file())


@unittest.skipUnless(os.getenv("NAS_TEST_DSN"), "Set NAS_TEST_DSN to run PostgreSQL integration tests")
class IntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql
        from uuid import uuid4

        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.directory = Path(cls.temp.name)
        dsn = os.environ["NAS_TEST_DSN"]
        schema = "compute_test_" + uuid4().hex
        with psycopg.connect(dsn) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

        def drop():
            with psycopg.connect(dsn) as conn:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        cls.addClassCleanup(drop)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cls.url = f"http://127.0.0.1:{port}"
        cls.env = dict(os.environ, NAS_COMPUTE_DSN=psycopg.conninfo.make_conninfo(
            dsn, options=f"-c search_path={schema}"),
            NAS_COMPUTE_DATA=str(cls.directory / "store"), NAS_COMPUTE_TOKEN="integration-test",
            NAS_COMPUTE_URL=cls.url, NAS_COMPUTE_CACHE=str(cls.directory / "cache"))
        cls.run_cli("init-db")
        log = (cls.directory / "uvicorn.log").open("w+")
        cls.addClassCleanup(log.close)
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "compute_api:app",
                                   "--port", str(port)], cwd=STORE, env=cls.env, stdout=log, stderr=log)

        def stop():
            if server.poll() is None:
                server.terminate()
                server.wait(timeout=10)

        cls.addClassCleanup(stop)
        for _ in range(50):
            try:
                with urlopen(cls.url + "/openapi.json", timeout=1):
                    break
            except URLError:
                time.sleep(0.1)
        else:
            log.seek(0)
            raise RuntimeError(log.read())
        cls.client = NasClient(cls.url, "integration-test")

    @classmethod
    def run_cli(cls, *args):
        return subprocess.check_output([sys.executable, "compute_api.py", *map(str, args)],
                                       cwd=STORE, env=cls.env, text=True).strip()

    def test_recovers_download_upload_and_fences_expired_attempt(self):
        import psycopg

        data = b"s" * CHUNK + b"tail"
        origin = self.directory / "source.bin"
        origin.write_bytes(data)
        job_id = self.run_cli("enqueue", origin, "--version", "transfer-test", "--kind", "image")
        job = self.client.json("POST", "/compute/jobs/claim", payload={"profiles": ["basic-v1"]})
        self.assertEqual(job["id"], job_id)
        self.assertIsNone(self.client.json("POST", "/compute/jobs/claim", payload={"profiles": ["basic-v1"]}))
        destination = self.directory / "download"
        checked = 0

        def interrupt():
            nonlocal checked
            checked += 1
            if checked == 2:
                raise ConnectionError("interrupted after one chunk")

        with self.assertRaises(ConnectionError):
            self.client.download(job, destination, interrupt)
        self.assertEqual(destination.with_suffix(".part").stat().st_size, CHUNK)
        with patch.object(self.client, "open", wraps=self.client.open) as requests:
            self.client.download(job, destination, lambda: None)
            self.assertEqual(requests.call_args.args[3]["Range"], f"bytes={CHUNK}-{len(data)-1}")
        self.assertEqual(destination.read_bytes(), data)

        digest = hashlib.sha256(data).hexdigest()
        endpoint = "/uploads/" + digest
        state = self.client.json("PUT", endpoint, job, data=data[:CHUNK], headers={
            "Upload-Offset": "0", "Upload-Length": str(len(data)),
        })
        self.assertEqual(state, {"offset_bytes": CHUNK, "complete": False})
        with psycopg.connect(self.env["NAS_COMPUTE_DSN"]) as conn:
            conn.execute("UPDATE compute_jobs SET lease_until = now() - interval '1 second' WHERE id = %s", (job_id,))
        replacement = self.client.json("POST", "/compute/jobs/claim", payload={"profiles": ["basic-v1"]})
        self.assertNotEqual(replacement["lease_token"], job["lease_token"])
        payload = {"analysis": {"source_sha256": digest}, "artifacts": [digest]}
        with self.assertRaises(HTTPError) as expired:
            self.client.json("POST", "/complete", job, payload=payload)
        self.assertEqual(expired.exception.code, 409)
        with self.assertRaises(HTTPError) as incomplete:
            self.client.json("POST", "/complete", replacement, payload=payload)
        self.assertEqual(incomplete.exception.code, 422)
        with patch.object(self.client, "open", wraps=self.client.open) as requests:
            self.assertEqual(self.client.upload(replacement, destination, lambda: None), digest)
            self.assertEqual(requests.call_args.args[3]["Upload-Offset"], str(CHUNK))
        self.assertEqual(self.client.json("POST", "/complete", replacement, payload=payload),
                         {"state": "completed"})
        self.assertEqual(self.client.json("POST", "/complete", replacement, payload=payload),
                         {"state": "completed"})

    def test_worker_processes_image_and_video(self):
        import json

        image = self.directory / "image.png"
        Image.new("RGB", (80, 60), (100, 150, 200)).save(image)
        video = self.directory / "video.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10",
                        "-t", "20", "-c:v", "libx264", str(video)], check=True)
        for kind, path in (("image", image), ("video", video)):
            job = self.run_cli("enqueue", path, "--version", kind + "-1", "--kind", kind,
                               "--profile", "similarity-v1")
            subprocess.run([sys.executable, "worker.py", "--once"], cwd=CAL, env=self.env, check=True)
            state = json.loads(self.run_cli("status", job))
            self.assertEqual(state["state"], "completed", state["error"])
            result = state["result"]["analysis"]
            self.assertEqual(result["media_kind"], kind)
            self.assertTrue(result["fingerprints"])
            for digest in state["result"]["artifacts"]:
                artifact = self.directory / "store" / "artifacts" / job / digest
                self.assertEqual(hashlib.sha256(artifact.read_bytes()).hexdigest(), digest)
            if kind == "video":
                self.assertIn(16000, result["sample_times_ms"])
                work = self.directory / "cache" / result["source_sha256"]
                with patch("media.extract_segment", side_effect=AssertionError("checkpoint was not reused")):
                    _, frames = prepare(work / "source", "video", work / "video-frames-v1", lambda: None, False)
                self.assertEqual([stamp for stamp, _ in frames], result["sample_times_ms"])
                proxy_job = self.run_cli("enqueue", path, "--version", "video-1", "--kind", "video",
                                         "--profile", "proxy-v1")
                subprocess.run([sys.executable, "worker.py", "--once"], cwd=CAL, env=self.env, check=True)
                proxy_state = json.loads(self.run_cli("status", proxy_job))
                self.assertEqual(proxy_state["state"], "completed", proxy_state["error"])
                proxy = proxy_state["result"]["analysis"]["proxy"]
                proxy_path = self.directory / "store" / "artifacts" / proxy_job / proxy["sha256"]
                self.assertEqual(probe(proxy_path)["codec"], "h264")
                self.assertEqual(probe(proxy_path)["duration_ms"], result["metadata"]["duration_ms"])

    def test_installer_checks_token_without_claiming_work(self):
        check_nas(self.url, "integration-test")
        with self.assertRaisesRegex(ValueError, "rejected"):
            check_nas(self.url, "invalid-token")
