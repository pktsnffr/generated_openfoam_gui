"""Exercise production deployment, forwarding, authentication and reconnect locally."""

import asyncio
import os
import shlex
import shutil
import socket
import time
import uuid
import zipfile
from pathlib import Path

import asyncssh
import pytest

from foamdesk import __version__
from foamdesk.client.transport import Remote
from foamdesk.server.runtime import AUTH_PROMPT, atomic_json


def test_deploy_and_reconnect_over_key_authenticated_ssh(tmp_path):
    asyncio.run(ssh_scenario(tmp_path))


async def ssh_scenario(tmp_path):
    key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    home = tmp_path / "remote-home"
    home.mkdir()
    slow_read = asyncio.Event()
    slow_download = False

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, public):
            return public == client_key.convert_to_public()

        def connection_requested(self, dest_host, dest_port, orig_host, orig_port):
            return dest_host == "127.0.0.1"

    class SFTP(asyncssh.SFTPServer):
        def realpath(self, path):
            if path in {b".", b""}:
                return os.fsencode(home)
            return super().realpath(path)

        def posix_rename(self, oldpath, newpath):
            raise asyncssh.SFTPOpUnsupported("Test server only supports standard SFTP rename")

        async def read(self, file_obj, offset, size):
            if slow_download and os.fsdecode(file_obj.name).endswith("mesh.bin"):
                slow_read.set()
                await asyncio.sleep(0.5)
            return super().read(file_obj, offset, size)

    async def execute(channel):
        environment = dict(os.environ)
        environment.update(PIP_CACHE_DIR=str(home / ".cache"))
        process = await asyncio.create_subprocess_shell(
            channel.command,
            cwd=home,
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        async def input_pump():
            while data := await channel.stdin.read(4096):
                process.stdin.write(data)
                await process.stdin.drain()

        async def output_pump(reader, writer):
            while data := await reader.read(4096):
                writer.write(data)

        pump = asyncio.create_task(input_pump())
        try:
            await asyncio.gather(
                output_pump(process.stdout, channel.stdout),
                output_pump(process.stderr, channel.stderr),
            )
            channel.exit(await process.wait())
        finally:
            pump.cancel()

    server = await asyncssh.create_server(
        Server,
        "127.0.0.1",
        0,
        server_host_keys=[key],
        process_factory=execute,
        sftp_factory=SFTP,
        encoding=None,
    )
    port = server.get_port()
    remote = Remote({"host": "127.0.0.1", "port": port}, tmp_path / "local")
    remote.loop = asyncio.get_running_loop()
    remote.lock = asyncio.Lock()
    output = []
    remote.output.connect(output.append)

    async def answer(title, message, password=False):
        return "test-auth-response" if password else "yes"

    remote.ask = answer
    try:
        trusted = await remote.verify_host("127.0.0.1", port)
        assert trusted == key.convert_to_public()
        remote.connection = await asyncssh.connect(
            "127.0.0.1",
            port=port,
            username="test",
            client_keys=[client_key],
            known_hosts=([trusted], [], []),
            config=None,
        )
        remote.sftp = await remote.connection.start_sftp_client()
        remote.state = str(home / ".local/share/foamdesk")
        state = home / ".local/share/foamdesk"
        state.mkdir(parents=True)
        if os.environ.get("FOAMDESK_TEST_BASHRC"):
            atomic_json(state / "config.json", {"bashrc": os.environ["FOAMDESK_TEST_BASHRC"]})
        # A previous process can leave an endpoint pointing at a closed port.
        with socket.socket() as stale:
            stale.bind(("127.0.0.1", 0))
            atomic_json(
                state / "endpoint.json",
                {"port": stale.getsockname()[1], "token": "stale", "pid": 0, "protocol": 1},
            )
            hello = await remote.deploy()
        assert hello["protocol"] == 1
        assert (await remote.sftp.stat(remote.release + "/foamdesk/server/agent.py")).size > 0
        first_pid = remote.endpoint["pid"]

        command = "printf '%s\\n' " + shlex.quote(AUTH_PROMPT)
        command += (
            "; read -r answer; test \"$answer\" = test-auth-response; printf 'authenticated\\n'"
        )
        await remote.stream(command)
        assert "authenticated" in "".join(output)
        assert "test-auth-response" not in "".join(output)

        remote.detach()
        remote.context.term()
        assert (await remote.deploy())["workspace"] == hello["workspace"]
        assert remote.endpoint["pid"] == first_pid

        await remote.socket.send_json({"token": "wrong", "method": "hello"})
        assert not (await remote.socket.recv_json())["ok"]
        await remote.socket.send(b"malformed json")
        assert not (await remote.socket.recv_json())["ok"]
        assert await remote.rpc("cases") == []
        latest = Path(remote.release)
        legacy_build = "0" * 16
        legacy = latest.with_name(legacy_build)
        shutil.copytree(
            latest / "foamdesk", legacy / "foamdesk", ignore=shutil.ignore_patterns("__pycache__")
        )
        version_file = legacy / "foamdesk/__init__.py"
        version_file.write_text('__version__ = "0.1.0"\n')
        service_file = legacy / "foamdesk/server/service.py"
        service_file.write_text(
            service_file.read_text().replace('            "agent_version": __version__,\n', "")
        )
        (legacy / ".venv").symlink_to(latest / ".venv", target_is_directory=True)
        await remote.rpc("shutdown", require_idle=True)
        await remote.wait_agent_lock()
        remote.use_release(legacy_build)
        old = await remote.start_agent(remote.state + "/endpoint.json", legacy_build)
        assert "agent_version" not in old
        job_id = str(uuid.uuid4())
        job_file = state / "jobs" / (job_id + ".json")
        job_info = {
            "id": job_id,
            "created": time.time(),
            "status": "running",
            "case": "archived",
            "operation": "solve",
            "worker_pid": os.getpid(),
        }
        atomic_json(job_file, job_info)
        assert (await remote.deploy())["build"] == legacy_build
        assert "deferred" in "".join(output)
        assert not (await remote.rpc("shutdown", require_idle=True))["stopping"]
        atomic_json(job_file, {**job_info, "status": "completed"})
        assert (await remote.deploy())["agent_version"] == __version__
        assert (await remote.rpc("jobs"))[0]["id"] == job_id

        case = state / "cases/archived"
        (case / "system").mkdir(parents=True)
        (case / "system/controlDict").write_text("example case")
        (case / "mesh.bin").write_bytes(bytes(range(256)))
        archive = tmp_path / "saved-case.zip"
        await remote.download_case_zip("archived", archive)
        with zipfile.ZipFile(archive) as zipped:
            assert zipped.read("archived/system/controlDict") == b"example case"
            assert zipped.read("archived/mesh.bin") == bytes(range(256))
        with pytest.raises(ValueError, match="No such file"):
            await remote.download_case_zip("missing", archive)
        assert zipfile.is_zipfile(archive)
        assert not list(tmp_path.glob("*.partial"))

        if os.environ.get("FOAMDESK_TEST_BASHRC"):
            import pyvista as pv

            await remote.rpc("create_case", name="through-ssh")
            job = await remote.rpc(
                "start_job", case="through-ssh", operation="blockMesh", request_id=str(uuid.uuid4())
            )
            for attempt in range(100):
                result = await remote.rpc("watch", job=job["id"])
                if result["job"]["status"] not in {"queued", "running"}:
                    break
                await asyncio.sleep(0.2)
            assert result["job"]["status"] == "completed", result["text"]
            assert "Mesh Information" in result["text"] or "End" in result["text"]
            mesh = tmp_path / "part.vtp"
            pv.Sphere(theta_resolution=5, phi_resolution=5).save(mesh, binary=False)
            for path, text in {
                "postProcessing/probes/0/U": "0 (1 2 3)\n",
                "postProcessing/surface/0/result.vtm": (
                    '<VTKFile type="vtkMultiBlockDataSet" version="1.0">'
                    '<vtkMultiBlockDataSet><DataSet index="0" file="../pieces/part.vtp"/>'
                    "</vtkMultiBlockDataSet></VTKFile>"
                ),
                "postProcessing/surface/pieces/part.vtp": mesh.read_text(),
            }.items():
                await remote.rpc(
                    "save_file",
                    case="through-ssh",
                    path=path,
                    text=text,
                    expected_revision=None,
                    validate=False,
                )
            data = await remote.rpc(
                "tail_file", case="through-ssh", path="postProcessing/probes/0/U"
            )
            assert data["text"] == "0 (1 2 3)\n"
            relative = "postProcessing/surface/0/result.vtm"
            view = await remote.download_result(
                "through-ssh", relative, tmp_path / "cache" / relative
            )
            assert view.endswith("result.vtm")
            assert pv.read(view)[0].n_points > 0

        key_file = tmp_path / "session-key"
        key_file.write_bytes(client_key.export_private_key())
        key_file.chmod(0o600)
        session_remote = Remote(
            {"host": "127.0.0.1", "port": port, "user": "test", "key": str(key_file)},
            tmp_path / "session-profile",
        )
        session_remote.ask = answer
        connected = asyncio.Event()
        session_remote.connected.connect(lambda info: connected.set())
        session = asyncio.create_task(session_remote.session())
        try:
            await asyncio.wait_for(connected.wait(), 15)
            slow_download = True
            destination = tmp_path / "retained-download.bin"
            destination.write_bytes(b"previous download")
            session_remote.start_request(
                "download",
                {
                    "case": "archived",
                    "path": "mesh.bin",
                    "local": str(destination),
                },
            )
            await asyncio.wait_for(slow_read.wait(), 5)
            session_remote.stop()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(session, 5)
            assert destination.read_bytes() == b"previous download"
            assert not list(tmp_path.glob("*.partial"))
            assert session_remote.context.closed
            assert session_remote.connection.is_closed()
            assert not session_remote.requests
            assert (await remote.rpc("hello"))["agent_version"] == __version__
        finally:
            if not session.done():
                session.cancel()
                await asyncio.gather(session, return_exceptions=True)
    finally:
        if remote.socket:
            try:
                await remote.rpc("shutdown", timeout=3)
            except (ValueError, OSError):
                pass
            remote.socket.close(0)
        if remote.context:
            remote.context.term()
        if remote.forward:
            remote.forward.close()
        if remote.connection:
            remote.connection.close()
            await remote.connection.wait_closed()
        server.close()
        await server.wait_closed()
