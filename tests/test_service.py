import io
import os
import time
import uuid
import zipfile

import pytest

from foamdesk.client.monitor import Monitor
from foamdesk.server import installer
from foamdesk.server.archive import write_case_zip
from foamdesk.server.runtime import atomic_json
from foamdesk.server.service import Service


@pytest.fixture
def service(tmp_path):
    instance = Service(tmp_path / "agent")
    case = instance.case_path("example")
    (case / "system").mkdir(parents=True)
    (case / "system/controlDict").write_text("endTime 10;\n")
    return instance


def test_external_edits_are_preserved(service):
    original = service.read_file("example", "system/controlDict")
    file = service.file_path("example", "system/controlDict")
    file.write_text("endTime 30;\n")
    with pytest.raises(ValueError, match="changed"):
        service.save_file(
            "example", "system/controlDict", "endTime 20;", original["revision"], False
        )
    assert file.read_text() == "endTime 30;\n"


def test_save_preserves_backup_and_round_trips_unknown_parameters(service):
    original = service.read_file("example", "system/controlDict")
    text = '// custom solver option\ncustom { nested (1 2 3); }\n#include "moreOptions"\n'
    saved = service.save_file("example", "system/controlDict", text, original["revision"], False)
    assert service.read_file("example", "system/controlDict") == saved
    assert saved["text"] == text
    assert service.backup_path("example", "system/controlDict").read_text() == original["text"]


def test_case_paths_and_symlinks_cannot_escape(service, tmp_path):
    outside = tmp_path / "private"
    outside.write_text("private")
    service.file_path("example", "escape").symlink_to(outside)
    for path in ("../../private", str(outside), "escape"):
        with pytest.raises(ValueError, match="escapes"):
            service.read_file("example", path)
    with pytest.raises(ValueError):
        service.case_path("../outside")


def test_file_snapshot_tracks_structure_and_preserves_file_details(service, tmp_path):
    root = service.case_path("example")
    file = root / "system/controlDict"
    (root / "internal").symlink_to(file)
    (root / "external").symlink_to(tmp_path)
    (root / "outside-file").symlink_to(__file__)
    (root / ".foamdesk-backups").mkdir()
    first = service.file_snapshot("example")
    assert first["entries"] == [
        {"path": "system", "directory": True},
        {"path": "internal", "size": file.stat().st_size},
        {"path": "system/controlDict", "size": file.stat().st_size},
    ]
    file.write_text("endTime 1000;\n")
    assert service.file_snapshot("example", first["revision"])["entries"] is None
    assert service.files("example")[-1]["size"] == file.stat().st_size
    (root / "internal").unlink()
    assert service.file_snapshot("example", first["revision"])["entries"] == [
        first["entries"][0],
        {"path": "system/controlDict", "size": file.stat().st_size},
    ]


def test_duplicate_job_request_returns_existing_job(service):
    identifier = str(uuid.uuid4())
    expected = {"id": identifier, "status": "completed"}
    atomic_json(service.job_record(identifier), expected)
    assert service.start_job("example", "solve", identifier) == expected


def test_monitor_handles_fragmented_output_and_bounds_history():
    monitor = Monitor()
    monitor.feed("Time = 0.5s\nSolving for Ux, Initial res")
    monitor.feed("idual = 0.25, Final residual = 0.01\n")
    monitor.feed(
        "Solving for Ux, Initial residual = 0.1\nTime = 1.25s\n"
        "PIMPLE: Iteration 1\nSolving for Ux, Initial residual = 0.05\n"
        "PIMPLE: Iteration 2\nSolving for Ux, Initial residual = 0.02\n"
    )
    assert list(monitor.series["Ux"]) == [(1, 0.25), (2, 0.05), (3, 0.02)]
    for index in range(10010):
        monitor.feed(f"Time = {index}\nSolving for p, Initial residual = 1e-4, rest\n")
    assert len(monitor.series["p"]) == 10000


def test_install_failure_is_logged(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        installer,
        "installation_plan",
        lambda release: {"supported": True, "method": "apt", "codename": "noble"},
    )

    def fail(arguments, log):
        log.write(b"package-manager diagnostic\n")
        raise RuntimeError("simulated package failure")

    monkeypatch.setattr(installer, "tee_process", fail)
    with pytest.raises(RuntimeError, match="simulated"):
        installer.install(tmp_path)
    log = (tmp_path / "OpenFoamInstallLog.txt").read_text()
    assert "package-manager diagnostic" in log
    assert "INSTALLATION FAILED" in log


