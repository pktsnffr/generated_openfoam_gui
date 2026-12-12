"""OpenFOAM discovery and commands, isolated from the desktop dependencies."""

import glob
import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path

TARGET_RELEASE = "14"
PROTOCOL_VERSION = 1
AUTH_PROMPT = "FOAMDESK_SUDO_PASSWORD_REQUIRED"
ACTIVE_JOBS = {"queued", "running"}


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


def find_bashrc(configured=None):
    candidates = [configured, os.environ.get("FOAMDESK_BASHRC")]
    project = os.environ.get("WM_PROJECT_DIR")
    if project:
        candidates.append(str(Path(project) / "etc/bashrc"))
    candidates += [
        "/opt/openfoam14/etc/bashrc",
        str(Path.home() / "OpenFOAM/OpenFOAM-14/etc/bashrc"),
    ]
    candidates += sorted(glob.glob("/usr/lib/openfoam/*/etc/bashrc"), reverse=True)
    candidates += sorted(glob.glob("/opt/openfoam*/etc/bashrc"), reverse=True)
    for candidate in candidates:
        if candidate and Path(candidate).expanduser().is_file():
            return str(Path(candidate).expanduser().resolve())
    return None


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


def run_foam(bashrc, arguments, cwd=None):
    result = subprocess.run(
        foam_command(bashrc, arguments),
        cwd=cwd,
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
    # Python emits JSON after OpenFOAM has initialized its environment.
    script = (
        "import json,os,shutil; print(json.dumps({"
        "'version':os.getenv('WM_PROJECT_VERSION'),"
        "'tutorials':os.getenv('FOAM_TUTORIALS'),"
        "'project':os.getenv('WM_PROJECT_DIR'),"
        "'foamRun':shutil.which('foamRun')}))"
    )
    result = json.loads(run_foam(bashrc, ["python3", "-c", script]))
    result.update(found=bool(result["foamRun"]), bashrc=bashrc, target=TARGET_RELEASE)
    return result
