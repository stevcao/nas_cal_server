"""Install and manage the native NAS worker for the current desktop user."""

import argparse
import getpass
import json
import logging
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from transfer import NasClient

REPO = Path(__file__).resolve().parent
WINDOWS = sys.platform == "win32"
TASK = "NAS Compute Worker"
LABEL = "local.nas.compute-worker"
TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"
CHECK_ID = "00000000-0000-0000-0000-000000000000"


def home_directory():
    if WINDOWS:
        return Path(os.environ["LOCALAPPDATA"]) / "NASCompute"
    return Path.home() / "Library" / "Application Support" / "NASCompute"


def environment_python(state, hidden=False):
    if WINDOWS:
        return state / "venv" / "Scripts" / ("pythonw.exe" if hidden else "python.exe")
    return state / "venv" / "bin" / "python"


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
    try:
        temp.write_bytes(content)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def find_tools():
    tools = {}
    for name in ("ffmpeg", "ffprobe"):
        location = shutil.which(name)
        if not location:
            raise ValueError(f"{name} is unavailable; rerun the platform installer.")
        tools[name] = str(Path(location).absolute())
        subprocess.run([location, "-version"], check=True, stdout=subprocess.DEVNULL, timeout=15)
    return tools


def supports_nvdec(ffmpeg):
    if not WINDOWS:
        return False
    try:
        with tempfile.TemporaryDirectory() as directory:
            sample = str(Path(directory) / "sample.mp4")
            common = [ffmpeg, "-nostdin", "-v", "error"]
            subprocess.run(common + [
                "-f", "lavfi", "-i", "color=size=128x128:rate=4", "-t", "1",
                "-c:v", "libx264", sample,
            ], capture_output=True, check=True, timeout=20)
            subprocess.run(common + [
                "-hwaccel", "cuda", "-i", sample, "-f", "null", "-",
            ], capture_output=True, check=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def check_nas(url, token):
    job = {"id": CHECK_ID, "lease_token": CHECK_ID}
    try:
        with NasClient(url, token).open("GET", "/source", job):
            raise ValueError("The NAS connectivity probe returned an unexpected response.")
    except HTTPError as exc:
        with exc:
            if exc.code in (401, 403):
                raise ValueError("The NAS rejected the worker token.") from exc
            if exc.code == 404:
                try:
                    if json.load(exc).get("detail") == "Unknown job":
                        return
                except (ValueError, AttributeError):
                    pass
            raise ValueError(f"The NAS URL did not return the expected compute API response (HTTP {exc.code}).") from exc


def validate_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment):
        raise ValueError("Enter a NAS compute URL such as http://192.168.1.10:8091.")
    _ = parsed.port  # Reject invalid port values before attempting a connection.
    return url.rstrip("/")


def scheduled_task_xml(python, script, sid):
    task = ET.Element("Task", version="1.2", xmlns=TASK_NAMESPACE)

    def add(parent, name, text=None, **attributes):
        node = ET.SubElement(parent, name, attributes)
        node.text = text
        return node

    trigger = add(add(task, "Triggers"), "LogonTrigger")
    add(trigger, "Enabled", "true")
    add(trigger, "UserId", sid)
    principal = add(add(task, "Principals"), "Principal", id="Worker")
    add(principal, "UserId", sid)
    add(principal, "LogonType", "InteractiveToken")
    add(principal, "RunLevel", "LeastPrivilege")
    settings = add(task, "Settings")
    add(settings, "MultipleInstancesPolicy", "IgnoreNew")
    add(settings, "DisallowStartIfOnBatteries", "false")
    add(settings, "StopIfGoingOnBatteries", "false")
    add(settings, "StartWhenAvailable", "true")
    add(settings, "ExecutionTimeLimit", "PT0S")
    restart = add(settings, "RestartOnFailure")
    add(restart, "Interval", "PT1M")
    add(restart, "Count", "3")
    action = add(add(task, "Actions", Context="Worker"), "Exec")
    add(action, "Command", str(python))
    add(action, "Arguments", subprocess.list2cmdline([str(script), "run", "--background"]))
    add(action, "WorkingDirectory", str(script.parent))
    return ET.tostring(task, encoding="utf-16", xml_declaration=True)