def test_installer_retains_signature_checks():
    foundation = installer.privileged_script({"method": "apt", "codename": "resolute"})
    opencfd = installer.privileged_script(
        {"method": "apt", "codename": "trixie", "release": "v2606"}
    )
    assert "http://dl.openfoam.org/ubuntu %s main" in foundation
    assert "https://dl.openfoam.org/gpg.key" in foundation
    assert "678184F120A87A475F6569726C0DAC728B29D817" in foundation
    assert "apt-get install -y --no-install-recommends openfoam14" in foundation
    assert "https://dl.openfoam.com/repos/deb %s main" in opencfd
    assert "DC93C096174122E256DA24063386DD74948D208F" in opencfd
    assert "signed-by=/etc/apt/keyrings/foamdesk-openfoam2606.gpg" in opencfd
    assert opencfd.index("rm -f /etc/apt/sources.list.d/foamdesk-openfoam2606.list") < (
        opencfd.index("apt-get update")
    )
    assert opencfd.index("fingerprints\" !=") < opencfd.index("--dearmor")
    assert 'install -m 0644 "$keys/keyring.gpg"' in opencfd
    assert "openfoam2606 openfoam2606-tutorials" in opencfd
    assert "--allow-unauthenticated" not in foundation + opencfd


def test_can_switch_between_registered_installations(service, tmp_path, monkeypatch):
    versions = {}
    programs = tmp_path / "bin"
    programs.mkdir()
    for command in ("blockMesh", "foamDictionary", "foamRun"):
        (programs / command).touch(mode=0o755)
    for version in ("14", "v2606"):
        script = tmp_path / version
        script.write_text(f'export WM_PROJECT_VERSION={version}\nexport PATH="{programs}:$PATH"\n')
        versions[version] = str(script)
    from foamdesk.server import service as server

    monkeypatch.setattr(
        server, "bashrc_candidates", lambda active, registered: dict.fromkeys([active, *registered])
    )

    assert service.dispatch("configure", {"bashrc": versions["14"]})["openfoam"]["version"] == "14"
    selected = service.dispatch("configure", {"bashrc": versions["v2606"]})
    assert selected["openfoam"]["family"] == "opencfd"
    assert {item["version"] for item in selected["openfoam_installations"]} == {"14", "v2606"}
    reopened = Service(service.state)
    assert reopened.dispatch("hello", {})["openfoam"]["version"] == "v2606"
    assert reopened.dispatch("configure", {"bashrc": versions["14"]})["openfoam"]["version"] == "14"


@pytest.fixture
def real_service(tmp_path):
    bashrc = os.environ.get("FOAMDESK_TEST_BASHRC")
    if not bashrc:
        pytest.skip("Set FOAMDESK_TEST_BASHRC to run the real OpenFOAM integration")
    instance = Service(tmp_path / "real-agent")
    instance.configure(bashrc)
    instance.create_case("pitzDaily")
    return instance


def wait_job(service, record):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        result = service.watch(record["id"])
        if result["job"]["status"] not in {"queued", "running"}:
            assert result["job"]["status"] == "completed", result["text"]
            return result
        time.sleep(0.2)
    service.cancel(record["id"])
    pytest.fail("OpenFOAM job exceeded the integration deadline")


