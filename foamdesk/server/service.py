"""Case and job operations behind the authenticated ZMQ boundary."""

import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from foamdesk import __version__

from . import stl
from .installer import installation_plan
from .meshing import Meshing
from .runtime import (
    ACTIVE_JOBS,
    PROTOCOL_VERSION,
    RELEASE_NAMES,
    atomic_json,
    atomic_write,
    bashrc_candidates,
    configuration,
    environment,
    find_bashrc,
    foam_environment_scope,
    run_foam,
    select_bashrc,
)

MAX_EDIT_BYTES = 2 * 1024 * 1024
TUTORIAL = "incompressibleFluid/pitzDailySteady"
OPENCFD_TUTORIAL = "incompressible/simpleFoam/pitzDaily"
GEOMETRY_FOLDERS = ("constant/geometry", "constant/triSurface")
OPERATIONS = {
    "blockMesh": ["blockMesh"],
    "snappyHexMesh": ["snappyHexMesh", "-overwrite"],
    "checkMesh": ["checkMesh"],
    "solve": ["foamRun"],
    "restart": ["foamRun"],
    "decompose": ["decomposePar", "-force"],
    "reconstruct": ["reconstructPar", "-latestTime"],
    "export": ["foamToVTK", "-latestTime", "-polyhedra", "polyhedra"],
    "postprocess": ["foamPostProcess", "-latestTime"],
}


def revision(content):
    return hashlib.sha256(content).hexdigest()


