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
through the desktop. The client automatically updates an older managed agent
when its job queue is idle. If work is queued or running, the client connects
to the current agent and reports the deferred update. Reconnect after the jobs
finish to apply it. The connection status displays the agent version.

If OpenFOAM is absent or differs from the target release, the desktop offers to
install Foundation 14. The server installer determines the installation method.
The **Install OpenFOAM 14** ribbon button appears only after the server reports
that no working OpenFOAM installation was found. Installation and environment
configuration run entirely in the server payload.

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

1. Select **New tutorial case** and pick a case from the server's installed
   OpenFOAM tutorials. Tutorial paths include the solver or example category.
   Some tutorials need preparation from their `Allrun` instructions. **Import
   remote case** copies an existing case into the workspace. Every newly created
   or imported case contains an empty `case.foam` marker, which ParaView can open
   with its OpenFOAM reader after downloading the full case.
2. Expand folders in the case browser. Edit dictionaries in the text editor and
   upload surfaces to `constant/geometry`. Cases with an existing legacy
   `constant/triSurface` folder keep using it. The tree also exposes the
   generated mesh in `constant/polyMesh` and any processor or time folders.
3. Set **CPUs**, choose `blockMesh`, and select **Start operation**. For one CPU,
   the order is `blockMesh`, `snappyHexMesh` when configured, `checkMesh`, and
   `solve`. For multiple CPUs, `decompose` comes before the parallel mesh and
   solver steps, and `reconstruct` follows the solve. Each successful operation
   selects the next applicable operation. Select **Start operation** to run it.
4. During `solve` or `restart`, the residual plot adds the first initial residual
   for each field at each solver iteration. Selecting a mesh or export job keeps
   the solver plot visible. Reselect a solver job to see its history or reconnect
   to replay the server log.
5. **Write and stop solver** sets `stopAt writeNow`. **Cancel selected job**
   terminates its process group. Choose `restart` to set `startFrom latestTime`
   and `stopAt endTime` before running again. Set a later `endTime` first.
6. Run `postprocess` with a function such as `vorticity`, or leave the function
   blank to use the case settings. Choose a result time and optional fields.
   To use a field from the tree, select a file such as `2.5/U` and click **Use
   selected result field**. The `export` operation uses the same time and field
   controls and can limit the VTK export to boundary surfaces. **Download and
   view VTK export** transfers the compressed export and opens it locally.

For a parallel case, FoamDesk creates a `scotch` decomposition dictionary when
needed and uses the CPU setting for `numberOfSubdomains`. For `simple` and
`hierarchical` decomposition, it also refactors `n` to match the CPU count and
keeps the configured split axes. For example, four divisions `(1 4 1)` on the y
axis become `(1 24 1)` at 24 CPUs. A previous dictionary remains in its backup.
Starting a parallel
job on an undecomposed mesh runs `decomposePar` first. Existing partitions are
reused when they match. If the CPU count changes, reconstruct any results you
want to keep before explicitly running `decompose` to replace the processor
directories. Reconstruct the latest result before serial post-processing or
exporting a decomposed case.

The operation box also accepts an executable and arguments, for example
`foamPostProcess -func vorticity -latestTime`. Shell syntax is available through
an explicit `bash -c` invocation if the account owner needs it.

For probes, forces and other function-object tables, configure the function
object in the case and expand its output folder under `postProcessing`. Double-click
a data table or select it and click **Monitor selected data file**. Time is taken
from the first column, and scalar or vector components are plotted from the
remaining columns. Double-click a supported geometry or VTK file to view it.
The viewer fetches the relative files referenced by a VTK collection. Use
**Download selected file** to save the selected file directly.

**Zip Download** saves the full selected case on this computer. The archive
contains the case folders, dictionaries, geometry, meshes, saved time steps,
processor results, and case outputs. Start the download when the case is idle.
The agent streams the ZIP directly over SSH. If the case uses a link to a file
outside the case directory, copy that dependency into the case first and update
the link. Internal relative links are recorded as ZIP symlink entries.

## Graphical meshing and local visualization

Select a case and open the **Meshing** tab. The app restores the last active
tab when it starts. **Load mesh settings** reloads the selected case on demand.
The editor loads expanded blockMesh vertices, hexahedral blocks and boundary
loops using the server's native `foamDictionary`. Edit cell counts per block,
vertex coordinates, patch names, mesh types and face loops. Coordinates in the
vertex table use the dictionary's units, and the renderer uses metres.

Select a row in **Block cells** to outline that block in 3D. In **Vertices**,
select one or more rows to show their IDs in the preview, or click a vertex
marker to select its row. To change a block definition, select the block,
turn on **Pick block corners in 3D**, choose a corner slot, and click the
replacement vertex. Review **Boundary loops** after changing connectivity
so patches still match exterior block faces. **Save mesh settings to server**
writes the ordered vertex IDs to `system/blockMeshDict`.

Pick a face to select its patch. The **Field conditions** tab edits each initial field's
boundary dictionary, including values and arbitrary OpenFOAM condition types.
**Move picked face to selected patch** changes loop membership graphically.
Shared block faces still require compatible subdivisions and grading.

