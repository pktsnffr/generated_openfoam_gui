"""Triangulated geometry with named, selectable STL regions."""

import re
import warnings
from pathlib import Path

SOLID = re.compile(r"^solid\s+([^\n]+)\n(.*?)^endsolid[^\n]*", re.M | re.S)
VERTEX = re.compile(r"\bvertex\s+(\S+\s+\S+\s+\S+)")


def read_geometry(path):
    import numpy as np
    import pyvista as pv

    path = Path(path)
    # ASCII STL solid names are the region identifiers consumed by snappyHexMesh.
    with path.open("rb") as stream:
        ascii_stl = stream.read(5).lower() == b"solid"
    text = path.read_text(errors="ignore") if path.suffix.lower() == ".stl" and ascii_stl else ""
    points, labels, names = [], [], []
    for index, solid in enumerate(SOLID.finditer(text)):
        name, body = solid.groups()
        vertices = VERTEX.findall(body)
        if len(vertices) % 3:
            raise ValueError("An STL region contains an incomplete triangle")
        try:
            with warnings.catch_warnings():
                # NumPy versions differ on whether malformed input warns or raises.
                warnings.simplefilter("error", DeprecationWarning)
                coordinates = np.fromstring(" ".join(vertices), sep=" ")
        except (ValueError, DeprecationWarning):
            raise ValueError("An STL region contains invalid vertex coordinates") from None
        if coordinates.size != 3 * len(vertices):
            raise ValueError("An STL region contains invalid vertex coordinates")
        points.append(coordinates.reshape(-1, 3))
        labels.append(np.full(len(vertices) // 3, index))
        name = re.sub(r"\W", "_", name.strip())
        names.append(name if name and not name[0].isdigit() else f"surface_{name}")
    if names:
        points = np.concatenate(points)
        if not len(points):
            raise ValueError("The STL file contains no triangles")
        faces = np.column_stack(
            (np.full(len(points) // 3, 3), np.arange(len(points)).reshape(-1, 3))
        )
        mesh = pv.PolyData(points, faces)
        mesh.cell_data["RegionId"] = np.concatenate(labels)
        if len(names) > 1:
            return mesh, names
        base_name = names[0]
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

    faces = mesh.faces.reshape(-1, 4)[:, 1:]
    points = mesh.points
    labels = np.asarray(mesh.cell_data["RegionId"], dtype=np.intp)
    order = np.argsort(labels, kind="stable")
    offsets = np.r_[0, np.cumsum(np.bincount(labels, minlength=len(names)))]
    # Format each batch at NumPy's shortest round-trip precision.
    vector = "%s %s %s"
    facet = f"facet normal {vector}\nouter loop\n" + f"vertex {vector}\n" * 3 + "endloop\nendfacet"
    with Path(path).open("w") as stream:
        for index, name in enumerate(names):
            stream.write(f"solid {name}\n")
            stop = offsets[index + 1]
            for start in range(offsets[index], stop, 16384):
                triangles = points[faces[order[start : min(start + 16384, stop)]]]
                a, b, c = triangles.transpose(1, 0, 2)
                normals = np.cross(b - a, c - a)
                lengths = np.linalg.norm(normals, axis=1, keepdims=True)
                np.divide(normals, lengths, out=normals, where=lengths != 0)
                np.savetxt(stream, np.column_stack((normals, triangles.reshape(-1, 9))), fmt=facet)
            stream.write(f"endsolid {name}\n")
