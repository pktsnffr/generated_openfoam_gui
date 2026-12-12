"""Graphical block topology, surface regions and field boundary conditions."""

import copy
import uuid
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGridLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from foamdesk.server.meshing import WORD, foam_text, parse_value

from .geometry import read_geometry, write_geometry
from .viewport import Viewport


def table(headers):
    result = QTableWidget(0, len(headers))
    result.setHorizontalHeaderLabels(headers)
    result.horizontalHeader().setStretchLastSection(True)
    return result


def populate(widget, rows):
    with QSignalBlocker(widget):
        widget.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                widget.setItem(row, column, QTableWidgetItem(str(value)))


def readonly(widget, columns):
    with QSignalBlocker(widget):
        for row in range(widget.rowCount()):
            for column in columns:
                item = widget.item(row, column)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)


class MeshEditor(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.state = None
        self.dirty = False
        self.geometry = None
        self.geometry_path = None
        self.region_names = []
        self.field_patch = None
        self.selected_face = None
        layout = QVBoxLayout(self)
        tools = QGridLayout()
        for index, (title, callback) in enumerate(
            [
                ("Load mesh settings", self.reload),
                ("Upload geometry", window.upload_geometry),
                ("Open selected geometry", self.open_geometry),
                ("Update preview", self.preview),
                ("Save mesh settings to server", self.save),
                ("View generated cells", window.preview_mesh),
            ]
        ):
            button = QPushButton(title)
            button.clicked.connect(callback)
            tools.addWidget(button, index // 3, index % 3)
        layout.addLayout(tools)
        self.status = QLabel(
            "Select a case and load mesh settings. Coordinates use the dictionary's units."
        )
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        split = QSplitter()
        pages = QTabWidget()
        self.blocks = table(["Block", "Vertices", "Cells x", "Cells y", "Cells z"])
        self.vertices = table(["Vertex", "x", "y", "z"])
        self.patches = table(["Patch name", "Mesh type", "Face vertex loops (separate with ;)"])
        self.patches.itemSelectionChanged.connect(self.patch_selected)
        self.fields = table(["Field", "Boundary dictionary (OpenFOAM syntax)"])
        self.surfaces = table(["Use", "Surface name", "File", "Min level", "Max level"])
        self.regions = table(["Geometry region", "Boundary name", "Mesh type"])
        self.regions.itemSelectionChanged.connect(self.region_selected)
        for title, widget in [
            ("Block cells", self.blocks),
            ("Vertices", self.vertices),
            ("Boundary loops", self.patches),
            ("Field conditions", self.fields),
            ("snappyHexMesh surfaces", self.surfaces),
            ("Geometry regions", self.regions),
        ]:
            page = QWidget()
            box = QVBoxLayout(page)
            box.addWidget(widget)
            if widget == self.patches:
                move = QPushButton("Move picked face to selected patch")
                move.clicked.connect(self.move_face)
                box.addWidget(move)
            if widget == self.fields:
                self.field_label = QLabel(
                    "Pick a boundary loop or geometry region to edit its conditions"
                )
                box.insertWidget(0, self.field_label)
                self.condition_type = QComboBox()
                self.condition_type.setEditable(True)
                self.condition_type.addItems(
                    [
                        "fixedValue",
                        "zeroGradient",
                        "noSlip",
                        "slip",
                        "inletOutlet",
                        "empty",
                        "symmetryPlane",
                        "cyclic",
                        "calculated",
                    ]
                )
                self.condition_value = QLineEdit()
                self.condition_value.setPlaceholderText("Optional value, e.g. uniform (1 0 0)")
                box.addWidget(self.condition_type)
                box.addWidget(self.condition_value)
                apply = QPushButton("Apply condition to selected field")
                apply.clicked.connect(self.apply_condition)
                box.addWidget(apply)
            if widget == self.regions:
                self.template = QComboBox()
                box.addWidget(
                    QLabel("Initial conditions for new regions are copied from this patch:")
                )
                box.addWidget(self.template)
                button = QPushButton("Assign rectangle-selected triangles to a new region")
                button.clicked.connect(self.start_region_selection)
                box.addWidget(button)
                box.addWidget(
                    QLabel(
                        "Pick a surface to select its region. Rectangle selection: press R, drag, then R."
                    )
                )
            pages.addTab(page, title)
        self.inside = QLineEdit("0 0 0")
        self.inside.setPlaceholderText("Fluid point x y z, in metres")
        inside_page = QWidget()
        box = QVBoxLayout(inside_page)
        box.addWidget(QLabel("Point in the fluid region retained by snappyHexMesh (metres)"))
        box.addWidget(self.inside)
        self.auto_view = QCheckBox("Show generated cells after a meshing operation finishes")
        box.addWidget(self.auto_view)
        box.addWidget(
            QLabel(
                "Advanced grading, layers, features and solver options remain editable in Case parameters."
            )
        )
        box.addStretch()
        pages.addTab(inside_page, "Mesh controls")
        split.addWidget(pages)
        self.view = Viewport(window.report_error)
        self.view.mesh_context = True
        self.view.pick = self.picked
        split.addWidget(self.view)
        split.setSizes([430, 800])
        layout.addWidget(split, 1)
        for widget in (
            self.blocks,
            self.vertices,
            self.patches,
            self.fields,
            self.surfaces,
            self.regions,
        ):
            widget.itemChanged.connect(self.changed)
        self.inside.textEdited.connect(self.changed)

    def changed(self, *_):
        self.dirty = True
        self.status.setText(
            "Unsaved mesh settings · Save to server before meshing. Existing mesh is replaced by the next mesh run."
        )

    def reset(self):
        self.state = None
        self.geometry = None
        self.geometry_path = None
        self.region_names = []
        self.field_patch = None
        self.selected_face = None
        for widget in (
            self.blocks,
            self.vertices,
            self.patches,
            self.fields,
            self.surfaces,
            self.regions,
        ):
            widget.setRowCount(0)
        self.view.close_renderer()
        self.dirty = False

    def reload(self):
        if self.window.info and not self.window.info.get("mesh_editor"):
            self.window.report_error(
                "Reconnect after server jobs finish to load the updated graphical meshing agent"
            )
            return
        if self.window.case and self.window.may_discard_mesh():
            self.window.request("mesh_settings", case=self.window.case)

    def load(self, data, *, preview=True):
        self.patches.blockSignals(True)
        self.regions.blockSignals(True)
        self.state = copy.deepcopy(data)
        self.field_patch = None
        populate(
            self.blocks,
            [
                (i, " ".join(map(str, b["vertices"])), *b["cells"])
                for i, b in enumerate(data["blocks"])
            ],
        )
        populate(self.vertices, [(i, *vertex) for i, vertex in enumerate(data["vertices"])])
        populate(
            self.patches,
            [
                (p["name"], p["type"], "; ".join(" ".join(map(str, face)) for face in p["faces"]))
                for p in data["patches"]
            ],
        )
        populate(self.surfaces, [("", s["name"], s["file"], *s["level"]) for s in data["surfaces"]])
        self.surfaces.blockSignals(True)
        for row, surface in enumerate(data["surfaces"]):
            item = self.surfaces.item(row, 0)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                Qt.CheckState.Checked if surface["enabled"] else Qt.CheckState.Unchecked
            )
        self.surfaces.blockSignals(False)
        self.inside.setText(" ".join(map(str, data["inside_point"])))
        self.template.clear()
        self.template.addItems([p["name"] for p in data["patches"]])
        wall = next((i for i, p in enumerate(data["patches"]) if p["type"] == "wall"), 0)
        self.template.setCurrentIndex(wall)
        self.fields.setRowCount(0)
        readonly(self.blocks, (0, 1))
        readonly(self.vertices, (0,))
        readonly(self.surfaces, (0, 2))
        if self.geometry_path:
            surface = next((s for s in data["surfaces"] if s["file"] == self.geometry_path), {})
            regions = surface.get("regions", {})
            types = surface.get("region_types", {})
            populate(
                self.regions,
                [
                    (name, regions.get(name, name), types.get(name, "wall"))
                    for name in self.region_names
                ],
            )
        self.patches.blockSignals(False)
        self.regions.blockSignals(False)
        self.dirty = False
        self.status.setText(
            "Loaded server mesh dictionaries and initial-field boundary conditions. Pick a face or region to edit it."
        )
        if preview:
            self.preview()

    def text(self, widget, row, column):
        return widget.item(row, column).text().strip()

    def store_fields(self):
        if self.state and self.field_patch:
            for row, field in enumerate(self.state["fields"]):
                value = parse_value(self.text(self.fields, row, 1))
                if not isinstance(value, dict) or "type" not in value:
                    raise ValueError("Each boundary condition needs a dictionary with a type entry")
                field["boundaries"][self.field_patch] = value

    def show_fields(self, name, template=None):
        try:
            self.store_fields()
            self.field_patch = name
            rows = []
            for field in self.state["fields"]:
                boundary = field["boundaries"].setdefault(
                    name, copy.deepcopy(field["boundaries"].get(template, {"type": "zeroGradient"}))
                )
                rows.append((field["path"], foam_text(boundary)))
            populate(self.fields, rows)
            readonly(self.fields, (0,))
            self.field_label.setText(f"Boundary conditions for {name}")
            self.fields.selectRow(0)
        except ValueError as error:
            self.window.report_error(str(error))

    def apply_condition(self):
        row = self.fields.currentRow()
        if row < 0:
            return
        try:
            value = parse_value(self.text(self.fields, row, 1))
            condition = self.condition_type.currentText().strip()
            if not WORD.fullmatch(condition):
                raise ValueError("Choose an OpenFOAM boundary condition type")
            value["type"] = condition
            if self.condition_value.text().strip():
                value["value"] = parse_value("{ value " + self.condition_value.text() + "; }")[
                    "value"
                ]
            self.fields.item(row, 1).setText(foam_text(value))
        except ValueError as error:
            self.window.report_error(str(error))

    def patch_selected(self):
        row = self.patches.currentRow()
        if self.state and 0 <= row < len(self.state["patches"]):
            if self.field_patch != self.state["patches"][row]["original"]:
                self.show_fields(self.state["patches"][row]["original"])
                self.highlight("patch_index", row)

    def region_selected(self):
        row = self.regions.currentRow()
        if self.state and 0 <= row < self.regions.rowCount():
            self.show_fields(self.text(self.regions, row, 1), self.template.currentText())
            self.highlight("RegionId", row)

    def collect(self):
        if not self.state:
            raise ValueError("Load the case mesh settings first")
        self.store_fields()
        data = copy.deepcopy(self.state)
        data["vertices"] = [
            [float(self.text(self.vertices, row, col)) for col in (1, 2, 3)]
            for row in range(self.vertices.rowCount())
        ]
        for row, block in enumerate(data["blocks"]):
            block["cells"] = [int(self.text(self.blocks, row, col)) for col in (2, 3, 4)]
        for row, patch in enumerate(data["patches"]):
            patch.update(
                name=self.text(self.patches, row, 0),
                type=self.text(self.patches, row, 1),
                faces=[
                    [int(i) for i in loop.split()]
                    for loop in self.text(self.patches, row, 2).split(";")
                    if loop.strip()
                ],
            )
        for row, surface in enumerate(data["surfaces"]):
            surface.update(
                name=self.text(self.surfaces, row, 1),
                enabled=self.surfaces.item(row, 0).checkState() == Qt.CheckState.Checked,
                level=[int(self.text(self.surfaces, row, col)) for col in (3, 4)],
            )
            if surface["file"] == self.geometry_path:
                surface["regions"] = {
                    original: self.text(self.regions, i, 1)
                    for i, original in enumerate(self.region_names)
                }
        data["region_types"] = {
            self.text(self.regions, row, 1): self.text(self.regions, row, 2)
            for row in range(self.regions.rowCount())
        }
        data["inside_point"] = [float(n) for n in self.inside.text().split()]
        if len(data["inside_point"]) != 3:
            raise ValueError("The fluid point requires three coordinates")
        return data

    def save(self):
        try:
            data = self.collect()
            self.window.request("save_mesh_settings", case=self.window.case, settings=data)
        except (ValueError, IndexError) as error:
            self.window.report_error(str(error))

    def preview(self):
        if not self.state:
            return
        try:
            import numpy as np
            import pyvista as pv

            data = self.collect()
            pieces = pv.MultiBlock()
            self.face_lookup = []
            faces, ids = [], []
            for index, patch in enumerate(data["patches"]):
                for face in patch["faces"]:
                    if len(face) < 3 or any(i < 0 or i >= len(data["vertices"]) for i in face):
                        raise ValueError("A boundary loop refers to an invalid vertex")
                    faces.extend([len(face), *face])
                    ids.append(index)
                    self.face_lookup.append((index, face))
            if faces:
                mesh = pv.PolyData(np.array(data["vertices"]) * np.array(data["scale"]), faces)
                mesh.cell_data["patch_index"] = np.array(ids)
                mesh.cell_data["RegionId"] = np.full(mesh.n_cells, -1)
                pieces["blockMesh boundary loops"] = mesh
            if self.geometry is not None:
                self.geometry.cell_data["patch_index"] = np.full(self.geometry.n_cells, -1)
                pieces["Uploaded geometry"] = self.geometry
            if pieces.n_blocks:
                self.view.pick = self.picked
                self.view.load(pieces)
                self.view.style.setCurrentText("Surface with edges")
        except (ValueError, IndexError) as error:
            self.window.report_error(str(error))

    def picked(self, point, picker):
        mesh = picker.GetDataSet()
        cell = picker.GetCellId()
        if mesh is None or cell < 0:
            return
        import pyvista as pv

        mesh = pv.wrap(mesh)
        if "patch_index" not in mesh.cell_data:
            return
        patch = int(mesh.cell_data["patch_index"][cell])
        if patch >= 0:
            self.patches.selectRow(patch)
            # Match the picked polygon to its original loop using its centroid.
            import numpy as np

            vertices = np.asarray(self.collect()["vertices"]) * self.state["scale"]
            center = np.array(mesh.get_cell(cell).center)
            self.selected_face = min(
                self.face_lookup,
                key=lambda item: np.linalg.norm(vertices[item[1]].mean(axis=0) - center),
            )
        else:
            self.regions.selectRow(int(mesh.cell_data["RegionId"][cell]))

    def highlight(self, array, value):
        if self.view.plotter and self.view.datasets:
            self.view.plotter.remove_actor("selection")
            dataset = "blockMesh boundary loops" if array == "patch_index" else "Uploaded geometry"
            mesh = self.view.datasets.get(dataset)
            if mesh is not None and array in mesh.cell_data:
                self.view.plotter.add_mesh(
                    mesh.extract_cells(mesh.cell_data[array] == value),
                    color="#ffac32",
                    opacity=0.8,
                    name="selection",
                    pickable=False,
                    show_edges=True,
                )

    def move_face(self):
        if not self.selected_face or self.patches.currentRow() < 0:
            return
        try:
            source, face = self.selected_face
            destination = self.patches.currentRow()
            data = self.collect()
            if source != destination:
                data["patches"][source]["faces"].remove(face)
                data["patches"][destination]["faces"].append(face)
                self.load(data)
                self.changed()
        except ValueError as error:
            self.window.report_error(str(error))

    def open_geometry(self):
        path = self.window.selected_path()
        if path and path.startswith(("constant/geometry/", "constant/triSurface/")):
            self.window.view_remote(target="geometry")
        else:
            self.window.report_error("Select a geometry file in the case tree")

    def load_geometry(self, path, remote_path, geometry=None):
        try:
            self.geometry, self.region_names = read_geometry(path) if geometry is None else geometry
            self.geometry_path = remote_path
            surface = (
                next((s for s in self.state["surfaces"] if s["file"] == remote_path), {})
                if self.state
                else {}
            )
            regions = surface.get("regions", {})
            types = surface.get("region_types", {})
            populate(
                self.regions,
                [
                    (name, regions.get(name, name), types.get(name, "wall"))
                    for name in self.region_names
                ],
            )
            readonly(self.regions, (0,))
            self.preview()
        except Exception as error:
            self.window.report_error(f"Geometry failed: {error}")

    def start_region_selection(self):
        if self.geometry is None:
            self.window.report_error("Open uploaded geometry in this workspace first")
            return
        self.view.pick = None
        self.view.load(self.geometry)
        self.view.plotter.disable_picking()
        self.view.plotter.enable_cell_picking(
            callback=self.assign_region, through=False, show_message=True
        )

    def assign_region(self, selection):
        if selection is None or not selection.n_cells:
            return
        name, accepted = QInputDialog.getText(self, "New geometry region", "OpenFOAM region name")
        if not accepted:
            return
        if not WORD.fullmatch(name) or name in self.region_names:
            self.window.report_error(
                "Choose a unique region name using letters, numbers and underscores"
            )
            return
        import numpy as np

        cells = selection.cell_data.get("original_cell_ids")
        if cells is None:
            cells = selection.cell_data.get("vtkOriginalCellIds")
        if cells is None:
            self.window.report_error("This selection does not contain triangle identifiers")
            return
        self.geometry.cell_data["RegionId"][np.array(cells, dtype=int)] = len(self.region_names)
        self.region_names.append(name)
        rows = [
            [self.text(self.regions, row, col) for col in range(3)]
            for row in range(self.regions.rowCount())
        ]
        rows.append((name, name, "wall"))
        active, remapped = np.unique(self.geometry.cell_data["RegionId"], return_inverse=True)
        self.geometry.cell_data["RegionId"] = remapped
        self.region_names = [self.region_names[index] for index in active]
        populate(self.regions, [rows[index] for index in active])
        self.view.pick = self.picked
        self.changed()
        # Region assignment changes the STL solids and is uploaded before dictionary changes.
        directory = Path(self.window.preview_cache.name) / str(uuid.uuid4())
        directory.mkdir()
        path = directory / Path(self.geometry_path).name
        write_geometry(path, self.geometry, self.region_names)
        self.window.request(
            "upload", case=self.window.case, path=self.geometry_path, local=str(path)
        )
        self.preview()
