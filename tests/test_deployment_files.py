"""Hosted-deployment files (Dockerfile, ignore files, pinned constraints): the image holds only the relay, nothing
sensitive can be uploaded, the pinned versions satisfy the requirements, and the relay boots from exactly the files
the Dockerfile copies. Everything is offline and local; Docker and Railway are not needed."""
import ast
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
DASHBOARD_FILES = ("streamlit_app.py", "app.py", "run.py", "twilio_voice_tab.py", "assembly_voice_tab.py")


def _copy_sources() -> list[tuple[list[str], str]]:
    copies = []
    for line in DOCKERFILE.splitlines():
        match = re.match(r"^COPY\s+(.+)$", line.strip())
        if match:
            *sources, destination = match.group(1).split()
            copies.append((sources, destination))
    return copies


def _all_sources() -> list[str]:
    return [source for sources, _ in _copy_sources() for source in sources]


def _dockerfile_env() -> dict[str, str]:
    block = re.search(r"^ENV\s+((?:.*\\\n)*.*)$", DOCKERFILE, re.M).group(1).replace("\\\n", " ")
    return dict(re.findall(r"(\w+)=(\S+)", block))


# ---------------------------------------------------------------- the Dockerfile

def test_dockerfile_uses_the_tested_python_and_the_exact_start_command():
    assert re.search(r"^FROM python:3\.12(\.\d+)?-slim\s*$", DOCKERFILE, re.M)  # the only interpreter the suite ran on
    cmd = json.loads(re.search(r"^CMD\s+(\[.*\])\s*$", DOCKERFILE, re.M).group(1))
    assert cmd == ["python", "-m", "backend.voice.relay_server"]  # exec form: SIGTERM reaches the process


def test_dockerfile_installs_the_relay_requirements_pinned_to_the_tested_versions():
    assert "pip install -r requirements-relay.txt -c constraints-relay.txt" in DOCKERFILE
    assert "requirements.txt" not in DOCKERFILE.replace("requirements-relay.txt", "")  # never the full ML/dashboard stack


def test_dockerfile_binds_publicly_and_bakes_in_no_secrets():
    env = _dockerfile_env()
    assert env["GRIDGUARD_RELAY_HOST"] == "0.0.0.0"  # reachable via the platform proxy; also means "public mode"
    for name, value in env.items():
        assert not re.search(r"(KEY|TOKEN|SECRET|PASSWORD)", name), f"{name} must come from the service variables"
    assert "GRIDGUARD_SIMULATOR_ENABLED" not in env  # left unset: the simulator is off in public mode by itself
    assert "TWILIO_PUBLIC_BASE_URL" not in env and "PORT" not in env  # supplied by the platform / the operator
    assert not re.search(r"^(ARG|ENV)\s.*(TOKEN|API_KEY)", DOCKERFILE, re.M | re.I)


def test_image_contains_no_dashboard_data_env_or_tests():
    sources = _all_sources()
    assert not set(sources) & set(DASHBOARD_FILES)
    for source in sources:
        assert not re.match(r"^(\.|\*|data|docs|tests|\.claude|\.env|scratch)", source), f"unexpected COPY source {source}"
    assert not re.search(r"^COPY\s+\.\s", DOCKERFILE, re.M), "COPY . . would pull the whole project into the image"


def _module_file(module: str):
    parts = module.split(".")
    for end in range(len(parts), 0, -1):  # longest prefix that is a real module (the rest are attribute names)
        base = ROOT.joinpath(*parts[:end])
        if base.with_suffix(".py").is_file():
            return base.with_suffix(".py")
        if (base / "__init__.py").is_file():
            return base / "__init__.py"
    return None


def _backend_imports(path: Path) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names if a.name.split(".")[0] == "backend"}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and node.module.split(".")[0] == "backend":
            found.add(node.module)
            found |= {f"{node.module}.{a.name}" for a in node.names}
    return found


def test_every_backend_module_the_relay_imports_is_copied_into_the_image():
    pending, closure = [ROOT / "backend" / "voice" / "relay_server.py"], set()
    while pending:
        path = pending.pop()
        if path in closure:
            continue
        closure.add(path)
        for module in _backend_imports(path):
            resolved = _module_file(module)
            if resolved:
                pending.append(resolved)
    sources = [s.rstrip("/") for s in _all_sources()]

    def covered(path: Path) -> bool:
        rel = path.relative_to(ROOT).as_posix()
        return any(rel == s or rel.startswith(s + "/") for s in sources)

    uncovered = sorted(p.relative_to(ROOT).as_posix() for p in closure if not covered(p))
    assert not uncovered, f"the relay imports files the Dockerfile does not copy: {uncovered}"
    assert not {p.name for p in closure} & set(DASHBOARD_FILES)


