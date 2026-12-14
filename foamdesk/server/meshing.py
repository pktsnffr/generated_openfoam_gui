"""Graphical mesh settings backed by OpenFOAM's own dictionary reader."""

import copy
import json
import math
import re
import tempfile
from collections import Counter
from pathlib import Path

from . import stl
from .runtime import ACTIVE_JOBS, atomic_write, run_foam

TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|[{}\[\]();]|[^\s{}\[\]();]+')
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
BLOCK = "system/blockMeshDict"
SNAPPY = "system/snappyHexMeshDict"
FLOW_ROLES = ("inlet", "outlet")
CONSTRAINTS = {"empty", "symmetry", "symmetryPlane", "wedge", "cyclic", "cyclicAMI", "cyclicACMI"}
# Local corner order in OpenFOAM's hex cell model.
HEX_FACES = (
    (0, 4, 7, 3),
    (1, 2, 6, 5),
    (0, 1, 5, 4),
    (3, 7, 6, 2),
    (0, 3, 2, 1),
    (4, 5, 6, 7),
)


def parse_value(text):
    text = re.sub(
        r'"(?:\\.|[^"\\])*"|/\*.*?\*/|//[^\n]*',
        lambda match: match[0] if match[0].startswith('"') else " ",
        text,
        flags=re.S,
    )
    tokens = TOKEN.findall(text)
    position = 0

    def read():
        nonlocal position
        token = tokens[position]
        position += 1
        if token == "(":
            result = []
            while tokens[position] != ")":
                result.append(read())
            position += 1
            return result
        if token == "[":
            units = []
            while tokens[position] != "]":
                units.append(tokens[position])
                position += 1
            position += 1
            return "[" + " ".join(units) + "]"
        if token == "{":
            result = {}
            while tokens[position] != "}":
                key = read()
                value = read()
                extra = [value]
                if not isinstance(value, dict):
                    while tokens[position] not in {";", "}"}:
                        extra.append(read())
                result[key] = value if len(extra) == 1 else {"__foam_tokens__": extra}
                if tokens[position] == ";":
                    position += 1
            position += 1
            return result
        if token.startswith('"'):
            return json.loads(token)
        if re.fullmatch(r"[+-]?\d+", token):
            return int(token)
        if re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", token):
            return float(token)
        return token

    try:
        return read()
    except (IndexError, TypeError) as error:
        raise ValueError("This dictionary expression needs the text editor") from error


def foam_text(value):
    if isinstance(value, dict) and "__foam_tokens__" in value:
        return " ".join(map(foam_text, value["__foam_tokens__"]))
    if isinstance(value, dict):
        return (
            "{ "
            + " ".join(
                f"{foam_text(key)} {json.dumps(item) if key in {'file', 'fileName'} and isinstance(item, str) else foam_text(item)};"
                for key, item in value.items()
            )
            + " }"
        )
    if isinstance(value, list):
        return "(" + " ".join(map(foam_text, value)) + ")"
    if isinstance(value, tuple):
        return " ".join(map(foam_text, value))
    text = str(value)
    return json.dumps(text) if any(char.isspace() or char in '{}();"' for char in text) else text


def patch_kind(info, default):
    kind = info.get("type", default)
    groups = info.get("inGroups", [])
    if kind == "patch" and isinstance(groups, list):
        return next((role for role in FLOW_ROLES if role in groups), kind)
    return kind


def set_patch_kind(info, kind):
    if not WORD.fullmatch(kind):
        raise ValueError("Choose a valid OpenFOAM patch type")
    info["type"] = "patch" if kind in FLOW_ROLES else kind
    groups = info.get("inGroups", [])
    if isinstance(groups, list):
        groups = [group for group in groups if group not in FLOW_ROLES]
        if kind in FLOW_ROLES:
            groups.append(kind)
        if groups:
            info["inGroups"] = groups
        else:
            info.pop("inGroups", None)


