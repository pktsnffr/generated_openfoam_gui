"""Case and job operations behind the authenticated ZMQ boundary."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from .installer import installation_plan
from .runtime import (
    PROTOCOL_VERSION,
    atomic_json,
    atomic_write,
    environment,
    find_bashrc,
    run_foam,
)

MAX_EDIT_BYTES = 2 * 1024 * 1024
OPERATIONS = {
    "blockMesh": ["blockMesh"],
    "snappyHexMesh": ["snappyHexMesh", "-overwrite"],
    "checkMesh": ["checkMesh"],
    "solve": ["foamRun"],
    "restart": ["foamRun"],
    "decompose": ["decomposePar", "-force"],
    "reconstruct": ["reconstructPar", "-latestTime"],
    "export": ["foamToVTK", "-latestTime"],
    "postprocess": ["foamPostProcess", "-latestTime"],
}


def revision(content):
    return hashlib.sha256(content).hexdigest()


def validate_delimiters(text):
    # foamDictionary tolerates some unfinished dictionaries at EOF. Check those
    # before invoking it, while preserving quoted text, comments and directives.
    tokens = re.compile(
        r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[{}()\[\]]""", re.DOTALL
    )
    stack = []
    pairs = {"}": "{", ")": "(", "]": "["}
    for match in tokens.finditer(text):
        token = match[0]
        if len(token) != 1:
            continue
        if token in "{([":
            stack.append(token)
        elif not stack or stack.pop() != pairs[token]:
            raise ValueError("Unbalanced dictionary delimiters")
    if stack:
        raise ValueError("Unclosed dictionary delimiter")


