import copy
import json
import os
import time
import uuid

import pytest

from foamdesk.client.geometry import SurfaceTopology, read_geometry, write_geometry
from foamdesk.server.meshing import Meshing, foam_text, parse_value
from foamdesk.server.service import Service


def test_native_values_survive_json_transport():
    original = (
        '{ inlet { type fixedValue; value uniform (1 0 0); } "(upper|lower)Wall" { type noSlip; } }'
    )
    parsed = json.loads(json.dumps(parse_value(original)))
    assert parse_value(foam_text(parsed)) == parsed
    assert parse_value("[ mm ]") == "[mm]"


def test_named_stl_regions_round_trip(tmp_path):
    import numpy as np
    import pyvista as pv

    mesh = pv.Cube().triangulate()
    mesh.cell_data["RegionId"] = np.arange(mesh.n_cells) // 2
    names = [f"face_{i}" for i in range(6)]
    path = tmp_path / "body.stl"
    write_geometry(path, mesh, names)
    loaded, regions = read_geometry(path)
    assert regions == names
    assert loaded.n_cells == 12
    assert set(loaded.cell_data["RegionId"]) == set(range(6))
    topology = SurfaceTopology(loaded)
    # A cube has eight unique vertex IDs across the six separate STL solids.
    assert len(topology.points) == 8
    cells, vertices, rim = topology.patch(0)
    assert len(cells) == 2
    assert len(vertices) == len(rim) == 4
    np.testing.assert_array_equal(vertices, np.unique(rim))
    # Both triangles share the diagonal, which is not on the rim.
    assert np.all(
        np.linalg.norm(topology.points[rim[:, 1]] - topology.points[rim[:, 0]], axis=1) == 1
    )


def test_surface_topology_patch_cache_is_bounded_and_rebuilt_for_new_surface():
    import numpy as np
    import pyvista as pv

    mesh = pv.Cube().triangulate()
    mesh.cell_data["RegionId"] = np.arange(mesh.n_cells) // 2
    topology = SurfaceTopology(mesh)
    first = topology.patch(0)
    assert topology.patch(0) is first
    for region in range(1, 5):
        topology.patch(region)
    assert topology.patch(0) is not first

    mesh.cell_data["RegionId"] = np.zeros(mesh.n_cells, dtype=int)
    replacement = SurfaceTopology(mesh)
    assert len(replacement.patch(0)[0]) == mesh.n_cells


def test_tree_snapshot_has_no_entry_cap_and_tracks_deletions(tmp_path):
    service = Service(tmp_path)
    root = service.case_path("large")
    folder = root / "processor0/0"
    folder.mkdir(parents=True)
    for i in range(20001):
        (folder / str(i)).touch()
    first = service.file_snapshot("large")
    assert len(first["entries"]) == 20003
    assert service.file_snapshot("large", first["revision"])["entries"] is None
    import shutil

    shutil.rmtree(root / "processor0")
    assert service.file_snapshot("large", first["revision"])["entries"] == []
    service.record_history("large", "operation in large")
    assert service.history("other") == []
    assert service.history("large")[0]["message"] == "operation in large"


@pytest.fixture
def meshing_service(tmp_path):
    bashrc = os.environ.get("FOAMDESK_TEST_BASHRC")
    if not bashrc:
        pytest.skip("Set FOAMDESK_TEST_BASHRC for native meshing validation")
    service = Service(tmp_path / "agent")
    service.configure(bashrc)
    service.create_case("mesh")
    return service


def completed(service, job):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        result = service.watch(job["id"])
        if result["done"]:
            assert result["job"]["status"] == "completed", result["text"]
            return result
        time.sleep(0.1)
    service.cancel(job["id"])
    pytest.fail("Native meshing job timed out")


def test_native_mesh_settings_cells_bc_conflicts_clear_and_marker(meshing_service):
    service = meshing_service
    editor = Meshing(service, "mesh")
    assert (editor.root / "case.foam").read_bytes() == b""
    data = json.loads(json.dumps(editor.state()))
    assert data["scale"] == [0.001] * 3
    data["blocks"][0]["cells"][0] = 9
    data["patches"][0]["name"] = "feed"
    field = next(f for f in data["fields"] if f["path"] == "0/U")
    field["boundaries"]["inlet"] = parse_value("{ type fixedValue; value uniform (5 0 0); }")
    stale = copy.deepcopy(data)
    saved = service.dispatch("save_mesh_settings", {"case": "mesh", "settings": data})
    assert saved["blocks"][0]["cells"][0] == 9
    assert saved["patches"][0]["name"] == "feed"
    assert (
        next(f for f in saved["fields"] if f["path"] == "0/U")["boundaries"]["feed"]
        == field["boundaries"]["inlet"]
    )
    with pytest.raises(ValueError, match="changed"):
        Meshing(service, "mesh").apply(stale)
    result = completed(service, service.start_job("mesh", "blockMesh", str(uuid.uuid4())))
    assert "nCells: 11955" in result["text"]
    completed(service, service.start_job("mesh", "export", str(uuid.uuid4()), surface_only=False))
    assert service.file_path("mesh", "foamdesk-export.zip").stat().st_size > 1000
    script = editor.root / "Allclean"
    script.write_text("#!/bin/sh\nrm -rf constant/polyMesh\nrm -f case.foam\n")
    completed(
        service, service.start_job("mesh", "clear", str(uuid.uuid4()), arguments=["Allclean"])
    )
    assert not (editor.root / "constant/polyMesh").exists()
    assert (editor.root / "case.foam").is_file()
    assert any("save_mesh_settings" in event["message"] for event in service.history("mesh"))