def test_real_dictionary_edit_mesh_solve_export_and_reconnect(real_service):
    service = real_service
    path = "system/controlDict"
    original = service.read_file("pitzDaily", path)
    saved = service.entry("pitzDaily", path, "endTime", "3", original["revision"])
    saved = service.entry("pitzDaily", path, "writeInterval", "1", saved["revision"])
    assert service.entry("pitzDaily", path, "endTime")["value"] == "3"
    with pytest.raises(ValueError):
        service.save_file("pitzDaily", path, "broken {", saved["revision"])
    assert service.read_file("pitzDaily", path) == saved
    for operation in ["blockMesh", "checkMesh", "solve", "export"]:
        options = {"fields": ["p", "U"], "surface_only": True} if operation == "export" else {}
        job = service.start_job("pitzDaily", operation, str(uuid.uuid4()), **options)
        # Reconstruct the service while the detached job is running.
        recovered = Service(service.state)
        result = wait_job(recovered, job)
        assert result["job"]["exit_code"] == 0
        if operation == "solve":
            monitor = Monitor()
            assert [iteration for iteration, _ in monitor.feed(result["text"])["p"]] == [1, 2, 3]
    archive = service.file_path("pitzDaily", "foamdesk-export.zip")
    assert archive.stat().st_size > 1000
    import zipfile

    with zipfile.ZipFile(archive) as bundle:
        assert any(name.endswith((".vtk", ".vtu")) for name in bundle.namelist())
    revision = service.read_file("pitzDaily", path)["revision"]
    service.entry("pitzDaily", path, "endTime", "5", revision)
    restart = service.start_job("pitzDaily", "restart", str(uuid.uuid4()))
    restarted = wait_job(service, restart)
    assert "Time = 4" in restarted["text"]
    assert service.entry("pitzDaily", path, "startFrom")["value"] == "latestTime"


def test_real_parallel_solve_generates_decomposition_and_reconstructs(real_service):
    service = real_service
    case = "pitzDaily"
    path = "system/controlDict"
    saved = service.read_file(case, path)
    saved = service.entry(case, path, "endTime", "2", saved["revision"])
    service.entry(case, path, "writeInterval", "1", saved["revision"])
    wait_job(service, service.start_job(case, "blockMesh", str(uuid.uuid4())))
    dictionary = service.file_path(case, "system/decomposeParDict")
    assert not dictionary.exists()
    result = wait_job(service, service.start_job(case, "solve", str(uuid.uuid4()), processes=2))
    assert "numberOfSubdomains" in dictionary.read_text()
    assert "nProcs : 2" in result["text"]
    assert "Time = 2s" in result["text"]
    with pytest.raises(ValueError, match="partitions do not match"):
        service.start_job(case, "solve", str(uuid.uuid4()), processes=3)
    check = service.start_job(case, "checkMesh", str(uuid.uuid4()), processes=2)
    assert check["before"] == []
    wait_job(service, check)
    wait_job(service, service.start_job(case, "reconstruct", str(uuid.uuid4()), processes=2))
    assert service.file_path(case, "2/U").is_file()
    wait_job(
        service,
        service.start_job(
            case, "postprocess", str(uuid.uuid4()), result_time="2", function="vorticity"
        ),
    )
    assert service.file_path(case, "2/vorticity").is_file()


def test_real_geometric_decomposition_resizes_grid_to_24_cpus(real_service):
    service = real_service
    case = "pitzDaily"
    path = "system/decomposeParDict"
    original = (
        "FoamFile\n{ format ascii; class dictionary; object decomposeParDict; }\n"
        "numberOfSubdomains 4;\nmethod hierarchical;\n"
        "hierarchical { n (1 4 1); order xyz; }\n"
    )
    service.save_file(case, path, original, None)
    wait_job(service, service.start_job(case, "blockMesh", str(uuid.uuid4())))
    wait_job(service, service.start_job(case, "decompose", str(uuid.uuid4()), processes=24))
    assert service.entry(case, path, "numberOfSubdomains")["value"] == "24"
    assert service.entry(case, path, "hierarchical/n")["value"].strip("() ").split() == [
        "1",
        "24",
        "1",
    ]
    assert service.entry(case, path, "hierarchical/order")["value"] == "xyz"
    assert service.backup_path(case, path).read_text() == original
    assert len(list(service.case_path(case).glob("processor*"))) == 24


