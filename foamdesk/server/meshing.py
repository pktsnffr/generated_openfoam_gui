"""Graphical mesh settings backed by OpenFOAM's own dictionary reader."""

import copy
import json
import math
import re
import tempfile
from pathlib import Path

from .runtime import ACTIVE_JOBS, atomic_write, run_foam

TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|[{}\[\]();]|[^\s{}\[\]();]+')
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
BLOCK = "system/blockMeshDict"
SNAPPY = "system/snappyHexMeshDict"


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
            for index, item in enumerate(blocks):
                if item == "hex":
                    cell_index = index + 2 if isinstance(blocks[index + 2], list) else index + 3
                    result["blocks"].append(
                        {
                            "index": cell_index,
                            "vertices": list(map(int, blocks[index + 1])),
                            "cells": list(map(int, blocks[cell_index])),
                        }
                    )
            boundary = self.value(BLOCK, "boundary", [])
            for name, info in zip(boundary[::2], boundary[1::2]):
                result["patches"].append(
                    {
                        "name": name,
                        "original": name,
                        "type": info.get("type", "patch"),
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
                            region: refinement.get("regions", {})
                            .get(region, {})
                            .get("patchInfo", {})
                            .get("type", "wall")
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
        self.service.save_file(
            self.case,
            SNAPPY,
            "FoamFile { format ascii; class dictionary; object snappyHexMeshDict; }\n"
            '#includeEtc "caseDicts/mesh/generation/snappyHexMeshDict.cfg"\n'
            "castellatedMesh true; snap true; addLayers false; mergeTolerance 1e-6;\n"
            "geometry {}\ncastellatedMeshControls { refinementSurfaces {} refinementRegions {} insidePoint (0 0 0); }\n",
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
            blocks = self.value(BLOCK, "blocks")
            for block in settings["blocks"]:
                cells = [int(number) for number in block["cells"]]
                if len(cells) != 3 or min(cells) < 1:
                    raise ValueError("Each block requires three positive cell counts")
                blocks[block["index"]] = cells
            boundary = self.value(BLOCK, "boundary", [])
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
                boundary[index + 1]["type"] = patch["type"]
                boundary[index + 1]["faces"] = patch["faces"]
            edits[BLOCK] = {"vertices": vertices, "blocks": blocks, "boundary": boundary}
        enabled = [surface for surface in settings["surfaces"] if surface.get("enabled")]
        if enabled or (self.root / SNAPPY).exists():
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
                key = next(
                    (
                        key
                        for key, value in geometry.items()
                        if key == file.name or value.get("file") == file.name
                    ),
                    name,
                )
                old_name = geometry.get(key, {}).get("name", key)
                geometry[key] = {
                    "type": "triSurface",
                    "file": file.name,
                    "name": name,
                    "regions": {
                        region: {"name": target}
                        for region, target in surface.get("regions", {}).items()
                    },
                }
                levels = [int(level) for level in surface["level"]]
                if len(levels) != 2 or not 0 <= levels[0] <= levels[1] <= 12:
                    raise ValueError(
                        "Refinement requires a minimum and maximum level between 0 and 12"
                    )
                detail = refinement.pop(old_name, {})
                detail.update(level=levels, patchInfo={"type": surface.get("type", "wall")})
                detail["regions"] = {
                    region: {
                        "level": levels,
                        "patchInfo": {
                            "type": settings.get("region_types", {}).get(
                                target, surface.get("region_types", {}).get(region, "wall")
                            )
                        },
                    }
                    for region, target in surface.get("regions", {}).items()
                }
                refinement[name] = detail
            controls["insidePoint"] = settings["inside_point"]
            edits[SNAPPY] = {"geometry": geometry, "castellatedMeshControls": controls}
        for field in settings["fields"]:
            boundaries = self.value(field["path"], "boundaryField")
            boundaries.update(field["boundaries"])
            for old, new in renames.items():
                if old in boundaries:
                    value = boundaries.pop(old)
                    if new not in field["boundaries"]:
                        boundaries[new] = value
            template = next((p["name"] for p in settings["patches"] if p["type"] == "wall"), None)
            for surface in enabled:
                for target in surface.get("regions", {}).values():
                    boundaries.setdefault(
                        target, copy.deepcopy(boundaries.get(template, {"type": "zeroGradient"}))
                    )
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
                run_foam(
                    self.service.bashrc,
                    [
                        "foamDictionary",
                        str(target),
                        "-set",
                        ", ".join(f"{key}={foam_text(value)}" for key, value in changes.items()),
                    ],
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