def test_block_vertex_assignment_validates_topology_and_preserves_grading(meshing_service):
    service = meshing_service
    path = "system/blockMeshDict"
    old = service.read_file("mesh", path)
    source = """FoamFile { format ascii; class dictionary; object blockMeshDict; }
vertices ((0 0 0) (1 0 0) (1 1 0) (0 1 0) (0 0 1) (1 0 1) (1 1 1) (0 1 1)
          (-1 0 0) (-1 1 0) (-1 0 1) (-1 1 1));
ratio 2;
cells 4;
blocks (hex (0 1 2 3 4 5 6 7) fluid ($cells 4 4) simpleGrading ($ratio 1 1));
boundary (inlet {type patch; faces ((0 4 7 3));});
"""
    service.save_file("mesh", path, source, old["revision"])
    params = {"case": "mesh"}
    settings = service.dispatch("mesh_settings", params)

    for change, error in (
        ({"index": 1}, "block selection"),
        ({"vertices": [0, 1, 2, 3, 4, 5, 6, 12]}, "eight valid vertex IDs"),
        ({"vertices": [0, 1, 2, 3, 4, 5, 6]}, "eight valid vertex IDs"),
        ({"vertices": [8, 1, 2, 9, 10, 5, 6, 11]}, "Boundary inlet face"),
    ):
        invalid = copy.deepcopy(settings)
        invalid["blocks"][0].update(change)
        with pytest.raises(ValueError, match=error):
            service.dispatch("save_mesh_settings", {**params, "settings": invalid})

    duplicate = {**settings, "blocks": settings["blocks"] * 2}
    with pytest.raises(ValueError, match="repeated block selection"):
        service.dispatch("save_mesh_settings", {**params, "settings": duplicate})
    assert service.read_file("mesh", path)["text"] == source
    settings["blocks"][0]["vertices"] = [8, 1, 2, 9, 10, 5, 6, 11]
    settings["patches"][0]["faces"] = [[8, 10, 11, 9]]
    saved = service.dispatch("save_mesh_settings", {**params, "settings": settings})
    assert saved["blocks"] == settings["blocks"]
    blocks = parse_value(service.entry("mesh", path, "blocks")["value"])
    assert blocks == [
        "hex",
        [8, 1, 2, 9, 10, 5, 6, 11],
        "fluid",
        ["$cells", 4, 4],
        "simpleGrading",
        ["$ratio", 1, 1],
    ]
    result = completed(service, service.start_job("mesh", "blockMesh", str(uuid.uuid4())))
    assert "nCells: 64" in result["text"]


def test_custom_geometry_is_used_by_native_snappy(meshing_service):
    import numpy as np
    import pyvista as pv

    service = meshing_service
    editor = Meshing(service, "mesh")
    path = "system/blockMeshDict"
    old = service.read_file("mesh", path)
    service.save_file(
        "mesh",
        path,
        """FoamFile { format ascii; class dictionary; object blockMeshDict; }
    vertices ((-1 -1 -1) (1 -1 -1) (1 1 -1) (-1 1 -1) (-1 -1 1) (1 -1 1) (1 1 1) (-1 1 1));
    blocks (hex (0 1 2 3 4 5 6 7) (8 8 8) simpleGrading (1 1 1));
    boundary (inlet {type patch; faces ((0 4 7 3));} outlet {type patch; faces ((1 2 6 5));}
      upperWall {type wall; faces ((3 7 6 2));} lowerWall {type wall; faces ((0 1 5 4) (0 3 2 1) (4 5 6 7));});
    """,
        old["revision"],
    )
    remote = "constant/geometry/body.stl"
    file = service.transfer_path("mesh", remote, upload=True)["path"]
    sphere = pv.Sphere(radius=0.35, theta_resolution=12, phi_resolution=12).triangulate()
    sphere.cell_data["RegionId"] = np.zeros(sphere.n_cells, dtype=int)
    write_geometry(file, sphere, ["bodyWall"])
    settings = service.dispatch(
        "register_geometry", {"case": "mesh", "path": remote, "regions": ["bodyWall"]}
    )
    settings["inside_point"] = [0.8, 0, 0]
    surface = settings["surfaces"][0]
    surface["level"] = [1, 1]
    surface["regions"] = {"bodyWall": "obstacle"}
    for field in settings["fields"]:
        field["boundaries"]["obstacle"] = field["boundaries"].pop("bodyWall")
    service.dispatch("save_mesh_settings", {"case": "mesh", "settings": settings})
    completed(service, service.start_job("mesh", "blockMesh", str(uuid.uuid4())))
    result = completed(
        service, service.start_job("mesh", "snappyHexMesh", str(uuid.uuid4()), processes=2)
    )
    assert "body.stl" in result["text"] or "body" in result["text"]
    preview = service.start_job("mesh", "export", str(uuid.uuid4()), mesh_only=True)
    assert preview["before"][0][0] == "reconstructPar"
    completed(service, preview)
    import zipfile

    output = editor.root / "preview"
    with zipfile.ZipFile(editor.root / "foamdesk-export.zip") as archive:
        archive.extractall(output)
    volume = pv.read(next(path for path in output.rglob("*.vtk") if path.parent.name == "VTK"))
    assert volume.n_cells > 512
    assert volume.n_cells == len(set(volume.cell_data["cellID"]))
    assert "U" not in volume.array_names
    boundary = (editor.root / "constant/polyMesh/boundary").read_text()
    assert "obstacle" in boundary
    assert len(service.history("mesh")) >= 3


