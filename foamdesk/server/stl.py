"""Inspect STL files in a case without a graphics stack on the agent."""

import gzip
import hashlib
import math
import os
import re
import struct
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

FACET = struct.Struct("<12fH")


def is_stl(path):
    return str(path).lower().removesuffix(".gz").endswith(".stl")


def surface_name(label):
    name = re.sub(r"[^a-zA-Z0-9_.-]", "_", label.strip()) or "surface"
    return name if name[0].isalpha() or name.startswith("_") else f"surface_{name}"


def revision(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def triangle_edges(triangle):
    a, b, c = triangle
    return (
        (a, b) if a <= b else (b, a),
        (b, c) if b <= c else (c, b),
        (c, a) if c <= a else (a, c),
    )


def edge_components(edges):
    """Return connected rims and whether each one is a closed loop."""
    neighbours = defaultdict(set)
    for a, b in edges:
        neighbours[a].add(b)
        neighbours[b].add(a)
    seen = set()
    components = []
    for start in sorted(neighbours):
        if start in seen:
            continue
        vertices = [start]
        seen.add(start)
        for vertex in vertices:
            for neighbour in neighbours[vertex] - seen:
                seen.add(neighbour)
                vertices.append(neighbour)
        components.append(
            (
                sorted((a, b) for a in vertices for b in neighbours[a] if a < b),
                all(len(neighbours[vertex]) == 2 for vertex in vertices),
            )
        )
    return components


def normal(a, b, c):
    u, v, w = (end - start for start, end in zip(a, b))
    x, y, z = (end - start for start, end in zip(a, c))
    cross = (v * z - w * y, w * x - u * z, u * y - v * x)
    size = math.hypot(*cross)
    if not size or not math.isfinite(size):
        raise ValueError("The STL contains a degenerate triangle")
    return tuple(value / size for value in cross)


def facets(stream):
    header = stream.read(84)
    count = struct.unpack_from("<I", header, 80)[0] if len(header) == 84 else 0
    # A binary STL may start with the word "solid".
    binary = not header.lstrip().lower().startswith(b"solid") or (
        count > 0 and stream.seek(0, os.SEEK_END) == 84 + FACET.size * count
    )
    if binary:
        stream.seek(84)
        for _ in range(count):
            data = stream.read(FACET.size)
            if len(data) != FACET.size:
                raise ValueError("The binary STL ends inside a triangle")
            record = FACET.unpack(data)
            yield 0, "", (record[3:6], record[6:9], record[9:12])
        if stream.read(1):
            raise ValueError("The binary STL triangle count does not match the file size")
        return

    stream.seek(0)
    solid = -1
    name = ""
    vertices = []
    for line in stream:
        words = line.split()
        if not words:
            continue
        tag, *values = words
        if tag.lower() == b"solid":
            solid += 1
            name = b" ".join(values).decode("ascii", errors="replace")
        elif tag.lower() == b"vertex":
            vertices.append(tuple(map(float, values)))
        elif tag.lower() == b"endfacet":
            if solid < 0 or len(vertices) != 3 or any(len(point) != 3 for point in vertices):
                raise ValueError("The ASCII STL contains an incomplete triangle")
            yield solid, name, tuple(vertices)
            vertices.clear()
    if vertices:
        raise ValueError("The ASCII STL ends inside a triangle")


class Surface:
    def __init__(self, path, *, split=False):
        self.points = []
        self.triangles = []
        self.normals = []
        self.names = []
        self.groups = []
        self.needs_preparation = False
        ids, solids, used = {}, {}, set()
        compressed = path.suffix.lower() == ".gz"
        with (gzip.open if compressed else Path.open)(path, "rb") as stream:
            for solid, label, points in facets(stream):
                if not all(math.isfinite(value) for point in points for value in point):
                    raise ValueError("The STL contains non-finite coordinates")
                if solid not in solids:
                    base = surface_name(label)
                    name = base
                    index = 2
                    while name in used:
                        name = f"{base}_{index}"
                        index += 1
                    solids[solid] = len(self.groups)
                    self.groups.append([])
                    self.names.append(name)
                    used.add(name)
                    self.needs_preparation |= name != label
                triangle = []
                for point in points:
                    if point not in ids:
                        ids[point] = len(self.points)
                        self.points.append(point)
                    triangle.append(ids[point])
                self.groups[solids[solid]].append(len(self.triangles))
                self.triangles.append(tuple(triangle))
                self.normals.append(normal(*points))
        if not self.triangles:
            raise ValueError("The STL contains no triangles")
        if len(self.groups) == 1 and (split or self.needs_preparation):
            self.split_sharp_edges()

    def split_sharp_edges(self):
        neighbours = defaultdict(list)
        for index, triangle in enumerate(self.triangles):
            for edge in triangle_edges(triangle):
                neighbours[edge].append(index)
        adjoining = defaultdict(list)
        minimum = math.cos(math.radians(35))
        for owners in neighbours.values():
            if len(owners) == 2:
                a, b = owners
                if sum(u * v for u, v in zip(self.normals[a], self.normals[b])) >= minimum:
                    adjoining[a].append(b)
                    adjoining[b].append(a)
        groups, seen = [], set()
        for start in range(len(self.triangles)):
            if start in seen:
                continue
            group = [start]
            seen.add(start)
            for face in group:
                for neighbour in adjoining[face]:
                    if neighbour not in seen:
                        seen.add(neighbour)
                        group.append(neighbour)
            groups.append(sorted(group))
        if len(groups) > 1:
            self.groups = groups
            self.names = [f"{self.names[0]}_{index}" for index in range(len(groups))]
            self.needs_preparation = True

    @property
    def bounds(self):
        points = iter(self.points)
        first = next(points, None)
        if first is None:
            return []
        min_x, min_y, min_z = first
        max_x, max_y, max_z = first
        for x, y, z in points:
            if x < min_x:
                min_x = x
            if y < min_y:
                min_y = y
            if z < min_z:
                min_z = z
            if x > max_x:
                max_x = x
            if y > max_y:
                max_y = y
            if z > max_z:
                max_z = z
        return [[min_x, max_x], [min_y, max_y], [min_z, max_z]]

    def is_planar(self, name):
        group = self.groups[self.names.index(name)]
        direction = self.normals[group[0]]
        origin = self.points[self.triangles[group[0]][0]]
        vertices = {i for face in group for i in self.triangles[face]}
        offsets = [tuple(a - b for a, b in zip(self.points[i], origin)) for i in vertices]
        tolerance = max(math.hypot(*offset) for offset in offsets) * 1e-7
        return all(
            abs(sum(a * b for a, b in zip(direction, offset))) <= tolerance for offset in offsets
        )

    def summary(self):
        patches = []
        for name, group in zip(self.names, self.groups):
            faces = [self.triangles[index] for index in group]
            counts = Counter(edge for face in faces for edge in triangle_edges(face))
            loops = edge_components([edge for edge, count in counts.items() if count == 1])
            loops.sort(key=lambda loop: min(self.points[i] for edge in loop[0] for i in edge))
            patches.append(
                {
                    "name": name,
                    "triangles": len(group),
                    "vertices": len({i for face in faces for i in face}),
                    "rims": [
                        {"vertices": len({i for edge in edges for i in edge}), "closed": closed}
                        for edges, closed in loops
                    ],
                }
            )
        return {
            "bounds": self.bounds,
            "triangles": len(self.triangles),
            "vertices": len(self.points),
            "patches": patches,
        }

    def write(self, path):
        # snappyHexMesh consumes named ASCII solids as independently addressable regions.
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".foamdesk-", delete=False) as f:
            temporary = Path(f.name)
        try:
            compressed = path.suffix.lower() == ".gz"
            with (gzip.open if compressed else Path.open)(temporary, "wt") as stream:
                for name, group in zip(self.names, self.groups):
                    stream.write(f"solid {name}\n")
                    for index in group:
                        n = " ".join(map(str, self.normals[index]))
                        stream.write(f"facet normal {n}\nouter loop\n")
                        for vertex in self.triangles[index]:
                            stream.write("vertex " + " ".join(map(str, self.points[vertex])) + "\n")
                        stream.write("endloop\nendfacet\n")
                    stream.write(f"endsolid {name}\n")
            temporary.chmod(path.stat().st_mode & 0o777)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