class Startup:
    def __init__(self, state):
        self.state = state
        if not WINDOWS:
            self.domain = f"gui/{os.getuid()}"
            self.target = f"{self.domain}/{LABEL}"
            self.plist = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")

    def status(self, *, quiet=False):
        command = (["schtasks.exe", "/Query", "/TN", TASK] if WINDOWS
                   else ["launchctl", "print", self.target])
        return subprocess.run(command, stdout=subprocess.DEVNULL if quiet else None,
                              stderr=subprocess.DEVNULL if quiet else None).returncode

    def register(self):
        script = REPO / "worker_setup.py"
        if WINDOWS:
            identity = subprocess.check_output(["whoami.exe", "/user", "/fo", "CSV", "/nh"])
            match = re.search(rb'"(S-\d+(?:-\d+)+)"', identity)
            if not match:
                raise ValueError("Could not read the Windows user SID.")
            sid = match[1].decode("ascii")
            task_file = self.state / "task.xml"
            atomic_write(task_file, scheduled_task_xml(environment_python(self.state, hidden=True), script, sid))
            if self.status(quiet=True) == 0:
                subprocess.run(["schtasks.exe", "/End", "/TN", TASK], capture_output=True)
            subprocess.run(["schtasks.exe", "/Create", "/TN", TASK, "/XML", str(task_file), "/F"], check=True)
            self.start()
        else:
            if self.status(quiet=True) == 0:
                subprocess.run(["launchctl", "bootout", self.target], check=True)
            atomic_write(self.plist, plistlib.dumps({
                "Label": LABEL,
                "ProgramArguments": [str(environment_python(self.state)), str(script), "run", "--background"],
                "WorkingDirectory": str(REPO),
                "RunAtLoad": True,
                "KeepAlive": {"SuccessfulExit": False},
                "ThrottleInterval": 15,
            }))
            subprocess.run(["launchctl", "bootstrap", self.domain, str(self.plist)], check=True)

    def start(self):
        if WINDOWS:
            subprocess.run(["schtasks.exe", "/Run", "/TN", TASK], check=True)
        elif self.status(quiet=True):
            subprocess.run(["launchctl", "bootstrap", self.domain, str(self.plist)], check=True)
        else:
            subprocess.run(["launchctl", "kickstart", self.target], check=True)

    def stop(self):
        command = (["schtasks.exe", "/End", "/TN", TASK] if WINDOWS
                   else ["launchctl", "bootout", self.target])
        subprocess.run(command, check=True)


