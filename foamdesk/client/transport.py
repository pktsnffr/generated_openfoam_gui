"""SSH deployment and serialized ZMQ requests on a dedicated asyncio thread."""

import asyncio
import gzip
import hashlib
import json
import posixpath
import re
import shlex
import sys
import uuid
import warnings
import zipfile
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

import asyncssh
import zmq
import zmq.asyncio
from PySide6.QtCore import QThread, Signal

from foamdesk import __version__
from foamdesk.server.runtime import ACTIVE_JOBS, AUTH_PROMPT, PROTOCOL_VERSION

PROFILE_FIELDS = ("host", "port", "user", "key")
VTK_COLLECTIONS = {".vtm", ".pvd", ".pvtu", ".pvtp", ".pvts", ".pvtr", ".pvti"}


class Remote(QThread):
    connected = Signal(dict)
    result = Signal(str, object)
    error = Signal(str)
    output = Signal(str)
    prompt = Signal(str, str, bool)
    disconnected = Signal()

    def __init__(self, settings, local_state):
        super().__init__()
        self.settings = settings.copy()
        self.local_state = Path(local_state)
        self.loop = None
        self.session_task = None
        self.connection = None
        self.sftp = None
        self.socket = None
        self.forward = None
        self.secret = None
        self.endpoint = None
        self.context = None
        self.stopping = False
        self.requests = set()

    def run(self):
        if sys.platform == "win32":
            # PyZMQ announces the expected Tornado bridge for the default Windows loop.
            warnings.filterwarnings(
                "ignore",
                message=(
                    r"^Proactor event loop does not implement add_reader family of methods required "
                    r"for zmq\. Registering an additional selector thread for add_reader support "
                    r"via tornado\."
                ),
                category=RuntimeWarning,
            )
        try:
            asyncio.run(self.session())
        except asyncio.CancelledError:
            pass

    async def ask(self, title, message, password=False):
        self.secret = asyncio.get_running_loop().create_future()
        self.prompt.emit(title, message, password)
        try:
            return await self.secret
        finally:
            self.secret = None

    def answer(self, value):
        prompt = self.secret
        if self.loop and self.loop.is_running() and prompt:

            def finish():
                if not prompt.done():
                    prompt.set_result(value)

            self.loop.call_soon_threadsafe(finish)

    async def verify_host(self, host, port):
        key = await asyncio.wait_for(asyncssh.get_server_host_key(host, port=port), 30)
        if key is None:
            raise ValueError("SSH server did not provide a host key")
        public = key.export_public_key().decode().strip()
        pins_file = self.local_state / "hosts.json"
        pins = json.loads(pins_file.read_text()) if pins_file.exists() else {}
        identity = f"{host}:{port}"
        previous = pins.get(identity)
        if previous and previous != public:
            raise ValueError(
                "SSH host key changed. Verify the server identity before updating hosts.json."
            )
        trusted = previous == public
        user_hosts = Path.home() / ".ssh/known_hosts"
        if user_hosts.exists() and not trusted:
            matches = asyncssh.read_known_hosts(str(user_hosts)).match(host, "", port)
            known_keys, _, revoked = matches[:3]
            if key in revoked or (known_keys and key not in known_keys):
                raise ValueError("SSH host key conflicts with your known_hosts file")
            trusted = key in known_keys
        if not trusted:
            accepted = await self.ask(
                "Trust SSH server",
                f"{host}:{port}\nHost key fingerprint\n{key.get_fingerprint()}\n\nTrust this server?",
            )
            if accepted != "yes":
                raise ValueError("SSH server trust was declined")
        pins[identity] = public
        self.local_state.mkdir(parents=True, exist_ok=True)
        pins_file.write_text(json.dumps(pins, indent=2))
        return key

    async def session(self):
        self.loop = asyncio.get_running_loop()
        self.session_task = asyncio.current_task()
        self.lock = asyncio.Lock()
        password = self.settings.pop("password", None)
        passphrase = self.settings.pop("passphrase", None)
        stage = "SSH connection"
        try:
            if self.stopping:
                return
            host, port = self.settings["host"], self.settings["port"] or ()
            key = await self.verify_host(host, port)
            options = {
                "port": port,
                "known_hosts": ([key], [], []),
                "keepalive_interval": 15,
                "connect_timeout": 30,
            }
            options.update(
                {
                    key: value
                    for key, value in (
                        ("username", self.settings.get("user")),
                        ("password", password),
                        ("passphrase", passphrase),
                    )
                    if value
                }
            )
            if self.settings.get("key"):
                options["client_keys"] = [str(Path(self.settings["key"]).expanduser())]
            self.connection = await asyncssh.connect(host, **options)
            del password, passphrase, options
            stage = "Opening SSH file transfer"
            self.sftp = await self.connection.start_sftp_client()
            self.state = await self.sftp.realpath(".") + "/.local/share/foamdesk"
            stage = "Deploying remote agent"
            self.agent_info = await self.deploy()
            self.connected.emit(self.agent_info)
            await self.connection.wait_closed()
        except Exception as error:
            self.error.emit(f"{stage}: {str(error) or type(error).__name__}")
        finally:
            self.stopping = True
            tasks = tuple(self.requests)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.detach()
            if self.context:
                self.context.term()
            try:
                if self.sftp:
                    self.sftp.exit()
                    await self.sftp.wait_closed()
            finally:
                try:
                    if self.connection:
                        self.connection.close()
                        await self.connection.wait_closed()
                finally:
                    self.disconnected.emit()

    async def stream(self, command):
        async with self.connection.create_process(command, stderr=asyncssh.STDOUT) as process:
            pending = ""
            try:
                while chunk := await process.stdout.read(4096):
                    self.output.emit(chunk)
                    pending += chunk
                    while AUTH_PROMPT in pending:
                        pending = pending.split(AUTH_PROMPT, 1)[1]
                        answer = await self.ask(
                            "Server authentication", "Remote sudo password", True
                        )
                        if answer is None:
                            raise ValueError("Installation authentication was cancelled")
                        process.stdin.write(answer + "\n")
                        answer = None
                    pending = pending[-len(AUTH_PROMPT) :]
                result = await process.wait()
            finally:
                if process.exit_status is None:
                    process.terminate()
        if result.exit_status:
            raise ValueError(f"Remote command failed ({result.exit_status}). See the log output.")

    async def deploy(self):
        package = Path(__file__).resolve().parents[1]
        files = [package / "__init__.py", *sorted((package / "server").glob("*.py"))]
        digest = hashlib.sha256(
            b"".join(p.name.encode() + p.read_bytes() for p in files)
        ).hexdigest()[:16]
        endpoint_path = self.state + "/endpoint.json"
        if self.context is None or self.context.closed:
            self.context = zmq.asyncio.Context()
        previous = await self.probe(endpoint_path)
        if previous:
            version = previous.get("agent_version", "0.1.0")
            if previous["build"] == digest or tuple(map(int, version.split("."))) >= tuple(
                map(int, __version__.split("."))
            ):
                return self.use_agent(previous)
            if await self.active_jobs():
                return self.defer_upgrade(previous)

        self.use_release(digest)
        await self.prepare_payload(package, files)
        if previous:
            # Legacy agents ignore require_idle. Check again before asking them to stop.
            if (
                await self.active_jobs()
                or not (await self.rpc("shutdown", require_idle=True))["stopping"]
            ):
                return self.defer_upgrade(previous)
            self.detach()
            await self.wait_agent_lock()
            if "agent_version" not in previous and await self.legacy_job_started():
                self.use_release(previous["build"])
                info = await self.start_agent(endpoint_path, previous["build"])
                return self.defer_upgrade(info)
            self.output.emit(f"Updating the remote agent to {__version__}…\n")
        return await self.start_agent(endpoint_path, digest)

    def use_release(self, build):
        if not re.fullmatch(r"[0-9a-f]{16}", build):
            raise ValueError("Agent is outside a managed FoamDesk release")
        self.release = self.state + "/releases/" + build
        self.python = self.release + "/.venv/bin/python"

    def use_agent(self, agent):
        self.use_release(agent["build"])
        return agent

    async def active_jobs(self):
        return any(job["status"] in ACTIVE_JOBS for job in await self.rpc("jobs"))

    def defer_upgrade(self, agent):
        self.output.emit(
            "Remote agent update deferred while server jobs are active. Reconnect when idle.\n"
        )
        return self.use_agent(agent)

    async def wait_agent_lock(self):
        script = "import fcntl,sys; lock=open(sys.argv[1],'a'); fcntl.flock(lock, fcntl.LOCK_EX)"
        await self.connection.run(
            shlex.join([self.python, "-c", script, self.state + "/agent.lock"]),
            check=True,
            timeout=10,
        )

    async def legacy_job_started(self):
        # Check the durable queue after the stopped legacy agent can no longer accept work.
        script = (
            "import sys; from foamdesk.server.service import Service, ACTIVE_JOBS; "
            "sys.exit(75 if any(job['status'] in ACTIVE_JOBS for job in Service(sys.argv[1]).list_jobs()) else 0)"
        )
        result = await self.connection.run(
            f"cd {shlex.quote(self.release)} && exec "
            + shlex.join([self.python, "-c", script, self.state]),
            check=False,
            timeout=15,
        )
        return result.exit_status != 0

    async def prepare_payload(self, package, files):
        preflight = await self.connection.run(
            "python3 -c "
            + shlex.quote(
                "import sys; sys.exit(not (sys.platform == 'linux' and sys.version_info >= (3,10)))"
            ),
            check=False,
        )
        if preflight.exit_status:
            raise ValueError("The remote agent requires Linux with Python 3.10 or newer.")
        remote_package = self.release + "/foamdesk"
        self.output.emit("Checking remote agent files…\n")
        await self.sftp.makedirs(remote_package + "/server", exist_ok=True)
        for file in files:
            await self.upload(
                file, f"{remote_package}/{file.relative_to(package).as_posix()}", replace=False
            )
        ready = await self.connection.run(
            shlex.join([self.python, "-c", "import zmq"]), check=False
        )
        if ready.exit_status:
            self.output.emit("Preparing the remote Python agent…\n")
            venv = shlex.quote(self.release + "/.venv")
            bootstrap = (
                "set -e\n"
                f"if {shlex.quote(self.python)} -c 'import zmq' 2>/dev/null; then exit 0; fi\n"
                f"if ! python3 -m venv {venv}; then\n"
                "if ! command -v apt-get >/dev/null; then\n"
                "  echo 'Install venv support for the remote python3 interpreter.' >&2\n"
                "  exit 1\nfi\n"
                f'if [ "$(id -u)" -ne 0 ]; then set -- sudo -S -p {shlex.quote(AUTH_PROMPT + chr(10))}; fi\n'
                '"$@" apt-get update\n'
                '"$@" apt-get install -y python3-venv\n'
                f"python3 -m venv {venv}\nfi\n"
                f"{shlex.quote(self.python)} -m pip install --disable-pip-version-check pyzmq==27.3.0\n"
            )
            lock_script = (
                "import fcntl,subprocess,sys; "
                "lock=open(sys.argv[1],'w'); fcntl.flock(lock,fcntl.LOCK_EX); "
                "sys.exit(subprocess.call(['bash','-c',sys.argv[2]]))"
            )
            await self.stream(
                shlex.join(
                    ["python3", "-c", lock_script, self.release + "/bootstrap.lock", bootstrap]
                )
            )

    async def start_agent(self, endpoint_path, digest):
        command = (
            f"cd {shlex.quote(self.release)} && {{ nohup {shlex.quote(self.python)} "
            f"-m foamdesk.server.agent --state {shlex.quote(self.state)} "
            f">>{shlex.quote(self.state + '/agent.log')} 2>&1 < /dev/null & }}"
        )
        self.output.emit("Starting and checking remote agent…\n")
        await self.connection.run(command, check=True)
        for _ in range(40):
            info = await self.probe(endpoint_path)
            if info and info["build"] == digest:
                return info
            await asyncio.sleep(0.25)
        raise ValueError(f"Agent did not start. Inspect {self.state}/agent.log")

    async def probe(self, endpoint_path):
        self.detach()
        try:
            await self.attach(endpoint_path)
        except asyncssh.SFTPNoSuchFile:
            return None
        except asyncssh.ChannelOpenError as error:
            if error.code == asyncssh.OPEN_CONNECT_FAILED:
                return None
            raise ValueError(f"SSH could not forward to the agent: {error}") from error
        return await self.rpc("hello")

    async def attach(self, endpoint_path):
        async with self.sftp.open(endpoint_path) as stream:
            self.endpoint = json.loads(await stream.read())
        if self.endpoint["protocol"] != PROTOCOL_VERSION:
            raise ValueError(
                "Remote agent protocol differs. Stop the old agent before reconnecting."
            )
        port = self.endpoint["port"]
        # Opening a channel reports SSH forwarding policy and stale endpoints directly.
        _, writer = await self.connection.open_connection("127.0.0.1", port)
        writer.close()
        await writer.wait_closed()
        self.forward = await self.connection.forward_local_port("127.0.0.1", 0, "127.0.0.1", port)
        self.new_socket()

    def detach(self):
        if self.socket:
            self.socket.close(0)
            self.socket = None
        if self.forward:
            self.forward.close()
            self.forward = None

    async def upload(self, local, destination, *, replace):
        exists = await self.sftp.exists(destination)
        if exists and not replace:
            return
        temporary = destination + ".upload-" + uuid.uuid4().hex
        try:
            await self.sftp.put(local, temporary)
            if replace and exists:
                await self.sftp.posix_rename(temporary, destination)
            else:
                try:
                    await self.sftp.rename(temporary, destination)
                except asyncssh.SFTPError:
                    if replace or not await self.sftp.exists(destination):
                        raise
        finally:
            with suppress(asyncssh.SFTPNoSuchFile, asyncssh.SFTPConnectionLost):
                await self.sftp.remove(temporary)

    @staticmethod
    @contextmanager
    def download_target(local):
        Path(local).parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(f"{local}.{uuid.uuid4().hex}.partial")
        try:
            yield temporary
            temporary.replace(local)
        finally:
            temporary.unlink(missing_ok=True)

    async def download(self, remote, local):
        with self.download_target(local) as temporary:
            await self.sftp.get(remote, temporary)

    async def download_case_zip(self, case, local):
        command = f"cd {shlex.quote(self.release)} && exec " + shlex.join(
            [
                self.python,
                "-m",
                "foamdesk.server.archive",
                "--state",
                self.state,
                "--case",
                case,
            ]
        )
        with self.download_target(local) as temporary:
            async with self.connection.create_process(command, encoding=None) as process:
                try:
                    with temporary.open("wb") as archive:
                        while chunk := await process.stdout.read(65536):
                            archive.write(chunk)
                    result = await process.wait()
                finally:
                    if process.exit_status is None:
                        process.terminate()
            if result.exit_status != 0:
                detail = (result.stderr or b"").decode(errors="replace").strip()
                raise ValueError(detail or "The server stopped while preparing the case ZIP")
            if not zipfile.is_zipfile(temporary):
                raise ValueError("The server did not return a complete case ZIP")

    async def download_result(self, case, path, local):
        local = Path(local)
        root = local.parents[len(PurePosixPath(path).parts) - 1].resolve()
        pending = [path]
        seen = set()
        while pending:
            relative = pending.pop()
            if relative in seen:
                continue
            seen.add(relative)
            destination = root.joinpath(*PurePosixPath(relative).parts).resolve()
            if not destination.is_relative_to(root):
                raise ValueError("VTK result references a file outside its case")
            info = await self.rpc("transfer_path", case=case, path=relative)
            await self.download(info["path"], destination)
            if destination.suffix.lower() in VTK_COLLECTIONS:
                for node in ElementTree.parse(destination).iter():
                    reference = {"DataSet": node.get("file"), "Piece": node.get("Source")}.get(
                        node.tag
                    )
                    if not reference:
                        continue
                    resolved = posixpath.normpath(
                        posixpath.join(posixpath.dirname(relative), reference)
                    )
                    if (
                        PurePosixPath(resolved).is_absolute()
                        or resolved == ".."
                        or resolved.startswith("../")
                        or ":" in reference
                        or "\\" in reference
                    ):
                        raise ValueError("VTK result references a file outside its case")
                    pending.append(resolved)
        if local.suffix.lower() == ".gz":
            expanded = local.with_suffix("")
            with gzip.open(local, "rb") as source, expanded.open("wb") as target:
                while chunk := source.read(65536):
                    target.write(chunk)
                    await asyncio.sleep(0)
            local = expanded
        return str(local)

    def new_socket(self):
        if self.socket:
            self.socket.close(0)
        self.socket = self.context.socket(zmq.REQ)
        self.socket.setsockopt(zmq.LINGER, 0)
        self.socket.connect(f"tcp://127.0.0.1:{self.forward.get_port()}")

    async def rpc(self, method, timeout=45, **params):
        async with self.lock:
            try:
                await self.socket.send_json(
                    {"token": self.endpoint["token"], "method": method, "params": params}
                )
                response = await asyncio.wait_for(self.socket.recv_json(), timeout)
            except asyncio.TimeoutError:
                self.new_socket()
                raise ValueError(
                    "Agent request timed out. Refresh or reconnect to recover."
                ) from None
            if not response["ok"]:
                raise ValueError(response["error"])
            return response["result"]

    def submit(self, action, **params):
        if self.stopping or not self.loop or not self.connection or self.connection.is_closed():
            self.error.emit("Connect to a server first")
            return
        self.loop.call_soon_threadsafe(self.start_request, action, params)

    def start_request(self, action, params):
        if not self.stopping:
            task = asyncio.create_task(self.perform(action, params))
            self.requests.add(task)
            task.add_done_callback(self.requests.discard)

    async def perform(self, action, params):
        original = dict(params)
        envelope = {"request": original}
        try:
            if action == "install":
                command = (
                    f"cd {shlex.quote(self.release)} && exec {shlex.quote(self.python)} "
                    f"-m foamdesk.server.installer --state {shlex.quote(self.state)} --yes"
                )
                if params.get("release"):
                    command += f" --release {shlex.quote(params['release'])}"
                await self.stream(command)
                result = await self.rpc("hello")
            elif action in {"download", "upload"}:
                local = params.pop("local")
                view = params.pop("view", False)
                params.pop("target", None)
                inspect = params.pop("inspect", False)
                patch_edit = params.pop("patch_edit", False)
                preview_root = params.pop("preview_root", None)
                expected = params.pop("expected_surface_revision", None)
                if view:
                    local = await self.download_result(params["case"], params["path"], local)
                else:
                    if expected:
                        params["expected_surface_revision"] = expected
                    info = await self.rpc("transfer_path", upload=action == "upload", **params)
                    params.pop("expected_surface_revision", None)
                    if action == "download":
                        await self.download(info["path"], local)
                    else:
                        await self.upload(local, info["path"], replace=True)
                        if getattr(self, "agent_info", {}).get("mesh_editor"):
                            await self.rpc("uploaded", **params)
                        if inspect:
                            surface = await self.rpc(
                                "inspect_surface",
                                timeout=180,
                                prepare=True,
                                register=not patch_edit,
                                split=not patch_edit,
                                **params,
                            )
                            if surface["prepared"] or local.lower().endswith(".gz"):
                                preview = Path(preview_root) / params["path"]
                                local = await self.download_result(
                                    params["case"], params["path"], preview
                                )
                            envelope["surface"] = surface
                result = local
            elif action == "inspect_surface":
                local = params.pop("local")
                result = await self.rpc(action, timeout=180, prepare=True, **params)
                result["local"] = await self.download_result(params["case"], params["path"], local)
                result["settings"] = await self.rpc(
                    "mesh_settings", timeout=180, case=params["case"]
                )
            elif action == "install_log":
                await self.download(self.state + "/OpenFoamInstallLog.txt", params["local"])
                result = params["local"]
            elif action == "case_zip":
                await self.download_case_zip(params["case"], params["local"])
                result = params["local"]
            else:
                timeout = (
                    180
                    if action in {"mesh_settings", "save_mesh_settings", "create_background_mesh"}
                    else 45
                )
                result = await self.rpc(action, timeout=timeout, **params)
            self.result.emit(action, {**envelope, "data": result})
        except Exception as error:
            self.error.emit(f"{action}: {error}")

    def stop(self):
        if self.stopping:
            return
        self.stopping = True
        if self.session_task and self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.session_task.cancel)