def background_box(bounds, padding, cells):
    low = [axis[0] - padding for axis in bounds]
    high = [axis[1] + padding for axis in bounds]
    if not 0 < padding or not all(
        a < lower <= upper < b and math.isfinite(b - a)
        for (lower, upper), a, b in zip(bounds, low, high)
    ):
        raise ValueError("Use finite positive padding around the STL, in metres")
    if len(cells) != 3 or any(type(n) is not int or not 1 <= n <= 10000 for n in cells):
        raise ValueError("Use three cell counts between 1 and 10,000")
    vertices = [
        [high[i] if upper else low[i] for i, upper in enumerate(vertex)]
        for vertex in (
            (0, 0, 0),
            (1, 0, 0),
            (1, 1, 0),
            (0, 1, 0),
            (0, 0, 1),
            (1, 0, 1),
            (1, 1, 1),
            (0, 1, 1),
        )
    ]
    names = ("inlet", "outlet", "yMin", "yMax", "zMin", "zMax")
    boundary = []
    for name, face in zip(names, HEX_FACES):
        info = {"faces": [list(face)]}
        set_patch_kind(info, name if name in FLOW_ROLES else "wall")
        boundary.extend((name, info))
    blocks = ["hex", list(range(8)), cells, "simpleGrading", [1, 1, 1]]
    point = [a + min(padding * 0.4, (b - a) / (3 * count)) for a, b, count in zip(low, high, cells)]
    if any(not a < coord < b for a, coord, b in zip(low, point, high)):
        raise ValueError("Increase the padding to place a fluid point inside the box")
    source = (
        "FoamFile { format ascii; class dictionary; object blockMeshDict; }\n"
        f"vertices {foam_text(vertices)};\n"
        f"blocks {foam_text(blocks)};\n"
        f"boundary {foam_text(boundary)};\n"
    )
    return source, point


def hex_block_positions(blocks):
    """Map each hex block's cell tuple offset to its vertex tuple offset."""
    positions = {}
    for offset, item in enumerate(blocks):
        if item != "hex" or offset + 2 >= len(blocks):
            continue
        corners = blocks[offset + 1]
        if not isinstance(corners, list) or len(corners) != 8:
            continue
        cells = offset + (3 if isinstance(blocks[offset + 2], str) else 2)
        if cells < len(blocks) and isinstance(blocks[cells], list) and len(blocks[cells]) == 3:
            positions[cells] = offset + 1
    return positions


def face_loop(vertices):
    # Ignore starting corner, direction, and adjacent repeats in collapsed cells.
    face = tuple(vertex for i, vertex in enumerate(vertices) if vertex != vertices[i - 1])
    return min(
        (loop[i:] + loop[:i] for loop in (face, face[::-1]) for i in range(len(face))),
        default=(),
    )


def check_patch_faces(old_blocks, blocks, vertex_positions, old_boundary, boundary):
    def block_faces(values):
        return Counter(
            face_loop([values[position][corner] for corner in face])
            for position in vertex_positions
            for face in HEX_FACES
        )

    old_faces = block_faces(old_blocks)
    exterior = block_faces(blocks)
    old_loops = {face_loop(face) for patch in old_boundary[1::2] for face in patch.get("faces", [])}
    assigned = set()
    for name, patch in zip(boundary[::2], boundary[1::2]):
        for face in patch.get("faces", []):
            loop = face_loop(face)
            if loop in old_loops and loop not in old_faces and loop not in exterior:
                continue  # Keep existing faces from block types the editor does not expose.
            if exterior[loop] != 1 or loop in assigned:
                raise ValueError(
                    f"Boundary {name} face {' '.join(map(str, face))} must match a unique exterior "
                    "block face. Update the boundary loop along with the block vertices."
                )
            assigned.add(loop)


