"""Exercise production deployment, forwarding, authentication and reconnect locally."""

import asyncio
import os
import shlex
import socket

import asyncssh

from foamdesk.client.transport import Remote
from foamdesk.server.runtime import AUTH_PROMPT, atomic_json


def test_deploy_and_reconnect_over_key_authenticated_ssh(tmp_path):
    asyncio.run(ssh_scenario(tmp_path))


async def ssh_scenario(tmp_path):
    key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    home = tmp_path / "remote-home"
    home.mkdir()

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

    async def execute(channel):
        environment = dict(os.environ)
        environment.update(PIP_CACHE_DIR=str(home / ".cache"))
        process = await asyncio.create_subprocess_shell(
            channel.command,
            cwd=home,
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

        async def input_pump():
            while data := await channel.stdin.read(4096):
                process.stdin.write(data.encode())
                await process.stdin.drain()

        pump = asyncio.create_task(input_pump())
        try:
            while data := await process.stdout.read(4096):
                channel.stdout.write(data.decode(errors="replace"))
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
        if os.environ.get("FOAMDESK_TEST_BASHRC"):
            import uuid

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