def test_server_stl_creates_background_and_native_patch_types(meshing_service):
    import re
    import shutil

    import pyvista as pv

    service = meshing_service
    case = "cylinder"
    root = service.case_path(case)
    seed = service.case_path("mesh")
    shutil.copytree(seed, root)
    (root / "system/blockMeshDict").unlink()
    (root / "system/snappyHexMeshDict").unlink(missing_ok=True)

    folder = "triSurface" if service.uses_opencfd() else "geometry"
    path = f"constant/{folder}/cylinder.stl"
    target = service.file_path(case, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    cylinder = (
        pv.Cylinder(center=(1.7, 1.2, 1.1), direction=(0, 0, 1), height=1.5, resolution=24)
        .clean()
        .triangulate()
        .subdivide(1, subfilter="linear")
    )
    cylinder.save(target, binary=True)
    original = target.read_bytes()
    params = {"case": case, "path": path}
    readonly = service.dispatch("inspect_surface", params)
    assert target.read_bytes() == original
    assert sorted(len(patch["rims"]) for patch in readonly["patches"]) == [1, 1, 2]

    prepared = service.dispatch("inspect_surface", {**params, "prepare": True, "register": True})
    assert prepared["prepared"]
    assert service.backup_path(case, path).read_bytes() == original
    names = [patch["name"] for patch in prepared["patches"]]
    assert list(prepared["settings"]["surfaces"][0]["regions"]) == names
    assert all(
        rim == {"vertices": 48, "closed": True}
        for patch in prepared["patches"]
        for rim in patch["rims"]
    )
    assert (
        service.dispatch("inspect_surface", {**params, "prepare": True})["revision"]
        == prepared["revision"]
    )

    domain = {
        **params,
        "surface_revision": prepared["revision"],
        "block_revision": None,
        "padding": 0.85,
        "cells": [24, 24, 28],
    }
    with pytest.raises(ValueError, match="STL changed"):
        service.dispatch("create_background_mesh", {**domain, "surface_revision": "stale"})
    state = service.dispatch("create_background_mesh", domain)
    with pytest.raises(ValueError, match="changed"):
        service.dispatch("create_background_mesh", domain)
    assert state["blocks"][0]["cells"] == domain["cells"]
    assert all(
        low < point < bound[0]
        for point, bound, low in zip(
            state["inside_point"], prepared["bounds"], state["vertices"][0]
        )
    )
    bad = copy.deepcopy(state)
    wall = next(patch["name"] for patch in prepared["patches"] if len(patch["rims"]) == 2)
    bad["region_types"] = {wall: "symmetryPlane"}
    with pytest.raises(ValueError, match="curved"):
        service.dispatch("save_mesh_settings", {"case": case, "settings": bad})

    cap = next(name for name in names if name != wall)
    state["surfaces"][0]["regions"][cap] = "cylinderCap"
    state["region_types"] = {"cylinderCap": "symmetryPlane"}
    state["patches"][2].update(name="sideSymmetry", type="symmetryPlane")
    saved = service.dispatch("save_mesh_settings", {"case": case, "settings": state})
    assert saved["patches"][0]["type"] == "inlet"
    assert saved["patches"][1]["type"] == "outlet"
    for field in saved["fields"]:
        assert field["boundaries"]["sideSymmetry"]["type"] == "symmetryPlane"
        assert field["boundaries"]["cylinderCap"]["type"] == "symmetryPlane"

    for operation in ("blockMesh", "snappyHexMesh", "checkMesh"):
        result = completed(service, service.start_job(case, operation, str(uuid.uuid4())))
    assert "Mesh OK." in result["text"]
    boundary = (root / "constant/polyMesh/boundary").read_text()
    for name, kind in (
        ("inlet", "patch"),
        ("outlet", "patch"),
        ("sideSymmetry", "symmetryPlane"),
        ("cylinderCap", "symmetryPlane"),
        (wall, "wall"),
    ):
        assert re.search(
            rf"\b{name}\s*\{{\s*type\s+{kind}\s*;[^{{}}]*nFaces\s+[1-9]\d*",
            boundary,
        ), boundary