def test_case_zip_contents_and_locks(service):
    root = service.case_path("example")
    (root / "postProcessing/empty").mkdir(parents=True)
    (root / ".foamdesk-preview.zip").write_bytes(b"scratch")
    (root / "0").mkdir()
    (root / "0/U").write_bytes(b"velocity")
    (root / "0/U.foamdesk-backup").write_bytes(b"previous velocity")
    (root / "0/copiedU").symlink_to("U")
    bundle = io.BytesIO()
    with service.case_lock("example"), pytest.raises(ValueError, match="ZIP download"):
        write_case_zip(service, "example", bundle)
    write_case_zip(service, "example", bundle)
    with zipfile.ZipFile(bundle) as archive:
        assert "example/system/controlDict" in archive.namelist()
        assert "example/postProcessing/empty/" in archive.namelist()
        assert archive.read("example/0/U") == b"velocity"
        assert "example/0/U.foamdesk-backup" not in archive.namelist()
        assert archive.read("example/.foamdesk-backups/0/U.foamdesk-backup") == b"previous velocity"
        assert archive.read("example/0/copiedU") == b"U"
        assert "example/.foamdesk-preview.zip" not in archive.namelist()
    assert not (root / "0/U.foamdesk-backup").exists()
    (root / "outside").symlink_to(root.parent.parent)
    with pytest.raises(ValueError, match="outside the case"):
        write_case_zip(service, "example", io.BytesIO())


def test_real_tutorial_catalog_and_case_geometry(real_service):
    service = real_service
    tutorial = "incompressibleFluid/oscillatingInlet"
    assert tutorial in service.list_tutorials()
    service.create_case("other", tutorial=tutorial)
    assert service.file_path("other", "system/decomposeParDict").is_file()
    geometry = service.transfer_path("other", "constant/geometry/body.stl", upload=True)
    from pathlib import Path

    Path(geometry["path"]).write_text("solid body\nendsolid body\n")
    empty = service.file_path("other", "postProcessing/probes/1")
    empty.mkdir(parents=True)
    paths = {item["path"]: item for item in service.files("other")}
    assert paths["constant/geometry"]["directory"]
    assert paths["constant/geometry/body.stl"]["size"] > 0
    assert paths["postProcessing/probes/1"]["directory"]


def test_log_offset_replay_reads_only_new_bytes(service):
    job = str(uuid.uuid4())
    log = service.jobs / f"{job}.log"
    atomic_json(service.job_record(job), {"id": job, "log": str(log), "status": "completed"})
    log.write_text("first\n")
    first = service.watch(job)
    with log.open("a") as stream:
        stream.write("second\n")
    next_chunk = service.watch(job, first["offset"])
    assert next_chunk["text"] == "second\n"
    assert service.watch(job, first["offset"]) == next_chunk


def test_create_new_dictionary_does_not_overwrite_existing_file(service):
    created = service.save_file("example", "constant/customModel", "coefficient 5;\n", None, False)
    assert service.read_file("example", "constant/customModel") == created
    with pytest.raises(ValueError, match="changed"):
        service.save_file("example", "constant/customModel", "coefficient 8;\n", None, False)


def test_export_download_waits_for_the_current_export(service):
    archive = service.file_path("example", "foamdesk-export.zip")
    archive.write_bytes(b"old export")
    identifier = str(uuid.uuid4())
    atomic_json(
        service.job_record(identifier),
        {
            "id": identifier,
            "case": "example",
            "operation": "export",
            "status": "queued",
            "created": time.time(),
        },
    )
    with pytest.raises(ValueError, match="not completed"):
        service.transfer_path("example", "foamdesk-export.zip")


def test_real_cancellation_and_sampled_data_replay(real_service):
    service = real_service
    job = service.start_job(
        "pitzDaily",
        "custom",
        str(uuid.uuid4()),
        arguments=["python3", "-c", "import time; time.sleep(30)"],
    )
    service.cancel(job["id"])
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        record = service.watch(job["id"])["job"]
        if record["status"] == "cancelled":
            break
        time.sleep(0.2)
    assert record["status"] == "cancelled"
    assert service.cancel(job["id"]) == {"requested": False}
    assert not service.job_record(job["id"]).with_suffix(".cancel").exists()
    path = service.file_path("pitzDaily", "postProcessing/probes/0/U")
    path.parent.mkdir(parents=True)
    path.write_text("# Time velocity\n0 (1 2 3)\n")
    from foamdesk.client.monitor import TableMonitor

    monitor = TableMonitor()
    result = service.tail_file("pitzDaily", "postProcessing/probes/0/U")
    series = monitor.feed(result["text"])
    assert list(series["Column 3"]) == [(0.0, 3.0)]
    path.write_text("# restarted\n")
    assert service.tail_file("pitzDaily", "postProcessing/probes/0/U", result["offset"])["reset"]
