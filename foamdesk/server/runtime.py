"""OpenFOAM discovery and commands, isolated from the desktop dependencies."""

import glob
import json
import os
import shlex
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

TARGET_RELEASE = "14"
RELEASE_NAMES = {"14": "OpenFOAM 14 (Foundation)", "v2606": "OpenFOAM v2606 (OpenCFD)"}
PROTOCOL_VERSION = 1
AUTH_PROMPT = "FOAMDESK_SUDO_PASSWORD_REQUIRED"
ACTIVE_JOBS = {"queued", "running"}
_foam_environments = ContextVar("foam_environments", default=None)


def atomic_json(path, value):
    atomic_write(Path(path), json.dumps(value, indent=2).encode())


def atomic_write(path, content):
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(prefix=".foamdesk-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def bashrc_candidates(configured=None, registered=()):
    candidates = [configured, *registered, os.environ.get("FOAMDESK_BASHRC")]
    project = os.environ.get("WM_PROJECT_DIR")
    if project:
        candidates.append(str(Path(project) / "etc/bashrc"))
    candidates += [
        "/opt/openfoam14/etc/bashrc",
        str(Path.home() / "OpenFOAM/OpenFOAM-14/etc/bashrc"),
    ]
    candidates += sorted(glob.glob("/usr/lib/openfoam/*/etc/bashrc"), reverse=True)
    candidates += sorted(glob.glob("/opt/openfoam*/etc/bashrc"), reverse=True)
    candidates += sorted((Path.home() / "OpenFOAM").glob("OpenFOAM-*/etc/bashrc"))
    seen = set()
    for candidate in candidates:
        if candidate and Path(candidate).expanduser().is_file():
            path = str(Path(candidate).expanduser().resolve())
            if path not in seen:
                seen.add(path)
                yield path


def find_bashrc(configured=None):
    return next(bashrc_candidates(configured), None)


def configuration(path):
    return json.loads(path.read_text()) if path.exists() else {}


def select_bashrc(path, bashrc):
    settings = configuration(path)
    settings["installations"] = list(
        dict.fromkeys(
            item
            for item in [*settings.get("installations", []), settings.get("bashrc"), bashrc]
            if item
        )
    )
    settings["bashrc"] = bashrc
    atomic_json(path, settings)


def foam_family(version):
    # OpenCFD versions are named for their release year and month (e.g. v2606).
    number = (version or "").removeprefix("v")
    return "opencfd" if len(number) == 4 and number.isdigit() else "foundation"


def foam_command(bashrc, arguments):
    if not bashrc:
        raise ValueError("OpenFOAM was not found. Install it or configure its etc/bashrc path.")
    # Arguments remain separate shell words, including arbitrary dictionary values.
    command = (
        "export HWLOC_COMPONENTS=-gl; "
        f"source {shlex.quote(bashrc)} >/dev/null || exit $?; "
        'exec "$@"'
    )
    return ["bash", "-c", command, "foamdesk", *map(str, arguments)]


@contextmanager
def foam_environment_scope():
    """Reuse setup within an RPC without retaining site configuration between requests."""
    token = _foam_environments.set({})
    try:
        yield
    finally:
        _foam_environments.reset(token)


def _foam_environment(bashrc, cwd=None):
    environments = _foam_environments.get()
    key = (bashrc, os.path.abspath(cwd or os.getcwd()))
    if environments is not None and key in environments:
        return environments[key]
    result = subprocess.run(
        foam_command(bashrc, ["env", "-0"]),
        cwd=cwd,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        raise ValueError(os.fsdecode(result.stderr)[-12000:])
    values = dict(os.fsdecode(entry).split("=", 1) for entry in result.stdout.split(b"\0") if entry)
    if environments is not None:
        environments[key] = values
    return values


def run_foam(bashrc, arguments, cwd=None):
    env = None
    if arguments[0] == "foamDictionary" and _foam_environments.get() is not None:
        env = _foam_environment(bashrc, cwd)
        command = list(map(str, arguments))
    else:
        command = foam_command(bashrc, arguments)
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        raise ValueError((result.stderr + result.stdout)[-12000:])
    return result.stdout


def environment(bashrc):
    if not bashrc:
        return {"found": False, "target": TARGET_RELEASE}
    env = _foam_environment(bashrc)
    version = env.get("WM_PROJECT_VERSION")
    family = foam_family(version)
    path = env.get("PATH", os.defpath)
    executable = shutil.which("foamRun", path=path)
    mesh = shutil.which("blockMesh", path=path)
    dictionary = shutil.which("foamDictionary", path=path)
    return {
        "version": version,
        "family": family,
        "tutorials": env.get("FOAM_TUTORIALS"),
        "project": env.get("WM_PROJECT_DIR"),
        "foamRun": executable,
        "blockMesh": mesh,
        "found": bool(mesh and dictionary) if family == "opencfd" else bool(executable),
        "bashrc": bashrc,
        "target": TARGET_RELEASE,
    }
