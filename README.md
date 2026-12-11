# generated_openfoam_gui

This is intended to be a GUI for remote openfoam instances.

FoamDesk is a working Python/PySide6 prototype with an SSH-deployed Python agent.
It targets **OpenFOAM Foundation 14**, the stable Foundation release published on
14 July 2026, including its available package patches. The client runs on a local
desktop and the agent runs under the SSH account on a Linux server.

## Run the client

Use Python 3.10 or newer with a working desktop/OpenGL environment.

```sh
uv sync --frozen
uv run foamdesk
```

An installation through pip is also supported.

```sh
python -m venv .venv
# Activate the environment using your platform's activation command.
python -m pip install .
foamdesk
```

The two application sections are `foamdesk/client` and `foamdesk/server`.
Only the server section and package initializer are deployed remotely.
The server requires Python 3.10+, Bash and PyZMQ. Qt, PyVista and VTK remain on
the desktop. On Windows the client installs Tornado with its dependencies to
support ZeroMQ on the default asyncio event loop. After updating, rerun
`uv sync --frozen` or reinstall the package with pip to pick up that dependency.

## Connect and install OpenFOAM

Select **Connect**, enter a host or SSH alias and optionally a user or private
key path. Default SSH keys and a local authentication agent are supported.
Passphrases and SSH passwords can be supplied in the connection dialog. Unknown
host fingerprints require confirmation. Changed pinned host keys are rejected.
Application host pins are kept in `hosts.json` in the local application data
directory. Verify a changed host's identity before editing that file.
After a successful agent connection, the client remembers the host, port, user
and key path and fills them into the next connection dialog. Enter any passwords
and passphrases again when required.

The client uploads a content-versioned agent, prepares its isolated Python
environment, and installs pinned PyZMQ from the remote package network. Debian
and Ubuntu machines missing Python's venv support can request sudo authentication
through the desktop. An existing healthy agent is reused. A changed payload can
replace the agent while detached simulation supervisors continue running.

If OpenFOAM is absent or differs from the target release, the desktop offers to
install Foundation 14. The server installer determines the installation method.
Selecting **Install OpenFOAM 14** while disconnected opens the connection dialog
and offers installation after the remote agent has been checked.

| Remote OS | Installation |
| --- | --- |
| Ubuntu 22.04, 24.04, 26.04 | Signed Foundation `openfoam14` apt packages |
| Debian and other Ubuntu releases | Apt build prerequisites, then a user-owned Foundation 14 source build |
| Other Linux distributions | Configure an existing installation using **OpenFOAM path** |

Source builds use the official Foundation `OpenFOAM-14` and `ThirdParty-14`
repositories and two build workers. They can take hours and several GB.
Both installation paths initialize the environment and run `foamRun -help`
before recording the configured `etc/bashrc` path. The agent sources this
environment for each operation, including the Foundation's recommended
`HWLOC_COMPONENTS=-gl` setting.

Sudo prompts appear as password dialogs in the desktop. Authentication travels
over the existing SSH session through stdin. It is excluded from command
arguments, configuration and logs. Installation stdout and stderr are appended
to the server's `~/.local/share/foamdesk/OpenFoamInstallLog.txt`, including
failure diagnostics. **Save install log** downloads that file. The installer
also works directly on a server and prompts before proceeding.

```sh
python -m foamdesk.server.installer --state ~/.local/share/foamdesk
```

The remote account needs package-installation privileges for prerequisites and
network access to the OS repositories, `dl.openfoam.org`, GitHub and PyPI as
appropriate. The installer downloads the Foundation signing key over HTTPS and
checks its fingerprint before registering it for this repository. The Ubuntu
package source uses the Foundation's documented HTTP URL because the package
archive redirects to HTTP. APT verifies signed repository metadata and package
checksums. Retrying from an updated client replaces FoamDesk's previous source
entry automatically.

## Prepare, run and inspect a case

1. Select **New tutorial case** to copy the installed release's
   `incompressibleFluid/pitzDailySteady` case. **Import remote case** copies an
   existing case into the workspace.
2. Select a case and its files in the browser. Set parameters in the full-file
   editor or use the dictionary-entry control, then save to the server.
3. Choose `blockMesh` and **Start operation**, then run `checkMesh`.
4. Choose `solve` to run `foamRun`. The job log and residual plots update while
   the simulation runs. A job can be reselected after reconnecting to replay its
   saved output.
5. **Write and stop solver** sets `stopAt writeNow`. **Cancel selected job**
   terminates its process group. Choose `restart` to set `startFrom latestTime`
   and `stopAt endTime` before running again. Set a later `endTime` first.