class Service:
    def __init__(self, state_dir):
        self.state = Path(state_dir).expanduser().resolve()
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cases = self.state / "cases"
        self.jobs = self.state / "jobs"
        self.cases.mkdir(exist_ok=True)
        self.jobs.mkdir(exist_ok=True)
        self.config_path = self.state / "config.json"
        self.config = json.loads(self.config_path.read_text()) if self.config_path.exists() else {}
        self.bashrc = find_bashrc(self.config.get("bashrc"))

    def case_path(self, name):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", name):
            raise ValueError("Use letters, numbers, underscores, dots and hyphens for case names")
        path = (self.cases / name).resolve()
        if path.parent != self.cases:
            raise ValueError("Case path escapes the workspace")
        return path

    def file_path(self, case, relative):
        root = self.case_path(case)
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or path == root:
            raise ValueError("File path escapes the case")
        return path

    def dispatch(self, method, params):
        methods = {
            "hello": self.hello,
            "configure": self.configure,
            "cases": self.list_cases,
            "create_case": self.create_case,
            "files": self.files,
            "read_file": self.read_file,
            "save_file": self.save_file,
            "entry": self.entry,
            "start_job": self.start_job,
            "jobs": self.list_jobs,
            "watch": self.watch,
            "cancel": self.cancel,
            "graceful_stop": self.graceful_stop,
            "transfer_path": self.transfer_path,
            "tail_file": self.tail_file,
        }
        if method not in methods:
            raise ValueError(f"Unknown method {method}")
        return methods[method](**params)

    def hello(self):
        # Installer configuration can change while the agent remains running.
        if self.config_path.exists():
            self.config = json.loads(self.config_path.read_text())
        self.bashrc = find_bashrc(self.config.get("bashrc"))
        try:
            foam = environment(self.bashrc)
        except (ValueError, subprocess.TimeoutExpired) as error:
            foam = {"found": False, "error": str(error), "bashrc": self.bashrc}
        return {
            "protocol": PROTOCOL_VERSION,
            "build": Path(__file__).resolve().parents[2].name,
            "openfoam": foam,
            "installation": installation_plan(),
            "workspace": str(self.cases),
            "install_log": str(self.state / "OpenFoamInstallLog.txt"),
        }

    def configure(self, bashrc):
        candidate = Path(bashrc).expanduser().resolve()
        if not candidate.is_file() or not environment(str(candidate))["found"]:
            raise ValueError("This bashrc does not initialize a working foamRun command")
        self.config = {"bashrc": str(candidate)}
        atomic_json(self.config_path, self.config)
        return self.hello()

    def list_cases(self):
        return sorted(p.name for p in self.cases.iterdir() if p.is_dir() and not p.is_symlink())

    def create_case(self, name, source="tutorial"):
        destination = self.case_path(name)
        if destination.exists():
            raise ValueError("A case with that name already exists")
        if source == "tutorial":
            info = environment(self.bashrc)
            if not info["found"]:
                raise ValueError("Install OpenFOAM before copying its tutorial")
            origin = Path(info["tutorials"]) / "incompressibleFluid/pitzDailySteady"
        else:
            origin = Path(source).expanduser().resolve()
        if not (origin / "system/controlDict").is_file():
            raise ValueError("The source case must contain system/controlDict")
        temporary = Path(tempfile.mkdtemp(prefix=".case-", dir=self.cases))
        try:
            shutil.copytree(origin, temporary, dirs_exist_ok=True, symlinks=False)
            os.rename(temporary, destination)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        return self.files(name)

    def files(self, case):
        root = self.case_path(case)
        result = []
        for folder, directories, filenames in os.walk(root, followlinks=False):
            directories[:] = sorted(d for d in directories if not d.startswith("."))
            for filename in sorted(filenames):
                path = Path(folder) / filename
                if (
                    path.is_symlink()
                    or filename.startswith(".foamdesk-")
                    or filename.endswith(".foamdesk-backup")
                ):
                    continue
                result.append({"path": str(path.relative_to(root)), "size": path.stat().st_size})
                if len(result) > 20000:
                    raise ValueError(
                        "Case contains over 20,000 files. Use a smaller imported case."
                    )
        return result

    def read_file(self, case, path):
        file = self.file_path(case, path)
        if file.stat().st_size > MAX_EDIT_BYTES:
            raise ValueError("This file exceeds the 2 MiB text editor limit. Download it instead.")
        content = file.read_bytes()
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Binary data can be downloaded and visualized locally") from None
        if "\x00" in text:
            raise ValueError("Binary data can be downloaded and visualized locally")
        return {"text": text, "revision": revision(content)}

    def save_file(self, case, path, text, expected_revision, validate=True):
        file = self.file_path(case, path)
        content = text.encode("utf-8")
        if len(content) > MAX_EDIT_BYTES:
            raise ValueError("File exceeds the text editor limit")
        current = file.read_bytes() if file.exists() else None
        actual_revision = revision(current) if current is not None else None
        if actual_revision != expected_revision:
            raise ValueError("File changed on the server. Reload before saving.")
        file.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=".foamdesk-", dir=file.parent)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
            if validate:
                validate_delimiters(text)
                # Foundation 14 preserves function entries unless -expand is requested.
                run_foam(self.bashrc, ["foamDictionary", str(temporary)])
            if current is not None:
                atomic_write(file.with_name(file.name + ".foamdesk-backup"), current)
                temporary.chmod(file.stat().st_mode & 0o777)
            os.replace(temporary, file)
        finally:
            temporary.unlink(missing_ok=True)
        return {"text": text, "revision": revision(content)}

    def entry(self, case, path, key, value=None, expected_revision=None):
        if not key or key.startswith("-"):
            raise ValueError(
                "Provide a dictionary entry, for example endTime or SIMPLE/nNonOrthogonalCorrectors"
            )
        file = self.file_path(case, path)
        arguments = ["foamDictionary", str(file), "-entry", key]
        if value is None:
            return {"value": run_foam(self.bashrc, [*arguments, "-value"]).strip()}
        old = self.read_file(case, path)
        if old["revision"] != expected_revision:
            raise ValueError("File changed. Reload before setting an entry.")
        with tempfile.TemporaryDirectory(prefix=".foamdesk-", dir=file.parent) as directory:
            # foamDictionary writes the basename into FoamFile.object.
            temporary = Path(directory) / file.name
            temporary.write_text(old["text"])
            arguments[1] = str(temporary)
            run_foam(self.bashrc, [*arguments, "-set", value])
            return self.save_file(case, path, temporary.read_text(), expected_revision)

    def job_record(self, job):
        return self.jobs / (str(uuid.UUID(job)) + ".json")

    def list_jobs(self, case=None):
        records = [json.loads(p.read_text()) for p in self.jobs.glob("*.json")]
        records.sort(key=lambda record: record["created"], reverse=True)
        for record in records:
            if record["status"] == "running":
                try:
                    os.kill(record["worker_pid"], 0)
                except ProcessLookupError:
                    latest = json.loads(self.job_record(record["id"]).read_text())
                    if latest["status"] == "running":
                        latest.update(
                            status="interrupted", error="Job supervisor stopped unexpectedly"
                        )
                        atomic_json(self.job_record(record["id"]), latest)
                    record.update(latest)
            elif record["status"] == "queued" and time.time() - record["created"] > 30:
                record.update(status="interrupted", error="Job supervisor failed to initialize")
                atomic_json(self.job_record(record["id"]), record)
        return [record for record in records if case is None or record["case"] == case]

    def start_job(
        self,
        case,
        operation,
        request_id,
        processes=1,
        arguments=None,
        fields=None,
        surface_only=False,
    ):
        job_file = self.job_record(request_id)
        if job_file.exists():
            return json.loads(job_file.read_text())
        if operation not in OPERATIONS and operation != "custom":
            raise ValueError("Unsupported job operation")
        if any(r["status"] in {"queued", "running"} for r in self.list_jobs(case)):
            raise ValueError("A job is already active for this case")
        if operation == "custom":
            if not arguments or not all(
                isinstance(arg, str) and "\x00" not in arg for arg in arguments
            ):
                raise ValueError("Provide an executable and its arguments")
        else:
            arguments = list(OPERATIONS[operation])
        if operation == "export":
            if fields:
                if not all(
                    isinstance(field, str) and re.fullmatch(r"[\w.]+", field) for field in fields
                ):
                    raise ValueError("Export fields must be field names separated by spaces")
                arguments += ["-fields", "(" + " ".join(fields) + ")"]
            if surface_only:
                arguments.append("-noInternal")
        processes = int(processes)
        if not 1 <= processes <= 256:
            raise ValueError("MPI process count must be between 1 and 256")
        if processes > 1 and operation in {"solve", "restart", "snappyHexMesh"}:
            count = run_foam(
                self.bashrc,
                [
                    "foamDictionary",
                    "system/decomposeParDict",
                    "-entry",
                    "numberOfSubdomains",
                    "-value",
                ],
                cwd=self.case_path(case),
            )
            if int(count.strip()) != processes:
                raise ValueError("MPI rank count must match numberOfSubdomains in decomposeParDict")
            arguments = ["mpirun", "-np", str(processes), *arguments, "-parallel"]
        # Validate the environment before persisting a job which cannot start.
        if not environment(self.bashrc)["found"]:
            raise ValueError("A working OpenFOAM installation is required")
        root = self.case_path(case)
        if not (root / "system/controlDict").exists():
            raise ValueError("The case has no controlDict")
        if operation == "restart":
            for key, value in [("startFrom", "latestTime"), ("stopAt", "endTime")]:
                current = self.read_file(case, "system/controlDict")
                self.entry(case, "system/controlDict", key, value, current["revision"])
        record = {
            "id": str(uuid.UUID(request_id)),
            "case": case,
            "operation": operation,
            "status": "queued",
            "created": time.time(),
            "arguments": arguments,
            "bashrc": self.bashrc,
            "cwd": str(root),
            "log": str(self.jobs / f"{request_id}.log"),
        }
        atomic_json(job_file, record)
        package_root = str(Path(__file__).resolve().parents[2])
        try:
            subprocess.Popen(
                [sys.executable, "-m", "foamdesk.server.worker", str(job_file)],
                cwd=package_root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            record.update(status="failed", error=str(error))
            atomic_json(job_file, record)
            raise
        return record

    def watch(self, job, offset=0):
        record = json.loads(self.job_record(job).read_text())
        path = Path(record["log"])
        data = b""
        if path.exists():
            with path.open("rb") as stream:
                offset = min(max(0, int(offset)), path.stat().st_size)
                stream.seek(offset)
                data = stream.read(65536)
        return {"job": record, "offset": offset + len(data), "text": data.decode(errors="replace")}

    def cancel(self, job):
        record = self.job_record(job)
        record.with_suffix(".cancel").touch()
        return {"requested": True}

    def tail_file(self, case, path, offset=0):
        file = self.file_path(case, path)
        with file.open("rb") as stream:
            size = file.stat().st_size
            reset = int(offset) > size
            offset = 0 if reset else max(0, int(offset))
            stream.seek(offset)
            chunk = stream.read(65536)
        return {
            "offset": offset + len(chunk),
            "text": chunk.decode(errors="replace"),
            "reset": reset,
        }

    def graceful_stop(self, case):
        current = self.read_file(case, "system/controlDict")
        return self.entry(case, "system/controlDict", "stopAt", "writeNow", current["revision"])

    def transfer_path(self, case, path, upload=False):
        file = self.file_path(case, path)
        if not upload and path == "foamdesk-export.zip":
            exports = [record for record in self.list_jobs(case) if record["operation"] == "export"]
            if exports and exports[0]["status"] != "completed":
                raise ValueError(
                    "The latest export has not completed successfully. Check its job status."
                )
        if upload:
            # Geometry uploads are confined to triSurface and never overwrite case dictionaries.
            surface = self.file_path(case, "constant/triSurface")
            if not file.is_relative_to(surface):
                raise ValueError("Geometry uploads belong in constant/triSurface")
            file.parent.mkdir(parents=True, exist_ok=True)
        elif not file.is_file():
            raise ValueError("Download file does not exist")
        return {"path": str(file)}