class Meshing:
    def __init__(self, service, case):
        self.service = service
        self.case = case
        self.root = service.case_path(case)
        self.cache = {}
        self.created = []

    def value(self, path, key, default=None):
        try:
            if path not in self.cache:
                text = run_foam(
                    self.service.bashrc,
                    ["foamDictionary", str(self.root / path), "-case", str(self.root), "-expand"],
                )
                self.cache[path] = parse_value("{ " + text + " }")
            return copy.deepcopy(self.cache[path][key])
        except KeyError:
            if default is not None:
                return default
            raise ValueError(f"{key} is missing from {path}") from None
        except ValueError:
            if default is not None:
                return default
            raise

    def state(self):
        result = {
            "revisions": {},
            "vertices": [],
            "blocks": [],
            "patches": [],
            "surfaces": [],
            "fields": [],
            "scale": [1, 1, 1],
            "inside_point": [0, 0, 0],
        }
        paths = [BLOCK, SNAPPY]
        if (self.root / BLOCK).exists():
            result["vertices"] = [
                [float(number) for number in point] for point in self.value(BLOCK, "vertices")
            ]
            units = self.value(BLOCK, "units", "[m]")
            scale = self.value(BLOCK, "scale", self.value(BLOCK, "convertToMeters", "1"))
            factor = {"[mm]": 0.001, "[cm]": 0.01, "[m]": 1, "[km]": 1000}.get(units, 1)
            result["scale"] = [
                float(value) * factor
                for value in (scale if isinstance(scale, list) else [scale] * 3)
            ]
            blocks = self.value(BLOCK, "blocks")
            for index, corners in hex_block_positions(blocks).items():
                result["blocks"].append(
                    {
                        "index": index,
                        "vertices": list(map(int, blocks[corners])),
                        "cells": list(map(int, blocks[index])),
                    }
                )
            boundary = self.value(BLOCK, "boundary", [])
            for name, info in zip(boundary[::2], boundary[1::2]):
                result["patches"].append(
                    {
                        "name": name,
                        "original": name,
                        "type": patch_kind(info, "patch"),
                        "faces": [[int(i) for i in face] for face in info.get("faces", [])],
                    }
                )
        geometry = self.value(SNAPPY, "geometry", {}) if (self.root / SNAPPY).exists() else {}
        controls = self.value(SNAPPY, "castellatedMeshControls", {}) if geometry else {}
        result["inside_point"] = list(
            map(float, controls.get("insidePoint", controls.get("locationInMesh", [0, 0, 0])))
        )
        for folder in ("constant/geometry", "constant/triSurface"):
            for file in sorted((self.root / folder).glob("*")):
                if not file.is_file() or not file.resolve().is_relative_to(self.root):
                    continue
                key = next(
                    (
                        key
                        for key, value in geometry.items()
                        if key == file.name or value.get("file") == file.name
                    ),
                    None,
                )
                info = geometry.get(key, {})
                name = info.get("name", key or re.sub(r"\W", "_", file.name.split(".")[0]))
                refinement = controls.get("refinementSurfaces", {}).get(name, {})
                regions = info.get("regions", {})
                result["surfaces"].append(
                    {
                        "file": file.relative_to(self.root).as_posix(),
                        "name": name,
                        "enabled": key is not None,
                        "level": list(map(int, refinement.get("level", [1, 1]))),
                        "type": refinement.get("patchInfo", {}).get("type", "wall"),
                        "region_types": {
                            region: patch_kind(
                                refinement.get("regions", {}).get(region, {}).get("patchInfo", {}),
                                "wall",
                            )
                            for region in regions
                        },
                        "regions": {
                            region: data.get("name", region) for region, data in regions.items()
                        },
                    }
                )
        for path in sorted((self.root / "0").glob("*")):
            if (
                path.is_file()
                and not path.name.startswith(".")
                and not path.name.endswith(".foamdesk-backup")
            ):
                boundaries = self.value(path.relative_to(self.root).as_posix(), "boundaryField", {})
                if boundaries:
                    paths.append(path.relative_to(self.root).as_posix())
                    result["fields"].append({"path": paths[-1], "boundaries": boundaries})
        for path in paths:
            if (self.root / path).is_file():
                result["revisions"][path] = self.service.read_file(self.case, path)["revision"]
            else:
                result["revisions"][path] = None
        return result

    def create_background(self, path, surface_revision, block_revision, padding, cells):
        if any(job["status"] in ACTIVE_JOBS for job in self.service.list_jobs(self.case)):
            raise ValueError(
                "Wait for the active case operation to finish before creating the domain"
            )
        file = self.service.surface_file(self.case, path)
        if stl.revision(file) != surface_revision:
            raise ValueError("The STL changed on the server. Open it again.")
        surface = stl.Surface(file)
        if surface.needs_preparation or stl.revision(file) != surface_revision:
            raise ValueError(
                "Open the STL in the meshing workspace again before creating the domain"
            )
        source, point = background_box(surface.bounds, float(padding), cells)
        old = self.service.read_file(self.case, BLOCK) if (self.root / BLOCK).exists() else None
        self.service.save_file(self.case, BLOCK, source, block_revision)
        try:
            settings = self.state()
            selected = next(item for item in settings["surfaces"] if item["file"] == path)
            names = selected["regions"]
            selected.update(
                enabled=True, regions={name: names.get(name, name) for name in surface.names}
            )
            settings["inside_point"] = point
            return self.apply(settings)
        except Exception:
            if old is None:
                (self.root / BLOCK).unlink(missing_ok=True)
            else:
                atomic_write(self.root / BLOCK, old["text"].encode())
            raise

    def ensure_snappy(self):
        if (self.root / SNAPPY).exists():
            return
        if not (self.root / "system/meshQualityDict").exists():
            self.service.save_file(
                self.case,
                "system/meshQualityDict",
                '#includeEtc "caseDicts/mesh/generation/meshQualityDict.cfg"\n',
                None,
            )
            self.created.append(self.root / "system/meshQualityDict")
        point_key = "locationInMesh" if self.service.uses_opencfd() else "insidePoint"
        self.service.save_file(
            self.case,
            SNAPPY,
            "FoamFile { format ascii; class dictionary; object snappyHexMeshDict; }\n"
            '#includeEtc "caseDicts/mesh/generation/snappyHexMeshDict.cfg"\n'
            "castellatedMesh true; snap true; addLayers false; mergeTolerance 1e-6;\n"
            "geometry {}\ncastellatedMeshControls { refinementSurfaces {} refinementRegions {} "
            f"{point_key} (0 0 0); }}\n",
            None,
        )
        self.created.append(self.root / SNAPPY)
        self.cache.pop(SNAPPY, None)

    def apply(self, settings):
        self.created = []
        try:
            return self._apply(settings)
        except Exception:
            for path in self.created:
                path.unlink(missing_ok=True)
                self.service.backup_path(self.case, path.relative_to(self.root)).unlink(
                    missing_ok=True
                )
            self.cache.clear()
            raise

    def block_values_for_write(self, updated):
        """Keep grading and count substitutions in block lists with explicit tuples."""
        original = self.value(BLOCK, "blocks")
        try:
            text = self.service.dictionary(self.root / BLOCK, "-entry", "blocks", "-value")
            if '"' in text or "#" in text:
                return updated
            raw = parse_value(text)
        except ValueError:
            return updated
        positions = hex_block_positions(original)
        if (
            not isinstance(raw, list)
            or len(raw) != len(original)
            or hex_block_positions(raw) != positions
        ):
            return updated
        for index, corners in positions.items():
            for position in (index, corners):
                if original[position] != updated[position]:
                    raw[position] = updated[position]
        return raw

    def _apply(self, settings):
        if any(job["status"] in ACTIVE_JOBS for job in self.service.list_jobs(self.case)):
            raise ValueError("Wait for the active case operation to finish before editing the mesh")
        for path, expected in settings["revisions"].items():
            actual = (
                self.service.read_file(self.case, path)["revision"]
                if (self.root / path).exists()
                else None
            )
            if actual != expected:
                raise ValueError(f"{path} changed on the server. Reload mesh settings.")
        if len({p["name"] for p in settings["patches"]}) != len(settings["patches"]):
            raise ValueError("Block boundary names must be unique")
        point = settings["inside_point"]
        if len(point) != 3 or not all(math.isfinite(float(value)) for value in point):
            raise ValueError("The fluid point requires three finite coordinates in metres")
        renames = {
            p["original"]: p["name"] for p in settings["patches"] if p["original"] != p["name"]
        }
        for surface in settings["surfaces"]:
            if (self.root / SNAPPY).exists():
                geometry = self.value(SNAPPY, "geometry", {})
                for key, info in geometry.items():
                    if (
                        key == Path(surface["file"]).name
                        or info.get("file") == Path(surface["file"]).name
                    ):
                        for region, target in surface.get("regions", {}).items():
                            old = info.get("regions", {}).get(region, {}).get("name", region)
                            if old != target:
                                renames[old] = target
        edits = {}
        if settings["blocks"]:
            vertices = settings["vertices"]
            if not all(
                len(point) == 3 and all(math.isfinite(float(n)) for n in point)
                for point in vertices
            ):
                raise ValueError("Vertices require x, y and z coordinates")
            old_blocks = self.value(BLOCK, "blocks")
            blocks = old_blocks.copy()
            positions = hex_block_positions(blocks)
            seen = set()
            for block in settings["blocks"]:
                index = block.get("index")
                if type(index) is not int or index not in positions or index in seen:
                    raise ValueError("Invalid or repeated block selection. Reload mesh settings.")
                seen.add(index)
                corners = block.get("vertices", old_blocks[positions[index]])
                if (
                    not isinstance(corners, list)
                    or len(corners) != 8
                    or any(
                        type(corner) is not int or not 0 <= corner < len(vertices)
                        for corner in corners
                    )
                ):
                    raise ValueError("Each hex block requires eight valid vertex IDs")
                cells = [int(number) for number in block["cells"]]
                if len(cells) != 3 or min(cells) < 1:
                    raise ValueError("Each block requires three positive cell counts")
                blocks[positions[index]] = corners
                blocks[index] = cells
            old_boundary = self.value(BLOCK, "boundary", [])
            boundary = copy.deepcopy(old_boundary)
            patch_settings = {patch["original"]: patch for patch in settings["patches"]}
            for index in range(0, len(boundary), 2):
                patch = patch_settings[boundary[index]]
                if not WORD.fullmatch(patch["name"]):
                    raise ValueError("Patch names must be OpenFOAM words")
                if not WORD.fullmatch(patch["type"]) or not all(
                    len(face) >= 3
                    and all(isinstance(i, int) and 0 <= i < len(vertices) for i in face)
                    for face in patch["faces"]
                ):
                    raise ValueError("Use valid patch types and face vertex indices")
                boundary[index] = patch["name"]
                set_patch_kind(boundary[index + 1], patch["type"])
                boundary[index + 1]["faces"] = patch["faces"]
            if boundary != old_boundary or any(
                blocks[corners] != old_blocks[corners] for corners in positions.values()
            ):
                check_patch_faces(old_blocks, blocks, positions.values(), old_boundary, boundary)
            edits[BLOCK] = {"vertices": vertices, "blocks": blocks, "boundary": boundary}
        enabled = [surface for surface in settings["surfaces"] if surface.get("enabled")]
        if enabled or (self.root / SNAPPY).exists():
            opencfd = self.service.uses_opencfd()
            if enabled:
                self.ensure_snappy()
            geometry = self.value(SNAPPY, "geometry", {})
            controls = self.value(SNAPPY, "castellatedMeshControls", {})
            refinement = controls.setdefault("refinementSurfaces", {})
            for surface in settings["surfaces"]:
                if not surface.get("enabled"):
                    keys = [
                        key
                        for key, info in geometry.items()
                        if key == Path(surface["file"]).name
                        or info.get("file") == Path(surface["file"]).name
                    ]
                    for key in keys:
                        refinement.pop(geometry.pop(key).get("name", key), None)
            for surface in enabled:
                file = self.service.file_path(self.case, surface["file"])
                if not file.is_file() or not file.is_relative_to(self.root / "constant"):
                    raise ValueError("Select a geometry file in this case")
                name = surface["name"]
                if not WORD.fullmatch(name):
                    raise ValueError("Surface names must be OpenFOAM words")
                if not all(
                    WORD.fullmatch(region) and WORD.fullmatch(target)
                    for region, target in surface.get("regions", {}).items()
                ):
                    raise ValueError("Region and boundary names must be OpenFOAM words")
                region_types = {
                    region: settings.get("region_types", {}).get(
                        target, surface.get("region_types", {}).get(region, "wall")
                    )
                    for region, target in surface.get("regions", {}).items()
                }
                expected = surface.get("source_revision")
                symmetry_regions = {
                    region for region, kind in region_types.items() if kind == "symmetryPlane"
                }
                if expected or symmetry_regions:
                    file = self.service.surface_file(self.case, surface["file"])
                    if expected and stl.revision(file) != expected:
                        raise ValueError("The STL changed on the server. Open it again.")
                    inspected = stl.Surface(file)
                    if not set(region_types).issubset(inspected.names):
                        raise ValueError(
                            "The selected regions must match the STL solids on the server"
                        )
                    for region in symmetry_regions:
                        if not inspected.is_planar(region):
                            raise ValueError(
                                f"STL region {region} is curved. Choose symmetry or wall."
                            )
                key = next(
                    (
                        key
                        for key, value in geometry.items()
                        if key == file.name or value.get("file") == file.name
                    ),
                    file.name if opencfd else name,
                )
                entry = geometry.setdefault(key, {})
                old_name = entry.get("name", key)
                regions = surface.get("regions", {})
                existing_regions = entry.get("regions", {})
                entry.update(
                    type=entry.get("type", "triSurfaceMesh" if opencfd else "triSurface"),
                    file=file.name,
                    name=name,
                    regions={
                        region: {**existing_regions.get(region, {}), "name": target}
                        for region, target in regions.items()
                    },
                )
                levels = [int(level) for level in surface["level"]]
                if len(levels) != 2 or not 0 <= levels[0] <= levels[1] <= 12:
                    raise ValueError(
                        "Refinement requires a minimum and maximum level between 0 and 12"
                    )
                detail = refinement.pop(old_name, {})
                old_levels = detail.get("level")
                detail["level"] = levels
                set_patch_kind(detail.setdefault("patchInfo", {}), surface.get("type", "wall"))
                existing_regions = detail.get("regions", {})
                detail["regions"] = {}
                for region, kind in region_types.items():
                    region_info = existing_regions.get(region, {})
                    if region_info.get("level", old_levels) == old_levels:
                        region_info["level"] = levels
                    set_patch_kind(region_info.setdefault("patchInfo", {}), kind)
                    detail["regions"][region] = region_info
                refinement[name] = detail
            point_key = "locationInMesh" if opencfd else "insidePoint"
            controls[point_key] = settings["inside_point"]
            edits[SNAPPY] = {"geometry": geometry, "castellatedMeshControls": controls}
        for field in settings["fields"]:
            boundaries = self.value(field["path"], "boundaryField")
            boundaries.update(field["boundaries"])
            for old, new in renames.items():
                if old in boundaries:
                    value = boundaries.pop(old)
                    if new not in field["boundaries"]:
                        boundaries[new] = value
            patch_types = {p["name"]: p["type"] for p in settings["patches"]}
            for surface in enabled:
                patch_types.update(
                    {
                        target: settings.get("region_types", {}).get(
                            target, surface.get("region_types", {}).get(region, "wall")
                        )
                        for region, target in surface.get("regions", {}).items()
                    }
                )
            for name, kind in patch_types.items():
                if kind in CONSTRAINTS:
                    if boundaries.get(name, {}).get("type") != kind:
                        boundaries[name] = {"type": kind}
                elif name not in boundaries or boundaries[name].get("type") in CONSTRAINTS:
                    template = next(
                        (
                            boundaries[other]
                            for other, role in patch_types.items()
                            if other != name
                            and role == kind
                            and other in boundaries
                            and boundaries[other].get("type") not in CONSTRAINTS
                        ),
                        {"type": "zeroGradient"},
                    )
                    boundaries[name] = copy.deepcopy(template)
            edits[field["path"]] = {"boundaryField": boundaries}
        originals = {path: self.service.read_file(self.case, path) for path in edits}
        for path, original in originals.items():
            if self.root / path not in self.created and original["revision"] != settings[
                "revisions"
            ].get(path):
                raise ValueError(f"{path} changed on the server. Reload mesh settings.")
        edits = {
            path: {
                key: value for key, value in changes.items() if self.value(path, key, {}) != value
            }
            for path, changes in edits.items()
        }
        edits = {path: changes for path, changes in edits.items() if changes}
        prepared = {}
        for path, changes in edits.items():
            with tempfile.TemporaryDirectory(
                prefix=".foamdesk-", dir=(self.root / path).parent
            ) as temporary:
                target = Path(temporary) / Path(path).name
                target.write_text(originals[path]["text"])
                values = changes.copy()
                if path == BLOCK and "blocks" in changes:
                    values["blocks"] = self.block_values_for_write(changes["blocks"])
                self.service.set_dictionary_entries(
                    target, {key: foam_text(value) for key, value in values.items()}
                )
                prepared[path] = target.read_text()
        written = []
        try:
            for path, text in prepared.items():
                self.service.save_file(self.case, path, text, originals[path]["revision"])
                written.append(path)
                self.cache[path].update(copy.deepcopy(edits[path]))
        except Exception:
            for path in written:
                atomic_write(self.root / path, originals[path]["text"].encode())
            raise
        return self.state()