def geometric_divisions(count, previous):
    if math.prod(previous) == count:
        return previous
    axes = [i for i, divisions in enumerate(previous) if divisions > 1] or [0]
    scale = math.log(count / math.prod(previous)) / len(axes)
    grids = (
        (x, y, count // x // y)
        for x in range(1, count + 1)
        if count % x == 0
        for y in range(1, count // x + 1)
        if (count // x) % y == 0
    )
    return min(
        (grid for grid in grids if all(grid[i] == 1 for i in range(3) if i not in axes)),
        key=lambda grid: sum((math.log(grid[i] / previous[i]) - scale) ** 2 for i in axes),
    )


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
        self.histories = self.state / "history"
        self.histories.mkdir(exist_ok=True)
        self.config_path = self.state / "config.json"
        self.bashrc = find_bashrc(configuration(self.config_path).get("bashrc"))
        self._family = (None, None)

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

    def backup_path(self, case, path):
        relative = self.file_path(case, path).relative_to(self.case_path(case)).as_posix()
        return self.file_path(case, f".foamdesk-backups/{relative}.foamdesk-backup")

    def relocate_backups(self, case):
        # OpenFOAM treats ordinary backup files in a time folder as extra fields.
        root = self.case_path(case)
        for folder, directories, files in os.walk(root):
            directories[:] = [
                name
                for name in directories
                if not name.startswith(".") and not (Path(folder) / name).is_symlink()
            ]
            for name in files:
                if not name.endswith(".foamdesk-backup"):
                    continue
                old = Path(folder) / name
                if old.is_symlink():
                    continue
                original = old.relative_to(root).as_posix().removesuffix(".foamdesk-backup")
                target = self.backup_path(case, original)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    target = target.with_name(target.name + f".legacy-{uuid.uuid4().hex}")
                os.replace(old, target)

    def dispatch(self, method, params):
        methods = {
            "hello": self.hello,
            "configure": self.configure,
            "cases": self.list_cases,
            "tutorials": self.list_tutorials,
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
            "mesh_settings": lambda case: Meshing(self, case).state(),
            "save_mesh_settings": lambda case, settings: Meshing(self, case).apply(settings),
            "file_snapshot": self.file_snapshot,
            "history": self.history,
            "uploaded": self.uploaded,
            "register_geometry": self.register_geometry,
            "inspect_surface": self.inspect_surface,
            "create_background_mesh": lambda case, **params: Meshing(self, case).create_background(
                **params
            ),
        }
        if method not in methods:
            raise ValueError(f"Unknown method {method}")
        with foam_environment_scope():
            if (
                method
                in {
                    "start_job",
                    "save_file",
                    "graceful_stop",
                    "save_mesh_settings",
                    "register_geometry",
                    "create_background_mesh",
                }
                or (method == "inspect_surface" and params.get("prepare"))
                or (method == "entry" and params.get("value") is not None)
                or (method == "transfer_path" and params.get("upload"))
            ):
                with self.case_lock(params["case"]):
                    result = methods[method](**params)
            else:
                result = methods[method](**params)
        if method in {
            "save_file",
            "save_mesh_settings",
            "create_background_mesh",
            "start_job",
            "graceful_stop",
        } or (method == "entry" and params.get("value") is not None):
            detail = (
                params.get("path")
                or params.get("operation")
                or "mesh dictionaries and initial fields"
            )
            if method == "start_job" and params.get("arguments"):
                detail += " " + shlex.join(params["arguments"])
            if method == "start_job" and params.get("mesh_only"):
                detail += " (mesh only)"
            self.record_history(params["case"], f"{method}: {detail}")
        return result

    def record_history(self, case, message):
        self.case_path(case)
        with (self.histories / f"{case}.jsonl").open("a") as stream:
            stream.write(json.dumps({"time": time.time(), "message": message}) + "\n")

    def history(self, case):
        self.case_path(case)
        path = self.histories / f"{case}.jsonl"
        if not path.exists():
            return []
        from collections import deque

        with path.open() as stream:
            return [json.loads(line) for line in deque(stream, maxlen=1000)]

    def uploaded(self, case, path):
        self.transfer_path(case, path)
        self.record_history(case, f"Uploaded geometry: {path}")
        return {"saved": path}

    def surface_file(self, case, path):
        file = self.file_path(case, path)
        if (
            not stl.is_stl(file)
            or not file.is_file()
            or file.parent not in {self.file_path(case, folder) for folder in GEOMETRY_FOLDERS}
        ):
            raise ValueError("Select an STL in the case geometry folder")
        return file

    def inspect_surface(self, case, path, prepare=False, register=False, split=False):
        file = self.surface_file(case, path)
        if register and not prepare:
            raise ValueError("Prepare the STL before registering it")
        before = stl.revision(file)
        surface = stl.Surface(file, split=split)
        if stl.revision(file) != before:
            raise ValueError("The STL changed during inspection. Open it again.")
        prepared = prepare and surface.needs_preparation
        if prepared:
            self.transfer_path(case, path, upload=True)
            backup = self.backup_path(case, path)
            backup.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=backup.parent, delete=False) as stream:
                temporary = Path(stream.name)
            try:
                shutil.copy2(file, temporary)
                os.replace(temporary, backup)
            finally:
                temporary.unlink(missing_ok=True)
            surface.write(file)
            self.record_history(case, f"Prepared named STL patches: {path}")
        result = {
            **surface.summary(),
            "file": path,
            "revision": stl.revision(file) if prepared else before,
            "prepared": prepared,
        }
        if register:
            result["settings"] = self.register_surface(case, path, surface.names)
        return result

    def register_geometry(self, case, path, regions=None):
        # Keep older clients working while deriving the region list from the server file.
        return self.inspect_surface(case, path, prepare=True, register=True)["settings"]

    def register_surface(self, case, path, names):
        editor = Meshing(self, case)
        settings = editor.state()
        surface = next(item for item in settings["surfaces"] if item["file"] == path)
        surface.update(
            enabled=True, regions={name: surface["regions"].get(name, name) for name in names}
        )
        result = editor.apply(settings)
        self.record_history(case, f"Registered geometry and boundary regions: {path}")
        return result

    @contextmanager
    def case_lock(self, case):
        descriptor = os.open(self.case_path(case), os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError(
                    "This case is busy preparing a ZIP download. Try again when it finishes."
                ) from None
            yield
        finally:
            os.close(descriptor)

    def hello(self):
        # Installer configuration can change while the agent remains running.
        config = configuration(self.config_path)
        installations = []
        missing = {"found": False}
        for bashrc in bashrc_candidates(config.get("bashrc"), config.get("installations", [])):
            try:
                candidate = environment(bashrc)
            except (ValueError, subprocess.TimeoutExpired) as error:
                missing = {"found": False, "error": str(error), "bashrc": bashrc}
                continue
            if candidate["found"]:
                installations.append(candidate)
        foam = installations[0] if installations else missing
        self.bashrc = foam.get("bashrc")
        self._family = (self.bashrc, foam.get("family"))
        plans = [installation_plan(release) for release in RELEASE_NAMES]
        return {
            "protocol": PROTOCOL_VERSION,
            "build": Path(__file__).resolve().parents[2].name,
            "agent_version": __version__,
            "case_zip": True,
            "mesh_editor": True,
            "block_vertex_editing": True,
            "server_stl_inspection": True,
            "openfoam": foam,
            "installation": plans[0],
            "installation_choices": plans,
            "openfoam_installations": installations,
            "workspace": str(self.cases),
            "install_log": str(self.state / "OpenFoamInstallLog.txt"),
        }

    def configure(self, bashrc):
        candidate = Path(bashrc).expanduser().resolve()
        if not candidate.is_file() or not environment(str(candidate))["found"]:
            raise ValueError("This bashrc does not initialize a working OpenFOAM installation")
        select_bashrc(self.config_path, str(candidate))
        return self.hello()

    def list_cases(self):
        return sorted(p.name for p in self.cases.iterdir() if p.is_dir() and not p.is_symlink())

    def tutorial_root(self):
        info = environment(self.bashrc)
        if not info.get("tutorials"):
            raise ValueError(
                "Install OpenFOAM or configure its tutorial directory through etc/bashrc"
            )
        return Path(info["tutorials"]).resolve()

    def list_tutorials(self):
        root = self.tutorial_root()
        return sorted(
            path.parent.parent.relative_to(root).as_posix()
            for path in root.rglob("system/controlDict")
            if path.is_file()
        )

    def create_case(self, name, source="tutorial", tutorial=None):
        destination = self.case_path(name)
        if destination.exists():
            raise ValueError("A case with that name already exists")
        if source == "tutorial":
            root = self.tutorial_root()
            default = OPENCFD_TUTORIAL if self.uses_opencfd() else TUTORIAL
            origin = (root / (tutorial or default)).resolve()
            if not origin.is_relative_to(root):
                raise ValueError("Tutorial path escapes the installed tutorial directory")
        else:
            origin = Path(source).expanduser().resolve()
        if not (origin / "system/controlDict").is_file():
            raise ValueError("The source case must contain system/controlDict")
        temporary = Path(tempfile.mkdtemp(prefix=".case-", dir=self.cases))
        try:
            shutil.copytree(origin, temporary, dirs_exist_ok=True, symlinks=False)
            (temporary / "case.foam").write_bytes(b"")
            os.rename(temporary, destination)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
        self.record_history(name, f"Created case from {tutorial or source}")
        return self.files(name)

    def scan_case(self, case):
        root = self.case_path(case)
        if not root.is_dir():
            raise ValueError("Case directory does not exist")
        pending = [(root, "")]
        while pending:
            folder, prefix = pending.pop()
            # An external process may have moved a directory since we listed its parent.
            if folder.resolve() != folder:
                continue
            try:
                with os.scandir(folder) as directory:
                    entries = sorted(directory, key=lambda entry: entry.name)
            except OSError:
                if folder == root:
                    raise
                continue
            folders = []
            files = []
            for entry in entries:
                name = entry.name
                relative = prefix + name
                if entry.is_dir(follow_symlinks=False):
                    if not name.startswith("."):
                        folders.append((Path(entry.path), relative + "/"))
                        yield relative, None
                elif not name.startswith(".foamdesk-") and not name.endswith(".foamdesk-backup"):
                    if entry.is_file(follow_symlinks=False) or (
                        entry.is_symlink()
                        and entry.is_file()
                        and Path(entry.path).resolve().is_relative_to(root)
                    ):
                        files.append((relative, entry))
            yield from files
            pending.extend(reversed(folders))

    @staticmethod
    def describe_entries(scanned):
        result = []
        for path, entry in scanned:
            if entry is None:
                result.append({"path": path, "directory": True})
            else:
                try:
                    result.append({"path": path, "size": entry.stat().st_size})
                except FileNotFoundError:
                    continue  # The solver may delete old time files during the scan.
        return result

    def files(self, case):
        return self.describe_entries(self.scan_case(case))

    def file_snapshot(self, case, known_revision=None):
        scanned = list(self.scan_case(case))
        # Tree structure is unchanged when a solver only appends to existing files.
        stamp = revision(json.dumps([(path, entry is None) for path, entry in scanned]).encode())
        return {
            "revision": stamp,
            "entries": self.describe_entries(scanned) if stamp != known_revision else None,
        }

    def prepare_decomposition(self, case, processes):
        relative = "system/decomposeParDict"
        path = self.file_path(case, relative)
        if path.exists():
            current = self.read_file(case, relative)

            def value(key):
                try:
                    return self.entry(case, relative, key)["value"]
                except ValueError:
                    return None

            updates = {}
            if value("numberOfSubdomains") != str(processes):
                updates["numberOfSubdomains"] = str(processes)
            method = value("decomposer") or value("method")
            if method in {"simple", "hierarchical"}:
                key = next(
                    (
                        f"{group}/n"
                        for group in (method, f"{method}Coeffs", "coeffs")
                        if value(group) is not None
                    ),
                    f"{method}Coeffs/n",
                )
                divisions = re.fullmatch(
                    r"\(\s*([1-9]\d*)\s+([1-9]\d*)\s+([1-9]\d*)\s*\)", value(key) or ""
                )
                if not divisions:
                    raise ValueError(f"Set {key} to three positive integers in {relative}")
                previous = tuple(map(int, divisions.groups()))
                grid = geometric_divisions(processes, previous)
                if grid != previous:
                    updates[key] = f"({' '.join(map(str, grid))})"
            if updates:
                self.write_dictionary(case, relative, current, updates)
        else:
            self.save_file(
                case,
                relative,
                (
                    "FoamFile\n{\n    format ascii;\n    class dictionary;\n"
                    "    object decomposeParDict;\n}\n\n"
                    f"numberOfSubdomains {processes};\nmethod scotch;\n"
                ),
                None,
            )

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
                self.dictionary(temporary)
            if current is not None:
                backup = self.backup_path(case, path)
                backup.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(backup, current)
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
        if value is None:
            return {"value": self.dictionary(file, "-entry", key, "-value").strip()}
        old = self.read_file(case, path)
        if old["revision"] != expected_revision:
            raise ValueError("File changed. Reload before setting an entry.")
        return self.write_dictionary(case, path, old, {key: value})

    def uses_opencfd(self):
        if self._family[0] != self.bashrc:
            self._family = (self.bashrc, environment(self.bashrc).get("family"))
        return self._family[1] == "opencfd"

    def dictionary(self, file, *options):
        # Foundation preserves directives by default. OpenCFD expands them
        # unless asked to preserve the original source during editor writes.
        flags = ["-disableFunctionEntries"] if self.uses_opencfd() else []
        return run_foam(self.bashrc, ["foamDictionary", str(file), *flags, *options])

    def set_dictionary_entries(self, file, updates):
        if len(updates) == 1 or self.uses_opencfd():
            for key, value in updates.items():
                self.dictionary(file, "-entry", key, "-set", value)
        else:
            self.dictionary(
                file, "-set", ", ".join(f"{key}={value}" for key, value in updates.items())
            )

    def write_dictionary(self, case, path, old, updates):
        file = self.file_path(case, path)
        with tempfile.TemporaryDirectory(prefix=".foamdesk-", dir=file.parent) as directory:
            # foamDictionary writes the basename into FoamFile.object.
            temporary = Path(directory) / file.name
            temporary.write_text(old["text"])
            self.set_dictionary_entries(temporary, updates)
            return self.save_file(case, path, temporary.read_text(), old["revision"])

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
            if record["status"] not in ACTIVE_JOBS:
                self.job_record(record["id"]).with_suffix(".cancel").unlink(missing_ok=True)
        return [record for record in records if case is None or record["case"] == case]

    def start_job(
        self,
        case,
        operation,
        request_id,
        processes=None,
        arguments=None,
        fields=None,
        surface_only=False,
        result_time=None,
        function=None,
        mesh_only=False,
    ):
        job_file = self.job_record(request_id)
        if job_file.exists():
            return json.loads(job_file.read_text())
        if operation not in OPERATIONS and operation not in {"custom", "clear"}:
            raise ValueError("Unsupported job operation")
        if any(r["status"] in ACTIVE_JOBS for r in self.list_jobs(case)):
            raise ValueError("A job is already active for this case")
        self.relocate_backups(case)
        root = self.case_path(case)
        # Validate the environment before persisting a job which cannot start.
        foam = environment(self.bashrc)
        if not foam["found"]:
            raise ValueError("A working OpenFOAM installation is required")
        if not (root / "system/controlDict").exists():
            raise ValueError("The case has no controlDict")
        opencfd = foam.get("family") == "opencfd"
        self._family = (self.bashrc, foam.get("family"))
        job_cwd = root
        if operation == "clear":
            if not arguments or len(arguments) != 1:
                raise ValueError("Select the case Allclean script")
            script = self.file_path(case, arguments[0])
            if script.name.lower() != "allclean" or not script.is_file():
                raise ValueError("Select an Allclean file inside the case")
            arguments = ["bash", str(script)]
            job_cwd = script.parent
        elif operation == "custom":
            if not arguments or not all(
                isinstance(arg, str) and "\x00" not in arg for arg in arguments
            ):
                raise ValueError("Provide an executable and its arguments")
        else:
            arguments = list(OPERATIONS[operation])
        if opencfd and operation in {"solve", "restart"}:
            application = run_foam(
                self.bashrc,
                ["foamDictionary", "system/controlDict", "-entry", "application", "-value"],
                cwd=root,
            ).strip()
            if not re.fullmatch(r"[A-Za-z0-9_][\w.+-]*", application):
                raise ValueError("Set an OpenCFD solver in system/controlDict under application")
            arguments = [application]
        elif opencfd and operation == "postprocess":
            arguments[0] = "postProcess"
        elif opencfd and operation == "export":
            arguments = ["foamToVTK", "-latestTime"]
        if mesh_only:
            if operation != "export":
                raise ValueError("Mesh-only output requires the export operation")
            arguments = ["foamToVTK", "-constant", "-noZero", "-time", "0"]
            arguments += (
                ["-no-fields", "-no-lagrangian"]
                if opencfd
                else ["-fields", "()", "-noFunctionObjects", "-polyhedra", "polyhedra"]
            )
        if operation in {"export", "postprocess"} and not mesh_only:
            if fields:
                if not all(
                    isinstance(field, str) and re.fullmatch(r"[\w.]+", field) for field in fields
                ):
                    raise ValueError("Result fields must be field names separated by spaces")
                arguments += ["-fields", "(" + " ".join(fields) + ")"]
            if surface_only and operation == "export":
                arguments.append("-no-internal" if opencfd else "-noInternal")
        count = 1 if processes is None else int(processes)
        if not 1 <= count <= 256:
            raise ValueError("CPU count must be between 1 and 256")
        if operation in {"postprocess", "export"} and result_time is not None and not mesh_only:
            if (
                not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", result_time)
                or not self.file_path(case, result_time).is_dir()
            ):
                raise ValueError("Select an existing simulation time folder")
            arguments[1:2] = ["-time", result_time]
        if operation == "postprocess" and function:
            arguments += ["-func", function]
        before = []
        if mesh_only and any(
            path.is_dir() and re.fullmatch(r"processors?\d+(?:_\d+-\d+)?", path.name)
            for path in root.glob("processor*")
        ):
            mesh_times = ["-constant", "-noZero", "-time", "0"]
            before.append(
                ["reconstructParMesh", *mesh_times]
                if opencfd
                else ["reconstructPar", *mesh_times, "-noFields", "-noLagrangian", "-noSets"]
            )
        if operation == "decompose" and processes is not None:
            if count < 2:
                raise ValueError("Select at least two CPUs to decompose a case")
            self.prepare_decomposition(case, count)
        elif count > 1 and operation in {"solve", "restart", "snappyHexMesh", "checkMesh"}:
            partitions = {
                p.name
                for p in root.glob("processor*")
                if p.is_dir() and re.fullmatch(r"processors?\d+(?:_\d+-\d+)?", p.name)
            }
            if (
                partitions
                and partitions != {f"processor{i}" for i in range(count)}
                and not all(
                    re.fullmatch(rf"processors{count}(?:_\d+-\d+)?", name) for name in partitions
                )
            ):
                raise ValueError(
                    "Existing partitions do not match the CPU count. Reconstruct any results you need, then run decompose with the new count."
                )
            self.prepare_decomposition(case, count)
            if not partitions:
                before.append(["decomposePar"])
            arguments = ["mpirun", "-np", str(count), *arguments, "-parallel"]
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
            "before": before,
            "cpus": count,
            "mesh_only": mesh_only,
            "bashrc": self.bashrc,
            "cwd": str(job_cwd),
            "case_root": str(root),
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
        size = 0
        if path.exists():
            with path.open("rb") as stream:
                size = os.fstat(stream.fileno()).st_size
                offset = min(max(0, int(offset)), size)
                stream.seek(offset)
                data = stream.read(65536)
        return {
            "job": record,
            "offset": offset + len(data),
            "text": data.decode(errors="replace"),
            "more": offset + len(data) < size,
            "done": record["status"] not in ACTIVE_JOBS and offset + len(data) >= size,
        }

    def cancel(self, job):
        record = self.job_record(job)
        if json.loads(record.read_text())["status"] not in ACTIVE_JOBS:
            return {"requested": False}
        marker = record.with_suffix(".cancel")
        marker.touch()
        if json.loads(record.read_text())["status"] not in ACTIVE_JOBS:
            marker.unlink(missing_ok=True)
            return {"requested": False}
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

    def transfer_path(self, case, path, upload=False, expected_surface_revision=None):
        file = self.file_path(case, path)
        if not upload and path == "foamdesk-export.zip":
            exports = [record for record in self.list_jobs(case) if record["operation"] == "export"]
            if exports and exports[0]["status"] != "completed":
                raise ValueError(
                    "The latest export has not completed successfully. Check its job status."
                )
        if upload:
            if any(record["status"] in ACTIVE_JOBS for record in self.list_jobs(case)):
                raise ValueError("Wait for the active case operation before uploading geometry")
            if not any(
                file.is_relative_to(self.file_path(case, folder)) for folder in GEOMETRY_FOLDERS
            ):
                raise ValueError(
                    "Geometry uploads belong in constant/geometry or constant/triSurface"
                )
            if expected_surface_revision and (
                not file.is_file() or stl.revision(file) != expected_surface_revision
            ):
                raise ValueError("The STL changed on the server. Open it again before editing.")
            file.parent.mkdir(parents=True, exist_ok=True)
        elif not file.is_file():
            raise ValueError("Download file does not exist")
        return {"path": str(file)}
