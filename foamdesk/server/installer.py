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

from .runtime import (
    AUTH_PROMPT,
    RELEASE_NAMES,
    TARGET_RELEASE,
    configuration,
    environment,
    find_bashrc,
    foam_command,
    select_bashrc,
)


def installation_plan(release=TARGET_RELEASE):
    if release not in RELEASE_NAMES:
        raise ValueError("Choose OpenFOAM 14 or OpenFOAM v2606")
    info = {}
    for line in Path("/etc/os-release").read_text().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            info[key] = value.strip('"')
    distro = info.get("ID", "unknown")
    codename = info.get("VERSION_CODENAME", "")
    ubuntu = distro == "ubuntu" and codename in {"jammy", "noble", "resolute"}
    if release == "v2606":
        debian = distro == "debian" and codename in {"bookworm", "trixie"}
        method = "apt" if ubuntu or debian else "unsupported"
        description = (
            "Install OpenCFD's signed openfoam2606 and openfoam2606-tutorials packages."
            if method == "apt"
            else "Automatic v2606 installation requires Debian 12/13 or Ubuntu 22.04/24.04/26.04."
        )
    elif ubuntu:
        method = "apt"
        description = "Install signed Foundation openfoam14 packages using apt."
    elif distro in {"debian", "ubuntu"}:
        method = "source"
        description = (
            "Install build prerequisites using apt, then compile Foundation OpenFOAM-14 "
            "and ThirdParty-14 in ~/OpenFOAM. This can take hours and several GB."
        )
    else:
        method = "unsupported"
        description = "Automatic OpenFOAM 14 installation requires Debian or Ubuntu."
    return {
        "release": release,
        "name": RELEASE_NAMES[release],
        "distribution": info.get("PRETTY_NAME", distro),
        "method": method,
        "supported": method != "unsupported",
        "description": description,
        "codename": codename,
    }


def privileged_script(plan):
    common = """set -eu
export DEBIAN_FRONTEND=noninteractive
"""
    if plan.get("release") == "v2606" and plan["method"] == "apt":
        common += "rm -f /etc/apt/sources.list.d/foamdesk-openfoam2606.list\n"
    common += """\
apt-get update
apt-get install -y --no-install-recommends ca-certificates curl gnupg
"""
    if plan["method"] == "source":
        return (
            common
            + """apt-get install -y --no-install-recommends build-essential git flex bison cmake zlib1g-dev libboost-system-dev libboost-thread-dev libopenmpi-dev openmpi-bin libreadline-dev libncurses-dev libxt-dev libscotch-dev libptscotch-dev libmetis-dev
"""
        )
    if plan.get("release") == "v2606":
        key_url = "https://dl.openfoam.com/pubkey.gpg"
        fingerprint = "DC93C096174122E256DA24063386DD74948D208F"
        keyring = "foamdesk-openfoam2606.gpg"
        repo = "https://dl.openfoam.com/repos/deb"
        source = "foamdesk-openfoam2606.list"
        packages = "openfoam2606 openfoam2606-tutorials"
        prepare_key = (
            'gpg --homedir "$keys" --batch --dearmor --output "$keys/keyring.gpg" "$keys/key"\n'
        )
        key_file = '"$keys/keyring.gpg"'
    else:
        key_url = "https://dl.openfoam.org/gpg.key"
        fingerprint = "678184F120A87A475F6569726C0DAC728B29D817"
        keyring = "foamdesk-openfoam.asc"
        # The Foundation redirects package downloads to HTTP. APT verifies
        # packages against checksums in the metadata signed by the pinned key.
        repo = "http://dl.openfoam.org/ubuntu"
        source = "foamdesk-openfoam.list"
        packages = "openfoam14"
        prepare_key = ""
        key_file = '"$keys/key"'
    codename = shlex.quote(plan["codename"])
    return (
        common
        + f"""keys=$(mktemp -d)
trap 'rm -rf "$keys"' EXIT
curl --fail --location --proto '=https' --proto-redir '=https' {key_url} -o "$keys/key"
fingerprints=$(gpg --homedir "$keys" --batch --show-keys --with-colons "$keys/key" | awk -F: '$1=="pub" {{ primary=1 }} $1=="fpr" && primary {{ print $10; primary=0 }}')
if [ "$fingerprints" != '{fingerprint}' ]; then
    echo 'OpenFOAM repository signing key fingerprint does not match' >&2
    exit 1
fi
{prepare_key}install -d -m 0755 /etc/apt/keyrings
install -m 0644 {key_file} /etc/apt/keyrings/{keyring}
arch=$(dpkg --print-architecture)
printf 'deb [arch=%s signed-by=/etc/apt/keyrings/{keyring}] {repo} %s main\\n' "$arch" {codename} > /etc/apt/sources.list.d/{source}
apt-get update
apt-get install -y --no-install-recommends {packages}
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


def install(state_dir, release=TARGET_RELEASE):
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state_dir / "install.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("An installation is already running") from None
        plan = installation_plan(release)
        with (state_dir / "OpenFoamInstallLog.txt").open("ab", buffering=0) as log:
            try:
                header = f"\nInstalling {RELEASE_NAMES[release]}\n".encode()
                log.write(header)
                forward_output(header)
                if not plan["supported"]:
                    raise RuntimeError(plan["description"])
                config_path = state_dir / "config.json"
                previous = find_bashrc(configuration(config_path).get("bashrc"))
                with tempfile.TemporaryDirectory(prefix="foamdesk-install-") as temporary:
                    script = Path(temporary) / "install.sh"
                    script.write_text(privileged_script(plan))
                    script.chmod(0o700)
                    command = ["bash", str(script)]
                    if os.geteuid() != 0:
                        command = ["sudo", "-S", "-p", AUTH_PROMPT + "\n", *command]
                    tee_process(command, log)
                bashrc = (
                    "/usr/lib/openfoam/openfoam2606/etc/bashrc"
                    if release == "v2606"
                    else "/opt/openfoam14/etc/bashrc"
                )
                if plan["method"] == "source":
                    tee_process(["bash", "-c", source_script()], log)
                    bashrc = str(Path.home() / "OpenFOAM/OpenFOAM-14/etc/bashrc")
                result = environment(bashrc)
                if not result["found"] or (result["version"] or "").removeprefix(
                    "v"
                ) != release.removeprefix("v"):
                    raise RuntimeError(f"OpenFOAM validation failed: {result}")
                command = "blockMesh" if release == "v2606" else "foamRun"
                tee_process(foam_command(bashrc, [command, "-help"]), log)
                configured = configuration(config_path).get("bashrc")
                active = configured or previous
                try:
                    keep_active = environment(active)["found"] if active else False
                except (ValueError, subprocess.TimeoutExpired):
                    keep_active = False
                if not keep_active or not configured:
                    select_bashrc(config_path, active if keep_active else bashrc)
                message = f"\n{RELEASE_NAMES[release]} installed and validated: {bashrc}\n".encode()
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
    parser.add_argument("--release", choices=RELEASE_NAMES, default=TARGET_RELEASE)
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    if not args.yes:
        answer = input(f"Install {RELEASE_NAMES[args.release]}? [y/N] ")
        if answer.lower() != "y":
            return
    try:
        install(args.state.expanduser(), args.release)
    except KeyboardInterrupt:
        parser.exit(130, "OpenFOAM installation cancelled.\n")
    except Exception as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