# ---------------------------------------------------------------- what may be uploaded

def _ignore_rules(name: str) -> list[str]:
    return [l.strip() for l in (ROOT / name).read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]


@pytest.mark.parametrize("name, ignore_all", [(".railwayignore", "/*"), (".dockerignore", "*")])
def test_ignore_files_are_allow_lists_for_exactly_what_the_dockerfile_copies(name, ignore_all):
    rules = _ignore_rules(name)
    assert rules[0] == ignore_all, "start by ignoring everything, then allow what is needed"
    allowed = {r[1:].lstrip("/").rstrip("/") for r in rules if r.startswith("!")}
    needed = {Path(s.rstrip("/")).parts[0] for s in _all_sources()} | {"Dockerfile"}
    assert needed <= allowed, f"{name} does not allow: {sorted(needed - allowed)}"
    assert not allowed & {"docs", "data", ".claude", "tests", "scratch", "index.html", ".env"}


@pytest.mark.skipif(shutil.which("git") is None, reason="git is needed to replay the ignore rules")
def test_railwayignore_uploads_only_the_dockerfile_sources_even_with_the_excluded_media_present(tmp_path):
    """Replays .gitignore + .railwayignore with git's own matcher on a tree that contains every unwanted file."""
    wanted = {"Dockerfile", "requirements-relay.txt", "constraints-relay.txt", "backend/__init__.py",
              "backend/llm_providers.py", "backend/token_meter.py", "backend/voice/__init__.py", "backend/voice/session.py"}
    unwanted = {"docs/images/screenshot.png", "docs/demo-assets/recording.m4a", "scratch.py",
                "scratch/notes.txt", "index.html", ".claude/settings.json", ".env", ".env.production", "server.key",
                "data/runtime/twilio_voice/live/incidents/x.json", "data/archive/old.json", "streamlit_app.py", "app.py",
                "run.py", "twilio_voice_tab.py", "README.md", "tests/test_x.py", "backend/api.py", "backend/data.py",
                "backend/voice/__pycache__/session.cpython-312.pyc", "backend/__pycache__/x.pyc", "requirements.txt"}
    for rel in wanted | unwanted:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(
        (ROOT / ".gitignore").read_text(encoding="utf-8") + "\n" + (ROOT / ".railwayignore").read_text(encoding="utf-8"),
        encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
    listed = subprocess.run(["git", "ls-files", "-o", "--exclude-standard"], cwd=tmp_path, check=True,
                            capture_output=True, text=True).stdout.splitlines()
    uploaded = {p for p in listed if p != ".gitignore"}
    assert uploaded == wanted, f"extra: {sorted(uploaded - wanted)}, missing: {sorted(wanted - uploaded)}"


# ---------------------------------------------------------------- reproducible dependencies

def test_constraints_pin_every_dependency_and_satisfy_the_relay_requirements():
    pins = {}
    for line in (ROOT / "constraints-relay.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line:
            name, _, version = line.partition("==")
            assert version and "," not in version, f"{line!r} is not an exact pin"
            assert canonicalize_name(name) not in pins, f"duplicate pin for {name}"
            pins[canonicalize_name(name)] = version
    direct = [Requirement(l.split("#")[0].strip()) for l in (ROOT / "requirements-relay.txt").read_text(encoding="utf-8").splitlines()
              if l.split("#")[0].strip()]
    assert direct, "requirements-relay.txt must list the relay's packages"
    for requirement in direct:
        pinned = pins.get(canonicalize_name(requirement.name))
        assert pinned, f"{requirement.name} is not pinned in constraints-relay.txt"
        assert requirement.specifier.contains(pinned), f"pin {requirement.name}=={pinned} violates {requirement.specifier}"
    assert not set(pins) & {"streamlit", "pandas", "numpy", "xgboost", "shap", "scikit-learn", "flask", "sqlalchemy"}


# ---------------------------------------------------------------- the relay boots from exactly the image contents

def _build_image(target: Path) -> None:
    for sources, destination in _copy_sources():
        for source in sources:
            origin = ROOT / source
            if origin.is_dir():
                shutil.copytree(origin, target / destination, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                                dirs_exist_ok=True)
            else:
                folder = target / destination if destination.endswith("/") else target
                folder.mkdir(parents=True, exist_ok=True)
                shutil.copy2(origin, folder / origin.name)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url, headers=None):
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def test_relay_starts_from_exactly_the_image_files_with_the_dashboard_and_heavy_packages_unavailable(tmp_path):
    from websockets.sync.client import connect

    image, volume, blocker = tmp_path / "app", tmp_path / "volume", tmp_path / "blocker"
    for folder in (image, volume, blocker):
        folder.mkdir()
    _build_image(image)
    assert not [f for f in DASHBOARD_FILES if (image / f).exists()] and not (image / "data").exists()
    (blocker / "sitecustomize.py").write_text(  # anything the relay should not need becomes unimportable
        "import sys\nfor n in ('pandas','numpy','sklearn','xgboost','shap','plotly','streamlit','flask','sqlalchemy',"
        "'psycopg','joblib','assemblyai','waitress','scipy','pytest','multipart'):\n    sys.modules[n] = None\n",
        encoding="utf-8")
    port, token = _free_port(), "Deployment-Test-Export-Token-0123456789abcdef"
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
    env.update(_dockerfile_env())
    env.update(GRIDGUARD_RELAY_HOST="127.0.0.1",  # the image binds 0.0.0.0; keep the test local. A public URL = public mode
               PORT=str(port), PYTHONPATH=str(blocker), TWILIO_AUTH_TOKEN="fake-token-for-deployment-test",
               TWILIO_PUBLIC_BASE_URL="https://relay-deployment-test.example", GRIDGUARD_EXPORT_TOKEN=token,
               GRIDGUARD_TWILIO_RECORDS_DIR=str(volume / "twilio_voice"), NO_PROXY="127.0.0.1,localhost",
               HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9")
    cmd = json.loads(re.search(r"^CMD\s+(\[.*\])\s*$", DOCKERFILE, re.M).group(1))
    log_path = tmp_path / "relay.log"
    with open(log_path, "w", encoding="utf-8") as log:
        process = subprocess.Popen([sys.executable, "-W", "ignore", *cmd[1:]], cwd=image, env=env, stdout=log,
                                   stderr=subprocess.STDOUT)
        try:
            base = f"http://127.0.0.1:{port}"
            for _ in range(80):
                try:
                    status, body = _get(base + "/health")
                    break
                except OSError:
                    assert process.poll() is None, f"relay exited early:\n{log_path.read_text(encoding='utf-8')}"
                    time.sleep(0.25)
            else:
                pytest.fail("relay did not start")
            assert (status, json.loads(body)) == (200, {"status": "ok"})
            with pytest.raises(Exception):  # the simulator route is not registered in public mode
                with connect(f"ws://127.0.0.1:{port}/simulator/relay", open_timeout=3):
                    pass
            auth = {"Authorization": f"Bearer {token}"}
            status, body = _get(base + "/admin/status", auth)
            assert status == 200 and json.loads(body)["simulator_route_enabled"] is False
            assert _get(base + "/admin/incidents")[0] == 401
            assert _get(base + "/admin/incidents", auth) == (200, '{"incidents":[]}')
            assert (volume / "twilio_voice" / "live" / "incidents").is_dir()  # records go to the configured volume path
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
    text = log_path.read_text(encoding="utf-8", errors="replace")
    assert "simulator route not registered" in text
    assert token not in text and "fake-token-for-deployment-test" not in text


# ---------------------------------------------------------------- the Railway guide

def test_railway_guide_matches_the_files_and_names_only_real_variables():
    guide = (ROOT / "docs" / "RAILWAY.md").read_text(encoding="utf-8")
    assert "python -m backend.voice.relay_server" in guide
    assert "requirements-relay.txt -c constraints-relay.txt" in guide
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in set(re.findall(r"\b((?:GRIDGUARD|TWILIO)_[A-Z_]+|GROQ_API_KEY)\b(?!\.md)", guide)):
        assert name in env_example, f"docs/RAILWAY.md names {name}, which is not in .env.example"
    assert "mock mode" in " ".join(guide.split())  # the deployment status is stated, not implied
