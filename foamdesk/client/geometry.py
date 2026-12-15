"""Triangulated geometry with named, selectable STL regions."""

import gzip
import re
import struct
import warnings
from collections import OrderedDict
from pathlib import Path

from foamdesk.server.stl import surface_name

SOLID = re.compile(
    r"^[ \t]*solid\b[ \t]*([^\n]*)\n(.*?)^[ \t]*endsolid\b[^\n]*", re.M | re.S | re.I
)
VERTEX = re.compile(r"\bvertex\s+(\S+\s+\S+\s+\S+)", re.I)


def read_geometry(path, *, split=True):
    import numpy as np
    import pyvista as pv

    path = Path(path)
    # ASCII STL solid names are the region identifiers consumed by snappyHexMesh.
    with path.open("rb") as stream:
        header = stream.read(84)
    binary_stl = (
        len(header) == 84
        and path.stat().st_size == 84 + 50 * struct.unpack_from("<I", header, 80)[0]
    )
    ascii_stl = not binary_stl and header.lstrip().lower().startswith(b"solid")
    text = path.read_text(errors="ignore") if path.suffix.lower() == ".stl" and ascii_stl else ""
    points, labels, names = [], [], []
    used = set()
    for solid in SOLID.finditer(text):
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
        if coordinates.size != 3 * len(vertices) or not np.isfinite(coordinates).all():
            raise ValueError("An STL region contains invalid vertex coordinates")
        if not len(coordinates):
            continue
        points.append(coordinates.reshape(-1, 3))
        labels.append(np.full(len(vertices) // 3, len(names)))
        base = surface_name(name)
        name = base
        suffix = 2
        while name in used:
            name = f"{base}_{suffix}"
            suffix += 1
        names.append(name)
        used.add(name)
    if names:
        points = np.concatenate(points)
        faces = np.column_stack(
            (np.full(len(points) // 3, 3), np.arange(len(points)).reshape(-1, 3))
        )
        mesh = pv.PolyData(points, faces)
        mesh.cell_data["RegionId"] = np.concatenate(labels)
        if len(names) > 1 or not split:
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
    if not mesh.n_faces:
        raise ValueError("The geometry contains no triangles")
    mesh = mesh.compute_normals(split_vertices=True, feature_angle=35).connectivity()
    ids = mesh.cell_data["RegionId"]
    count = int(ids.max()) + 1
    return mesh, [base_name if count == 1 else f"{base_name}_{index}" for index in range(count)]


class SurfaceTopology:
    """Index coincident STL vertices once, including across named patches."""

    def __init__(self, mesh):
        import numpy as np

        self.points, indices = np.unique(mesh.points, axis=0, return_inverse=True)
        self.triangles = indices.reshape(-1)[mesh.faces.reshape(-1, 4)[:, 1:]]
        self.regions = np.asarray(mesh.cell_data["RegionId"])
        self._patches = OrderedDict()

    def patch(self, region):
        import numpy as np

        if region in self._patches:
            self._patches.move_to_end(region)
            return self._patches[region]
        cells = np.flatnonzero(self.regions == region)
        triangles = self.triangles[cells]
        edges = triangles[:, ((0, 1), (1, 2), (2, 0))].reshape(-1, 2)
        edges.sort(axis=1)
        edges, counts = np.unique(edges, axis=0, return_counts=True)
        rim = edges[(counts == 1) & (edges[:, 0] != edges[:, 1])]
        result = cells, np.unique(triangles), rim
        self._patches[region] = result
        if len(self._patches) > 4:
            self._patches.popitem(last=False)
        return result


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
    path = Path(path)
    with (gzip.open if path.suffix.lower() == ".gz" else Path.open)(path, "wt") as stream:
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
