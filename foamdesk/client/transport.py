"""SSH deployment and serialized ZMQ requests on a dedicated asyncio thread."""

import asyncio
import hashlib
import json
import shlex
import uuid
from pathlib import Path

import asyncssh
import zmq
import zmq.asyncio
from PySide6.QtCore import QThread, Signal

from foamdesk.server.runtime import AUTH_PROMPT, PROTOCOL_VERSION


class Remote(QThread):
    connected = Signal(dict)
    result = Signal(str, object)
    error = Signal(str)
    output = Signal(str)
    prompt = Signal(str, str, bool)
    disconnected = Signal()

    def __init__(self, settings, local_state):
        super().__init__()
        self.settings = settings
        self.local_state = Path(local_state)
        self.loop = None
        self.connection = None
        self.sftp = None
        self.socket = None
        self.forward = None
        self.secret = None
        self.endpoint = None
        self.context = None

    def run(self):
        try:
            asyncio.run(self.session())
        except asyncio.CancelledError:
            pass

    async def ask(self, title, message, password=False):
        self.secret = asyncio.get_running_loop().create_future()
        self.prompt.emit(title, message, password)
        return await self.secret

    def answer(self, value):
        if self.loop and self.loop.is_running() and self.secret:

            def finish():
                if not self.secret.done():
                    self.secret.set_result(value)

            self.loop.call_soon_threadsafe(finish)

    async def verify_host(self, host, port):
        key = await asyncssh.get_server_host_key(host, port=port)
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
        try:
            host, port = self.settings["host"], self.settings["port"]
            key = await self.verify_host(host, port)
            options = {"port": port, "known_hosts": ([key], [], []), "keepalive_interval": 15}
            for setting, option in [
                ("user", "username"),
                ("password", "password"),
                ("passphrase", "passphrase"),
            ]:
                if self.settings.get(setting):
                    options[option] = self.settings[setting]
            if self.settings.get("key"):
                options["client_keys"] = [self.settings["key"]]
            self.connection = await asyncssh.connect(host, **options)
            self.settings.pop("password", None)
            self.settings.pop("passphrase", None)
            self.sftp = await self.connection.start_sftp_client()
            self.home = await self.sftp.realpath(".")
            self.state = self.home + "/.local/share/foamdesk"
            await self.deploy()
            self.connected.emit(await self.rpc("hello"))
            await self.connection.wait_closed()
        except Exception as error:
            self.error.emit(str(error))
        finally:
            if self.socket:
                self.socket.close(0)
            if self.context:
                self.context.term()
            if self.forward:
                self.forward.close()
            if self.connection:
                self.connection.close()
                await self.connection.wait_closed()
            self.disconnected.emit()

    async def stream(self, command):
        process = await self.connection.create_process(command, stderr=asyncssh.STDOUT)
        pending = ""
        while True:
            chunk = await process.stdout.read(4096)
            if not chunk:
                break
            self.output.emit(chunk)
            pending += chunk
            while AUTH_PROMPT in pending:
                pending = pending.split(AUTH_PROMPT, 1)[1]
                answer = await self.ask("Server authentication", "Remote sudo password", True)
                if answer is None:
                    process.terminate()
                    raise ValueError("Installation authentication was cancelled")
                process.stdin.write(answer + "\n")
                answer = None
            pending = pending[-len(AUTH_PROMPT) :]
        result = await process.wait()
        if result.exit_status:
            raise ValueError(f"Remote command failed ({result.exit_status}). See the log output.")

    async def deploy(self):
        server = Path(__file__).resolve().parents[1] / "server"
        files = sorted(server.glob("*.py"))
        digest = hashlib.sha256(
            b"".join(p.name.encode() + p.read_bytes() for p in files)
        ).hexdigest()[:16]
        self.release = self.state + "/releases/" + digest
        remote_package = self.release + "/foamdesk"
        await self.sftp.makedirs(remote_package + "/server", exist_ok=True)
        async with self.sftp.open(remote_package + "/__init__.py", "w") as stream:
            await stream.write("")
        for file in files:
            destination = remote_package + "/server/" + file.name
            if not await self.sftp.exists(destination):
                temporary = destination + ".upload-" + uuid.uuid4().hex
                await self.sftp.put(str(file), temporary)
                await self.sftp.posix_rename(temporary, destination)
        self.python = self.release + "/.venv/bin/python"
        ready = await self.connection.run(
            shlex.join([self.python, "-c", "import zmq"]), check=False
        )
        if ready.exit_status:
            self.output.emit("Preparing the remote Python agent…\n")
            venv = shlex.quote(self.release + "/.venv")
            bootstrap = (
                "set -e\npython3 -c 'import sys; assert sys.version_info >= (3,10)'\n"
                f"if {shlex.quote(self.python)} -c 'import zmq' 2>/dev/null; then exit 0; fi\n"
                f"if ! python3 -m venv {venv}; then\n"
                f"sudo -S -p {shlex.quote(AUTH_PROMPT + chr(10))} "
                "apt-get install -y python3-venv\n"
                f"python3 -m venv {venv}\nfi\n"
                f"{shlex.quote(self.python)} -m pip install --disable-pip-version-check pyzmq==27.3.0\n"
            )
            script = self.release + "/bootstrap.sh"
            async with self.sftp.open(script, "w") as stream:
                await stream.write(bootstrap)
            lock_script = (
                "import fcntl,subprocess,sys; "
                "lock=open(sys.argv[1],'w'); fcntl.flock(lock,fcntl.LOCK_EX); "
                "sys.exit(subprocess.call(['bash',sys.argv[2]]))"
            )
            await self.stream(
                shlex.join(["python3", "-c", lock_script, self.release + "/bootstrap.lock", script])
            )
        self.context = zmq.asyncio.Context()
        endpoint_path = self.state + "/endpoint.json"
        # Probe an existing agent through its authenticated endpoint, regardless of payload version.
        if await self.sftp.exists(endpoint_path):
            try:
                await self.attach(endpoint_path)
                info = await self.rpc("hello", timeout=4)
                if info.get("build") == digest:
                    return
                await self.rpc("shutdown")
                await asyncio.sleep(0.4)
                self.socket.close(0)
                self.forward.close()
            except (ValueError, asyncio.TimeoutError):
                if self.forward:
                    self.forward.close()
                if self.socket:
                    self.socket.close(0)
        command = (
            f"cd {shlex.quote(self.release)} && nohup {shlex.quote(self.python)} "
            f"-m foamdesk.server.agent --state {shlex.quote(self.state)} "
            f">{shlex.quote(self.state + '/agent.log')} 2>&1 < /dev/null &"
        )
        await self.connection.run(command, check=True)
        for attempt in range(40):
            if await self.sftp.exists(endpoint_path):
                await self.attach(endpoint_path)
                try:
                    await self.rpc("hello", timeout=4)
                    return
                except (ValueError, asyncio.TimeoutError):
                    self.socket.close(0)
                    self.forward.close()
            await asyncio.sleep(0.25)
        raise ValueError(f"Agent did not start. Inspect {self.state}/agent.log")

    async def attach(self, endpoint_path):
        async with self.sftp.open(endpoint_path) as stream:
            self.endpoint = json.loads(await stream.read())
        if self.endpoint["protocol"] != PROTOCOL_VERSION:
            raise ValueError(
                "Remote agent protocol differs. Stop the old agent before reconnecting."
            )
        self.forward = await self.connection.forward_local_port(
            "127.0.0.1", 0, "127.0.0.1", self.endpoint["port"]
        )
        self.new_socket()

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
        if not self.loop or not self.connection or self.connection.is_closed():
            self.error.emit("Connect to a server first")
            return
        asyncio.run_coroutine_threadsafe(self.perform(action, params), self.loop)

    async def perform(self, action, params):
        original = dict(params)
        try:
            if action == "install":
                command = (
                    f"cd {shlex.quote(self.release)} && {shlex.quote(self.python)} "
                    f"-m foamdesk.server.installer --state {shlex.quote(self.state)} --yes"
                )
                await self.stream(command)
                result = await self.rpc("hello")
            elif action in {"download", "upload"}:
                local = params.pop("local")
                info = await self.rpc("transfer_path", upload=action == "upload", **params)
                if action == "download":
                    temporary = str(local) + ".partial"
                    await self.sftp.get(info["path"], temporary)
                    Path(temporary).replace(local)
                else:
                    temporary = info["path"] + ".upload-" + uuid.uuid4().hex
                    try:
                        await self.sftp.put(local, temporary)
                        await self.sftp.posix_rename(temporary, info["path"])
                    finally:
                        if await self.sftp.exists(temporary):
                            await self.sftp.remove(temporary)
                result = local
            elif action == "install_log":
                temporary = params["local"] + ".partial"
                await self.sftp.get(self.state + "/OpenFoamInstallLog.txt", temporary)
                Path(temporary).replace(params["local"])
                result = params["local"]
            else:
                result = await self.rpc(action, **params)
            self.result.emit(action, {"request": original, "data": result})
        except Exception as error:
            self.error.emit(f"{action}: {error}")

    def stop(self):
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.session_task.cancel)