def read_configuration(state):
    path = state / "worker.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def install(args, state):
    state.mkdir(parents=True, exist_ok=True)
    previous = read_configuration(state)
    url = args.url or os.getenv("NAS_COMPUTE_URL") or previous.get("NAS_COMPUTE_URL")
    url = validate_url(url or input("NAS compute URL: ").strip())
    token = os.getenv("NAS_COMPUTE_TOKEN") or previous.get("NAS_COMPUTE_TOKEN")
    if args.reset_token or not token:
        token = getpass.getpass("NAS worker token: ").strip()
    if not token or not token.isascii() or any(character.isspace() for character in token):
        raise ValueError("The NAS worker token must be nonempty ASCII without whitespace.")
    cache = Path(args.cache_dir or os.getenv("NAS_COMPUTE_CACHE") or previous.get("NAS_COMPUTE_CACHE")
                 or state / "cache").expanduser().resolve()
    cache_gib = args.cache_gib
    if cache_gib is None:
        cache_gib = int(os.getenv("NAS_CACHE_GIB") or previous.get("NAS_CACHE_GIB", "64"))
    if cache_gib <= 0:
        raise ValueError("--cache-gib must be greater than zero.")
    weights = args.clip_weights or os.getenv("NAS_CLIP_WEIGHTS") or previous.get("NAS_CLIP_WEIGHTS")
    if weights:
        weights = Path(weights).expanduser().resolve(strict=True)
        if not weights.is_file():
            raise ValueError("OpenCLIP weights must be a local file.")

    print("[1/4] Checking the NAS and media tools", flush=True)
    try:
        check_nas(url, token)
    except (OSError, URLError) as exc:
        if not args.allow_offline:
            raise ValueError(f"Cannot reach the NAS: {exc}. Use --allow-offline to configure before NAS startup.") from exc
        print(f"NAS currently unreachable: {exc}", file=sys.stderr)
    tools = find_tools()
    nvdec = supports_nvdec(tools["ffmpeg"])
    print("Video decoder: " + ("NVIDIA NVDEC" if nvdec else "software"), flush=True)
    cache.mkdir(parents=True, exist_ok=True)

    print("[2/4] Installing Python dependencies", flush=True)
    python = environment_python(state)
    if not python.is_file():
        subprocess.run([sys.executable, "-m", "venv", str(state / "venv")], check=True)
    pip = [str(python), "-m", "pip", "--disable-pip-version-check", "install"]
    if weights and nvdec:
        # PyTorch's regular Windows wheels may be CPU-only.
        subprocess.run(pip + ["--upgrade", "torch", "torchvision", "--index-url",
                             "https://download.pytorch.org/whl/cu128"], check=True)
    requirements = "requirements-vision.txt" if weights else "requirements.txt"
    subprocess.run(pip + ["-r", str(REPO / requirements)], check=True)
    subprocess.run([str(python), "-c", "import analysis, media, worker"], cwd=REPO, check=True)

    print("[3/4] Saving worker configuration", flush=True)
    config = {
        "NAS_COMPUTE_URL": url, "NAS_COMPUTE_TOKEN": token, "NAS_COMPUTE_CACHE": str(cache),
        "NAS_CACHE_GIB": str(cache_gib), "NAS_NVDEC": "1" if nvdec else "0",
        "tool_dirs": list(dict.fromkeys(str(Path(tool).parent) for tool in tools.values())),
    }
    if weights:
        config["NAS_CLIP_WEIGHTS"] = str(weights)
        for key in ("NAS_CLIP_MODEL", "NAS_CLIP_LABELS", "NAS_YOLO_WEIGHTS", "NAS_FACE_DETECTOR",
                    "NAS_FACE_RECOGNIZER", "NAS_OCR_LANGUAGES", "NAS_COMPUTE_DEVICE"):
            value = os.getenv(key) or previous.get(key)
            if value:
                config[key] = value
    atomic_write(state / "worker.json", json.dumps(config, indent=2, ensure_ascii=False).encode("utf-8"))

    if args.no_service:
        print("[4/4] Configuration saved. Run the installer with 'run' to start in the foreground.", flush=True)
    else:
        print("[4/4] Registering and starting the worker for this login account", flush=True)
        Startup(state).register()
        print(f"Worker log: {state / 'worker.log'}", flush=True)


def run_worker(args, state):
    config = read_configuration(state)
    if not config:
        raise ValueError("Run the installer before starting the worker.")
    python = environment_python(state)
    if not args.background and Path(sys.prefix).resolve() != (state / "venv").resolve():
        return subprocess.call([str(python), str(REPO / "worker_setup.py"), "run"] + (["--once"] if args.once else []))
    dirs = config.pop("tool_dirs")
    os.environ.update(config)
    os.environ["PATH"] = os.pathsep.join(dirs + [os.environ.get("PATH", "")])
    if args.background:
        handler = RotatingFileHandler(state / "worker.log", maxBytes=4 * 1024 * 1024, backupCount=3, encoding="utf-8")
        logging.basicConfig(level=logging.INFO, handlers=[handler],
                            format="%(asctime)s %(levelname)s %(message)s")
        logging.info("Starting NAS compute worker (%s)", "NVDEC" if config["NAS_NVDEC"] == "1" else "software")
    os.chdir(REPO)
    try:
        import worker

        sys.argv = ["worker.py"] + (["--once"] if args.once else [])
        worker.main()
    except Exception:
        if not args.background:
            raise
        logging.exception("Worker stopped")
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("install")
    add.add_argument("--url")
    add.add_argument("--cache-dir")
    add.add_argument("--cache-gib", type=int)
    add.add_argument("--clip-weights")
    add.add_argument("--reset-token", action="store_true")
    add.add_argument("--allow-offline", action="store_true")
    add.add_argument("--no-service", action="store_true")
    run = commands.add_parser("run")
    run.add_argument("--once", action="store_true")
    run.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    for name in ("start", "stop", "status"):
        commands.add_parser(name)
    args = parser.parse_args(sys.argv[1:] or ["install"])
    state = home_directory()
    try:
        if args.command == "install":
            install(args, state)
        elif args.command == "run":
            return run_worker(args, state)
        else:
            return getattr(Startup(state), args.command)()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"NAS worker setup: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