6. Choose `export` to run `foamToVTK -latestTime`. Select field names and whether
   to export only boundary surfaces. **Download and view VTK export** transfers
   the compressed export and opens it locally. Select a color field in the
   viewport or load local geometry/VTK data directly.

Other built-in operations include `snappyHexMesh`, `decompose`, `reconstruct`
and `postprocess`. The operation box also accepts an executable and arguments,
for example `foamPostProcess -func vorticity -latestTime`. Arguments are passed
as executable arguments. Shell syntax is available through an explicit
`bash -c` invocation if the account owner needs it.

For parallel solving, set `numberOfSubdomains` in `system/decomposeParDict`, run
`decompose`, and select the matching MPI rank count before `solve` or
`snappyHexMesh`. Parallel rank counts are checked against the dictionary.
Reconstruct the latest time before exporting a decomposed case.

For probes, forces and other function-object tables, configure the function
object in the case, refresh the browser, select its output file, and choose
**Monitor selected data file**. Time is taken from the first column, and scalar
or vector components are plotted from the remaining columns. This supports
incremental replay and detects file truncation when monitoring a restarted run.

## Parameter editing

Every case file is visible in the browser, including `0`, `constant`, `system`
and custom included dictionaries. The full-file editor exposes arbitrary solver
and model settings. The editable entry selector accepts any entry path, including
nested entries such as `SIMPLE/nNonOrthogonalCorrectors`. Words, scalars, vectors,
lists and dictionary values can be read and written using `foamDictionary`.
**New case file** creates additional included dictionaries or field definitions.

This prototype provides generic editing for all text configuration parameters.
Specialized forms for individual turbulence, combustion and multiphase models
can be added on top of these controls. Native entry writes use OpenFOAM's
formatting and may rewrite comments. Full-file saves preserve the submitted text.
Foundation 14's default dictionary handling preserves function entries without
expanding them during validation.

Saves check the loaded file's SHA256 revision, validate dictionary syntax and
balanced delimiters, retain a `.foamdesk-backup`, and atomically replace the
file. Reload externally changed files before saving. Disable dictionary
validation when editing other text formats. Runtime parameter rereading depends
on the selected solver and `runTimeModifiable`. Static settings take effect at
the next appropriate meshing or solver operation.

The text editor handles files up to 2 MiB. Large field arrays and binary data
can be downloaded and visualized. The browser currently bounds listings at
20,000 files per case.

## Connection and data behavior

ZMQ uses an SSH-forwarded remote loopback endpoint with a per-agent capability
token. Case operations are confined to the workspace. SSH authenticates both
the host and user and encrypts the connection. Remote state is stored below
`~/.local/share/foamdesk`, including `cases`, `jobs`, `config.json`, versioned
payloads, the agent log and the installation log.

Commands and logs use compact requests. Live plots fetch new file bytes from a
saved offset every 1.5 seconds, with bounded plot histories and a bounded desktop
log view. Geometry and VTK outputs transfer on demand through SFTP. The default
export selects the latest time and boundary surfaces, and exports are compressed.
Remote job IDs, exit states and logs survive disconnects and agent replacement.
Launch requests carry retry identifiers to prevent duplicate jobs.

The local cache is stored in Qt's application data directory. Server registration,
scheduled cluster jobs and remote VTK rendering are future extensions. The current
prototype operates directly on the SSH host and supports one active operation
per case. Installers, cross-platform packaging and MPI execution require further
validation on the deployment targets. Linux serial OpenFOAM 14 operation and
Qt/VTK rendering have been exercised in this workspace.

## Validation

```sh
uv sync --frozen --group dev
uv run pytest
uv run ruff check foamdesk tests
```

To include the real OpenFOAM mesh/solver/export and cancellation checks, configure
the test installation explicitly.

```sh
FOAMDESK_TEST_BASHRC=/opt/openfoam14/etc/bashrc uv run pytest
```

The SSH integration test starts a temporary key-authenticated local SSH/SFTP
server, deploys the actual payload, verifies the forwarded agent, checks
authentication prompt relay, rejects invalid agent tokens, and reconnects.
With the test installation configured it also meshes a tutorial through SSH.
It needs local socket binding and network access for remote-environment PyZMQ
installation. The real OpenFOAM tests skip when that environment variable is
absent. Unit checks cover conflicting edits, arbitrary configuration round trips,
path boundaries, duplicate requests, monitoring replay and installation failure
logging.

Release and installation references are maintained by the Foundation.
[Download OpenFOAM](https://openfoam.org/download/)
[Ubuntu installation](https://openfoam.org/download/14-ubuntu/)