**Upload geometry** accepts STL, OBJ, PLY and supported VTK surfaces, triangulates
them locally and uploads a named ASCII STL into the case. The server registers
it in `snappyHexMeshDict`, creates the standard meshing/quality configuration if
needed, and initializes new region conditions from a wall patch in the tutorial.
Review those conditions before solving. The geometry opens in the mesh preview
alongside the background block boundaries. Existing ASCII STL solid names are
retained; other inputs are grouped at sharp edges and disconnected components.
Use **Geometry regions** to rename boundaries and set their mesh types. Rectangle
selection can assign a subset of triangles to a new STL region. This writes the
updated geometry to the server; save the mesh settings afterward to register the
new region and its field conditions. Shapes do not determine physical inlet,
outlet or wall conditions automatically.

Set surface refinement levels and a point inside the fluid region, in metres,
then **Save mesh settings to server**. This saves blockMesh/snappyHexMesh entries
and initial-field boundary conditions, with revision checks and backups. Mesh
settings cannot be saved while a case operation is active. Run `blockMesh`,
`snappyHexMesh` where configured, and `checkMesh`. Imported surfaces and the
fluid point must fit the intended background mesh. Complex curved blocks,
code-generated topology, grading expressions, feature extraction, layer controls
and specialized region workflows remain available in **Case parameters**.
This editor provides polygon and triangle selection rather than a CAD modeller.

**View generated cells** exports the complete mesh from `constant`, without
solution fields, downloads its compressed output and opens it in the meshing
workspace. For a parallel mesh, it first reconstructs the constant mesh with
Foundation 14 `reconstructPar -noFields`. The optional checkbox
under **Mesh controls** does this after meshing completes. The preview reports
cell/element and node counts and initially selects the volume dataset. Native
polyhedral cells are retained in VTK so counts are not inflated by splitting
polyhedra into extra display elements.
Select surface-with-edges, wireframe or nodes to inspect distribution, or compute
**Cell sizes** and color by volume or area. Solution-field exports need reconstruction
before a serial export; mesh previews reconstruct the mesh automatically.

The **3D view** retains named VTK blocks and boundary surfaces. Choose a surface
and variable, then use **Cutting plane**, **Clip plane** or **Contour**. Drag the
plane widget for interactive cuts; set the contour value for an isosurface.
Vector contours use magnitude. Include the volume in an export for internal
cuts and contours. These filters run locally after the download and need no
additional network traffic. For very large datasets or ParaView's full filter,
animation and multi-region tools, download the entire case with **Zip Download**
and open `case.foam` in local ParaView. The built-in viewer supports rapid checks
and does not reproduce ParaView's full pipeline editor.

Right-click an `Allclean`, `AllClean` or `allClean` file in the case tree and select
**Clear case** to run that script on the server. Its own instructions determine
which generated data are removed. The case marker is restored afterward. Both
the job list and **Case operations** history belong to the selected case and are
loaded from persistent server records when switching cases. File saves, mesh
changes, geometry uploads and command launches are recorded there.

Toggle **Server console** in the ribbon to show the optional command workspace.
Commands execute through Bash in the selected case, with OpenFOAM initialized,
and use the existing job supervision, output logging and cancellation controls.
This is a command runner, not an interactive PTY; interactive programs should
use a separate SSH terminal.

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
balanced delimiters, retain the previous contents at
`.foamdesk-backups/<relative path>.foamdesk-backup`, and atomically replace the
file. Backups are kept outside time folders so OpenFOAM and ParaView do not
interpret old field definitions as additional fields. Legacy adjacent backups
are moved there before a case operation or ZIP download. Reload externally changed files before saving. Disable dictionary
validation when editing other text formats. Runtime parameter rereading depends
on the selected solver and `runTimeModifiable`. Static settings take effect at
the next appropriate meshing or solver operation.

The text editor handles files up to 2 MiB. Large field arrays and binary data
can be downloaded and visualized. The browser has no entry-count limit. It
checks for changed directories approximately every nine seconds and removes
deleted cases and folders. Unchanged listings are represented by a revision
instead of sending the complete tree again.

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

**Save case file to server** displays the saved remote path and records backups
on the server. Explicit downloads display their local destination. Viewer data
uses a temporary local directory. On close, the client cancels pending transfers,
releases its connection, and clears preview data and partial downloads. Finished
downloads, the connection profile, and trusted host keys persist locally. Case
data, job logs, and detached jobs persist on the server. Server coordination
files remain available for future connections, with their locks released when
the owning operation exits.

Server registration, scheduled cluster jobs and remote VTK rendering are future
extensions. The prototype operates directly on the SSH host and supports one
active operation per case. Installers and cross-platform packaging require
further validation on the deployment targets.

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
[OpenFOAM 14 case geometry](https://doc.cfd.direct/openfoam/user-guide-v14/snappyhexmesh)
[OpenFOAM 14 parallel workflow](https://doc.cfd.direct/openfoam/user-guide-v14/running-applications-parallel)

[ParaView OpenFOAM reader and case.foam](https://docs.paraview.org/en/latest/UsersGuide/dataIngestion.html#openfoam-files)
