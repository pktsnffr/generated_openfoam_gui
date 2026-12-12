"""Interactive, logged installer invoked over the existing SSH connection.

Sudo reads authentication from SSH stdin. Passwords never enter command arguments,
the agent protocol, or the installation log.
"""

import argparse
import fcntl
import os
import shlex
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from .runtime import AUTH_PROMPT, TARGET_RELEASE, atomic_json, environment, foam_command


def installation_plan():
    info = {}
    for line in Path("/etc/os-release").read_text().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            info[key] = value.strip('"')
    distro = info.get("ID", "unknown")
    codename = info.get("VERSION_CODENAME", "")
    if distro == "ubuntu" and codename in {"jammy", "noble", "resolute"}:
        method = "apt"
    elif distro in {"debian", "ubuntu"}:
        method = "source"
    else:
        method = "unsupported"
    return {
        "release": TARGET_RELEASE,
        "distribution": info.get("PRETTY_NAME", distro),
        "method": method,
        "supported": method != "unsupported",
        "description": (
            "Install signed Foundation openfoam14 packages using apt."
            if method == "apt"
            else "Install build prerequisites using apt, then compile Foundation OpenFOAM-14 "
            "and ThirdParty-14 in ~/OpenFOAM. This can take hours and several GB."
        ),
        "codename": codename,
    }


def privileged_script(plan):
    common = """set -eu
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends ca-certificates curl gnupg
"""
    if plan["method"] == "source":
        return (
            common
            + """apt-get install -y --no-install-recommends build-essential git flex bison cmake zlib1g-dev libboost-system-dev libboost-thread-dev libopenmpi-dev openmpi-bin libreadline-dev libncurses-dev libxt-dev libscotch-dev libptscotch-dev libmetis-dev
"""
        )
    codename = shlex.quote(plan["codename"])
    return (
        common
        + f"""install -d -m 0755 /etc/apt/keyrings
curl --fail --location --proto '=https' https://dl.openfoam.org/gpg.key -o /etc/apt/keyrings/foamdesk-openfoam.asc
gpg --show-keys --with-colons /etc/apt/keyrings/foamdesk-openfoam.asc | grep -q 'fpr:::::::::678184F120A87A475F6569726C0DAC728B29D817:'
chmod 0644 /etc/apt/keyrings/foamdesk-openfoam.asc
arch=$(dpkg --print-architecture)
# The Foundation's package archive redirects to HTTP. APT authenticates the
# repository and package checksums through the pinned signing key above.
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/foamdesk-openfoam.asc] http://dl.openfoam.org/ubuntu %s main\\n' "$arch" {codename} > /etc/apt/sources.list.d/foamdesk-openfoam.list
apt-get update
apt-get install -y --no-install-recommends openfoam14
"""
    )


def source_script():
    return """set -e
mkdir -p "$HOME/OpenFOAM"
cd "$HOME/OpenFOAM"
if [ ! -d OpenFOAM-14/.git ]; then
    git clone --depth 1 https://github.com/OpenFOAM/OpenFOAM-14.git
fi
if [ ! -d ThirdParty-14/.git ]; then
    git clone --depth 1 https://github.com/OpenFOAM/ThirdParty-14.git
fi
export HWLOC_COMPONENTS=-gl
source "$HOME/OpenFOAM/OpenFOAM-14/etc/bashrc"
cd "$WM_PROJECT_DIR"
./Allwmake -j 2
foamRun -help
"""


def forward_output(data):
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except BrokenPipeError:
        # Keep the durable log if the desktop disconnects during installation.
        pass


def tee_process(arguments, log):
    with subprocess.Popen(
        arguments, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True
    ) as process:
        try:
            # Read small blocks to forward sudo prompts without waiting for a newline.
            while data := os.read(process.stdout.fileno(), 4096):
                log.write(data)
                log.flush()
                forward_output(data)
            status = process.wait()
        except KeyboardInterrupt:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
            raise
    if status:
        raise RuntimeError(f"Installation command exited with status {status}")


def install(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state_dir / "install.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("An installation is already running") from None
        plan = installation_plan()
        with (state_dir / "OpenFoamInstallLog.txt").open("ab", buffering=0) as log:
            try:
                header = f"\nInstalling Foundation OpenFOAM {TARGET_RELEASE}: {plan}\n".encode()
                log.write(header)
                forward_output(header)
                if not plan["supported"]:
                    raise RuntimeError(
                        "Automatic installation supports Debian and Ubuntu. "
                        "Configure an existing OpenFOAM etc/bashrc on this OS."
                    )
                with tempfile.TemporaryDirectory(prefix="foamdesk-install-") as temporary:
                    script = Path(temporary) / "install.sh"
                    script.write_text(privileged_script(plan))
                    script.chmod(0o700)
                    command = ["bash", str(script)]
                    if os.geteuid() != 0:
                        command = ["sudo", "-S", "-p", AUTH_PROMPT + "\n", *command]
                    tee_process(command, log)
                bashrc = "/opt/openfoam14/etc/bashrc"
                if plan["method"] == "source":
                    tee_process(["bash", "-c", source_script()], log)
                    bashrc = str(Path.home() / "OpenFOAM/OpenFOAM-14/etc/bashrc")
                result = environment(bashrc)
                if not result["found"] or result["version"] != TARGET_RELEASE:
                    raise RuntimeError(f"OpenFOAM validation failed: {result}")
                tee_process(foam_command(bashrc, ["foamRun", "-help"]), log)
                atomic_json(state_dir / "config.json", {"bashrc": bashrc})
                message = (
                    f"\nOpenFOAM {TARGET_RELEASE} installed and configured: {bashrc}\n".encode()
                )
                log.write(message)
                forward_output(message)
            except (Exception, KeyboardInterrupt) as error:
                failure = (
                    "INSTALLATION CANCELLED"
                    if isinstance(error, KeyboardInterrupt)
                    else f"INSTALLATION FAILED: {error}"
                )
                message = f"\n{failure}\n".encode()
                log.write(message)
                forward_output(message)
                raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    if not args.yes:
        answer = input(f"Install Foundation OpenFOAM {TARGET_RELEASE}? [y/N] ")
        if answer.lower() != "y":
            return
    try:
        install(args.state.expanduser())
    except KeyboardInterrupt:
        parser.exit(130, "OpenFOAM installation cancelled.\n")
    except Exception as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
