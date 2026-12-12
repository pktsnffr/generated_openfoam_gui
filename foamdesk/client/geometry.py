"""Triangulated geometry with named, selectable STL regions."""

import re
from pathlib import Path


def read_geometry(path):
    import numpy as np
    import pyvista as pv

    path = Path(path)
    # ASCII STL solid names are the region identifiers consumed by snappyHexMesh.
    with path.open("rb") as stream:
        ascii_stl = stream.read(5).lower() == b"solid"
    text = path.read_text(errors="ignore") if path.suffix.lower() == ".stl" and ascii_stl else ""
    solids = re.findall(r"^solid\s+([^\n]+)\n(.*?)^endsolid[^\n]*", text, re.M | re.S)
    if solids:
        points, labels, names = [], [], []
        for index, (name, body) in enumerate(solids):
            vertices = re.findall(r"\bvertex\s+(\S+)\s+(\S+)\s+(\S+)", body)
            if len(vertices) % 3:
                raise ValueError("An STL region contains an incomplete triangle")
            points.extend([list(map(float, vertex)) for vertex in vertices])
            labels.extend([index] * (len(vertices) // 3))
            name = re.sub(r"\W", "_", name.strip())
            names.append(name if name and not name[0].isdigit() else f"surface_{name}")
        faces = np.column_stack((np.full(len(labels), 3), np.arange(len(points)).reshape(-1, 3)))
        mesh = pv.PolyData(np.array(points), faces)
        mesh.cell_data["RegionId"] = np.array(labels)
        if len(names) > 1:
            return mesh, names
        base_name = names[0]
        mesh = mesh.clean()
    else:
        mesh = pv.read(path)
        base_name = "surface"
    if isinstance(mesh, pv.MultiBlock):
        mesh = mesh.combine()
    if not isinstance(mesh, pv.PolyData):
        mesh = mesh.extract_surface()
    mesh = mesh.triangulate().clean()
    mesh = mesh.compute_normals(split_vertices=True, feature_angle=35).connectivity()
    ids = mesh.cell_data["RegionId"]
    count = int(ids.max()) + 1
    return mesh, [base_name if count == 1 else f"{base_name}_{index}" for index in range(count)]


def write_geometry(path, mesh, names):
    import numpy as np

    triangles = mesh.points[mesh.faces.reshape(-1, 4)[:, 1:]]
    labels = mesh.cell_data["RegionId"]
    with Path(path).open("w") as stream:
        for index, name in enumerate(names):
            stream.write(f"solid {name}\n")
            for a, b, c in triangles[labels == index]:
                normal = np.cross(b - a, c - a)
                length = np.linalg.norm(normal)
                normal = normal / length if length else normal
                stream.write("facet normal " + " ".join(map(str, normal)) + "\nouter loop\n")
                for vertex in (a, b, c):
                    stream.write("vertex " + " ".join(map(str, vertex)) + "\n")
                stream.write("endloop\nendfacet\n")
            stream.write(f"endsolid {name}\n")
