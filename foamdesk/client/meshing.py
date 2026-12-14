"""Graphical block topology, surface regions and field boundary conditions."""

import copy
import uuid
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from foamdesk.server.meshing import BLOCK, HEX_FACES, WORD, foam_text, parse_value
from foamdesk.server.stl import is_stl

from .geometry import read_geometry, write_geometry
from .surface_browser import SURFACE_ACTOR, VERTEX_ACTOR, SurfaceBrowser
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


class PatchTypeEditor(QStyledItemDelegate):
    def __init__(self, parent, *, extra=()):
        super().__init__(parent)
        self.choices = ("wall", "patch", "inlet", "outlet", "symmetryPlane", "symmetry", *extra)

    def createEditor(self, parent, option, index):
        editor = QComboBox(parent)
        editor.setEditable(True)
        editor.addItems(self.choices)

        def commit():
            self.commitData.emit(editor)
            self.closeEditor.emit(editor)

        editor.activated.connect(commit)
        return editor

    def setEditorData(self, editor, index):
        editor.setCurrentText(index.data())

    def setModelData(self, editor, model, index):
        model.setData(index, editor.currentText().strip())


class BackgroundDomainDialog(QDialog):
    def __init__(self, parent, bounds):
        super().__init__(parent)
        self.setWindowTitle("Create rectangular domain from STL")
        layout = QFormLayout(self)
        self.padding = QDoubleSpinBox()
        self.padding.setDecimals(12)
        self.padding.setRange(0.000000000001, 1e12)
        self.padding.setValue(max(high - low for low, high in bounds) * 0.5)
        self.padding.setSuffix(" m")
        layout.addRow("Padding on each side", self.padding)
        self.cells = []
        for axis in ("X", "Y", "Z"):
            count = QSpinBox()
            count.setRange(1, 10000)
            count.setValue(20)
            self.cells.append(count)
            layout.addRow(f"{axis} cells", count)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)


class MeshEditor(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.state = None
        self.dirty = False
        self.geometry = None
        self.geometry_path = None
        self.inspection = None
        self.patch_upload_pending = False
        self.region_names = []
        self.field_patch = None
        self.field_values = []
        self.selected_face = None
        self.preview_points = None
        layout = QVBoxLayout(self)
        tools = QGridLayout()
        for index, (title, callback) in enumerate(
            [
                ("Load mesh settings", self.reload),
                ("Upload geometry", window.upload_geometry),
                ("Open server STL", self.open_geometry),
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
        self.pages = QTabWidget()
        self.blocks = table(["Block", "Vertices", "Cells x", "Cells y", "Cells z"])
        self.vertices = table(["Vertex", "x", "y", "z"])
        for widget in (self.blocks, self.vertices):
            widget.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.blocks.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.blocks.itemSelectionChanged.connect(self.block_selected)
        self.blocks.itemChanged.connect(self.block_selected)
        self.vertices.itemSelectionChanged.connect(self.vertices_selected)
        self.vertices.itemChanged.connect(self.coordinates_changed)
        self.patches = table(
            ["Patch name", "Role or mesh type", "Face vertex loops (separate with ;)"]
        )
        self.patches.setItemDelegateForColumn(
            1, PatchTypeEditor(self.patches, extra=("empty", "wedge", "cyclic"))
        )
        self.patches.setColumnWidth(1, 128)
        self.patches.itemSelectionChanged.connect(self.patch_selected)
        self.fields = table(["Field", "Boundary dictionary (OpenFOAM syntax)"])
        self.surfaces = table(["Use", "Surface name", "File", "Min level", "Max level"])
        self.regions = table(["STL patch", "Boundary name", "Role or mesh type"])
        self.regions.setItemDelegateForColumn(2, PatchTypeEditor(self.regions))
        self.regions.setColumnWidth(1, 151)
        self.regions.itemSelectionChanged.connect(self.region_selected)
        self.surface_browser = SurfaceBrowser(
            self.regions, self.inspect_stl, self.start_region_selection
        )
        self.server_surface_label = QLabel()
        self.server_surface_label.setWordWrap(True)
        self.make_domain = QPushButton("Create rectangular domain from STL")
        self.make_domain.clicked.connect(self.create_background)
        self.use_surface = QCheckBox("Use STL in snappyHexMesh")
        self.use_surface.toggled.connect(self.set_surface_enabled)
        setup = QWidget()
        setup_layout = QGridLayout(setup)
        setup_layout.setContentsMargins(0, 0, 0, 0)
        setup_layout.addWidget(self.server_surface_label, 0, 0, 1, 2)
        setup_layout.addWidget(self.use_surface, 1, 0)
        setup_layout.addWidget(self.make_domain, 1, 1)
        self.surface_browser.layout().insertWidget(1, setup)
        self.surface_controls = setup
        self.surface_controls.hide()
        self.template = QComboBox()
        self.template_row = QWidget()
        conditions = QHBoxLayout(self.template_row)
        conditions.setContentsMargins(0, 0, 0, 0)
        conditions.addWidget(QLabel("Initial-field template"))
        conditions.addWidget(self.template, 1)
        copy_conditions = QPushButton("Copy to patch")
        copy_conditions.clicked.connect(self.copy_field_template)
        conditions.addWidget(copy_conditions)
        self.surface_browser.layout().insertWidget(3, self.template_row)
        self.template_row.hide()
        for title, widget in [
            ("Block cells", self.blocks),
            ("Vertices", self.vertices),
            ("Boundary loops", self.patches),
            ("STL patches", self.surface_browser),
            ("Field conditions", self.fields),
            ("snappyHexMesh surfaces", self.surfaces),
        ]:
            page = QWidget()
            box = QVBoxLayout(page)
            box.addWidget(widget)
            if widget == self.blocks:
                self.pick_corners = QCheckBox("Pick block corners in 3D")
                self.pick_corners.toggled.connect(self.update_picking)
                box.addWidget(self.pick_corners)
                self.corner = QComboBox()
                for corner in range(8):
                    self.corner.addItem(f"Corner {corner + 1}")
                self.corner.currentIndexChanged.connect(self.block_selected)
                self.corner.setEnabled(False)
                box.addWidget(self.corner)
                hint = QLabel(
                    "Select a block and corner, then click a vertex. Check the boundary loops after changing block connectivity."
                )
                hint.setWordWrap(True)
                box.addWidget(hint)
            if widget == self.patches:
                self.patch_page = page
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
            if widget == self.surface_browser:
                self.surface_page = page
            self.pages.addTab(page, title)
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
        self.pages.addTab(inside_page, "Mesh controls")
        split.addWidget(self.pages)
        self.view = Viewport(window.report_error)
        self.view.mesh_context = True
        self.view.pick = self.picked
        self.view.overlay = self.draw_topology_overlay
        self.surface_browser.overlay_changed.connect(self.refresh_surface_overlay)
        self.surface_browser.vertices_changed.connect(self.refresh_surface_vertices)
        self.pages.currentChanged.connect(self.update_picking)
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
        self.surfaces.itemChanged.connect(lambda _: self.sync_surface_enabled())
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
        self.inspection = None
        self.patch_upload_pending = False
        self.region_names = []
        self.field_patch = None
        self.field_values = []
        self.selected_face = None
        self.preview_points = None
        self.template_row.hide()
        self.surface_controls.hide()
        self.surface_browser.set_surface(None, editable=False)
        self.pick_corners.setChecked(False)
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
        self.field_values = []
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
        for patch in data["patches"]:
            self.template.addItem(patch["name"], patch["original"])
        wall = next((i for i, p in enumerate(data["patches"]) if p["type"] == "wall"), 0)
        self.template.setCurrentIndex(wall)
        self.fields.setRowCount(0)
        readonly(self.blocks, (0,))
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
            readonly(self.regions, (0,))
        self.patches.blockSignals(False)
        self.regions.blockSignals(False)
        self.sync_surface_enabled()
        self.dirty = False
        self.status.setText(
            "Loaded server mesh dictionaries and initial-field boundary conditions. Pick a face or region to edit it."
        )
        if preview:
            if self.pages.currentWidget() is self.patch_page:
                self.patch_selected()
            elif self.pages.currentWidget() is self.surface_page:
                self.region_selected()
            self.preview()
            self.block_selected()

    def text(self, widget, row, column):
        return widget.item(row, column).text().strip()

    def selected_block(self):
        rows = self.blocks.selectionModel().selectedRows()
        return rows[0].row() if rows else None

    def block_vertices(self, row):
        indices = [int(index) for index in self.text(self.blocks, row, 1).split()]
        if len(indices) != 8 or any(not 0 <= index < self.vertices.rowCount() for index in indices):
            raise ValueError(f"Block {row} needs eight vertex IDs from the Vertices table")
        return indices

    def block_selected(self, *_):
        block = self.selected_block()
        self.corner.setEnabled(self.pick_corners.isChecked() and block is not None)
        try:
            indices = self.block_vertices(block) if block is not None else []
        except ValueError:
            indices = []
        for corner in range(8):
            label = f"Corner {corner + 1}"
            if indices:
                label += f" · vertex {indices[corner]}"
            self.corner.setItemText(corner, label)
        if indices and self.pages.currentIndex() == 0 and self.pick_corners.isChecked():
            with QSignalBlocker(self.vertices):
                self.vertices.selectRow(indices[self.corner.currentIndex()])
        self.vertices_selected()

    def vertices_selected(self):
        if self.view.plotter and self.has_topology_preview():
            self.draw_topology_selection()
            self.view.plotter.render()
        elif self.state and self.view.datasets and self.pages.currentIndex() in (0, 1):
            self.preview(reset_camera=False)

    def coordinates_changed(self, item):
        if self.state and item.column() in (1, 2, 3):
            self.preview(reset_camera=False)

    def has_topology_preview(self):
        return self.preview_points is not None and any(
            name.startswith("blockMesh ") for name in self.view.datasets
        )

    def update_picking(self, *_):
        vertices_page = self.pages.currentIndex() == 1
        editing_corners = self.pages.currentIndex() == 0 and self.pick_corners.isChecked()
        self.view.pick_actor = "block-vertices" if vertices_page or editing_corners else None
        self.corner.setEnabled(editing_corners and self.selected_block() is not None)
        if self.geometry is not None and self.pages.currentWidget() is self.surface_page:
            self.view.pick_actor = self.surface_pick_actor()
            if SURFACE_ACTOR not in self.view.datasets:
                self.preview(reset_camera=False)
            else:
                self.show_full_surface()
                self.view.redraw()
        elif (
            self.state
            and self.view.datasets
            and self.view.pick_actor
            and not self.has_topology_preview()
        ):
            self.preview(reset_camera=False)
        elif self.has_topology_preview() or SURFACE_ACTOR in self.view.datasets:
            self.view.redraw()
        if editing_corners:
            self.block_selected()

    def draw_topology_overlay(self):
        if self.surface_preview_active():
            self.surface_browser.draw_overlay(self.view.plotter)
        if not self.has_topology_preview():
            return
        import numpy as np
        import pyvista as pv

        if self.view.pick_actor == "block-vertices" and len(self.preview_points):
            markers = pv.PolyData(self.preview_points)
            markers.cell_data["vertex_id"] = np.arange(markers.n_cells)
            self.view.plotter.add_mesh(
                markers,
                name="block-vertices",
                color="#28404e",
                point_size=12,
                render_points_as_spheres=True,
                reset_camera=False,
            )
        self.draw_topology_selection()
        self.draw_patch_selection()

    def surface_preview_active(self):
        return (
            self.geometry is not None
            and self.pages.currentWidget() is self.surface_page
            and SURFACE_ACTOR in self.view.datasets
        )

    def surface_pick_actor(self):
        return VERTEX_ACTOR if self.surface_browser.pick_vertices.isChecked() else SURFACE_ACTOR

    def show_full_surface(self):
        with QSignalBlocker(self.view.surface), QSignalBlocker(self.view.filter):
            self.view.surface.setCurrentIndex(0)
            self.view.filter.setCurrentIndex(0)

    def refresh_surface_overlay(self):
        if self.view.plotter and self.view.pick and self.surface_preview_active():
            self.view.pick_actor = self.surface_pick_actor()
            self.surface_browser.draw_overlay(self.view.plotter)
            self.view.update_picker()
            self.view.plotter.render()

    def refresh_surface_vertices(self):
        if self.view.plotter and self.surface_preview_active():
            self.surface_browser.draw_vertices(self.view.plotter)
            self.view.plotter.render()

    def draw_topology_selection(self):
        import pyvista as pv

        plotter = self.view.plotter
        plotter.remove_actor("selected-block", render=False)
        plotter.remove_actor("selected-vertex-labels", render=False)
        plotter.remove_actor("selected-vertices", render=False)
        block = self.selected_block()
        if block is not None and self.pages.currentIndex() == 0:
            try:
                indices = self.block_vertices(block)
            except ValueError:
                pass
            else:
                faces = [value for face in HEX_FACES for value in (4, *face)]
                plotter.add_mesh(
                    pv.PolyData(self.preview_points[indices], faces),
                    name="selected-block",
                    style="wireframe",
                    color="#f39819",
                    line_width=5,
                    pickable=False,
                    reset_camera=False,
                    render=False,
                )
        if self.view.pick_actor != "block-vertices":
            return
        indices = [index.row() for index in self.vertices.selectionModel().selectedRows()]
        if indices:
            points = self.preview_points[indices]
            plotter.add_mesh(
                pv.PolyData(points),
                name="selected-vertices",
                color="#ffac32",
                point_size=16,
                render_points_as_spheres=True,
                pickable=False,
                reset_camera=False,
                render=False,
            )
            plotter.add_point_labels(
                points,
                [str(index) for index in indices],
                name="selected-vertex-labels",
                show_points=False,
                always_visible=True,
                reset_camera=False,
                render=False,
            )

    def pick_vertex(self, vertex):
        self.vertices.selectRow(vertex)
        self.vertices.scrollToItem(self.vertices.item(vertex, 0))
        if self.pages.currentIndex() != 0 or not self.pick_corners.isChecked():
            return
        block = self.selected_block()
        if block is None:
            self.window.report_error("Select the block whose corner you want to change")
            return
        try:
            indices = self.block_vertices(block)
        except ValueError as error:
            self.window.report_error(str(error))
            return
        indices[self.corner.currentIndex()] = vertex
        self.blocks.item(block, 1).setText(" ".join(map(str, indices)))

    def store_fields(self):
        if self.state and self.field_patch:
            for row, field in enumerate(self.state["fields"]):
                text = self.text(self.fields, row, 1)
                if text == self.field_values[row]:
                    continue
                value = parse_value(text)
                if not isinstance(value, dict) or "type" not in value:
                    raise ValueError("Each boundary condition needs a dictionary with a type entry")
                field["boundaries"][self.field_patch] = value

    def show_fields(self, name):
        try:
            self.store_fields()
            self.field_patch = name
            self.field_values = [
                foam_text(field["boundaries"].get(name, {"type": "zeroGradient"}))
                for field in self.state["fields"]
            ]
            populate(
                self.fields,
                [
                    (field["path"], text)
                    for field, text in zip(self.state["fields"], self.field_values)
                ],
            )
            readonly(self.fields, (0,))
            self.field_label.setText(f"Boundary conditions for {name}")
            self.fields.selectRow(0)
        except ValueError as error:
            self.window.report_error(str(error))

    def copy_field_template(self):
        if not self.state or not self.field_patch:
            return
        template = self.template.currentData()
        for row, field in enumerate(self.state["fields"]):
            if template in field["boundaries"]:
                self.fields.item(row, 1).setText(foam_text(field["boundaries"][template]))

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
        self.draw_patch_selection(render=True)

    def region_selected(self):
        selected = self.regions.selectionModel().selectedRows()
        row = selected[0].row() if selected else -1
        self.surface_browser.select_patch(row)
        if self.state and self.geometry_path and row >= 0:
            surface = next(
                (item for item in self.state["surfaces"] if item["file"] == self.geometry_path), {}
            )
            original = self.region_names[row]
            self.show_fields(surface.get("regions", {}).get(original, original))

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
            block["vertices"] = self.block_vertices(row)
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
                if self.inspection and self.inspection["file"] == self.geometry_path:
                    surface["source_revision"] = self.inspection["revision"]
                surface["regions"] = {
                    original: self.text(self.regions, i, 1)
                    for i, original in enumerate(self.region_names)
                }
        data["region_types"] = {
            self.text(self.regions, row, 1): self.text(self.regions, row, 2)
            for row in range(self.regions.rowCount() if self.geometry_path else 0)
        }
        data["inside_point"] = [float(n) for n in self.inside.text().split()]
        if len(data["inside_point"]) != 3:
            raise ValueError("The fluid point requires three coordinates")
        return data

    def save(self):
        try:
            if self.patch_upload_pending:
                raise ValueError("Wait for the STL patch upload to finish")
            data = self.collect()
            info = self.window.info
            if (
                info
                and not info.get("block_vertex_editing")
                and any(
                    edited["vertices"] != loaded["vertices"]
                    for edited, loaded in zip(data["blocks"], self.state["blocks"])
                )
            ):
                raise ValueError(
                    "Reconnect after server jobs finish to update block vertex editing"
                )
            self.window.request("save_mesh_settings", case=self.window.case, settings=data)
        except (ValueError, IndexError) as error:
            self.window.report_error(str(error))

    def preview(self, checked=False, *, reset_camera=True):
        if not self.state and self.geometry is None:
            return
        try:
            import numpy as np
            import pyvista as pv

            data = (
                self.collect()
                if self.state
                else {"vertices": [], "scale": [1, 1, 1], "patches": [], "blocks": []}
            )
            pieces = pv.MultiBlock()
            self.preview_points = np.asarray(data["vertices"]).reshape(-1, 3) * data["scale"]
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
                mesh = pv.PolyData(self.preview_points, faces)
                mesh.cell_data["patch_index"] = np.array(ids)
                mesh.cell_data["face_index"] = np.arange(mesh.n_cells)
                mesh.cell_data["RegionId"] = np.full(mesh.n_cells, -1)
                pieces["blockMesh boundary loops"] = mesh
            elif data["blocks"]:
                block_faces = [
                    value
                    for block in data["blocks"]
                    for face in HEX_FACES
                    for value in (4, *(block["vertices"][index] for index in face))
                ]
                pieces["blockMesh blocks"] = pv.PolyData(self.preview_points, block_faces)
            elif self.preview_points.size:
                pieces["blockMesh vertices"] = pv.PolyData(self.preview_points)
            if self.geometry is not None:
                self.geometry.cell_data["patch_index"] = np.full(self.geometry.n_cells, -1)
                pieces[SURFACE_ACTOR] = self.geometry
            if pieces.n_blocks:
                self.view.pick = self.picked
                if self.geometry is not None and self.pages.currentWidget() is self.surface_page:
                    self.view.pick_actor = self.surface_pick_actor()
                    self.show_full_surface()
                self.view.load(pieces, reset_camera=reset_camera)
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
        if "stl_vertex_id" in mesh.cell_data:
            self.surface_browser.pick_vertex(int(mesh.cell_data["stl_vertex_id"][cell]))
            return
        if "vertex_id" in mesh.cell_data:
            self.pick_vertex(int(mesh.cell_data["vertex_id"][cell]))
            return
        if "patch_index" not in mesh.cell_data:
            return
        patch = int(mesh.cell_data["patch_index"][cell])
        if patch >= 0:
            self.patches.selectRow(patch)
            indices = mesh.cell_data.get("face_index")
            self.selected_face = (
                self.face_lookup[int(indices[cell])] if indices is not None else None
            )
        elif "RegionId" in mesh.cell_data:
            self.pages.setCurrentWidget(self.surface_page)
            self.regions.selectRow(int(mesh.cell_data["RegionId"][cell]))

    def draw_patch_selection(self, *, render=False):
        plotter = self.view.plotter
        if plotter is None or self.pages.currentWidget() is not self.patch_page:
            return
        plotter.remove_actor("selected-patch", render=False)
        mesh = self.view.datasets.get("blockMesh boundary loops")
        row = self.patches.currentRow()
        if mesh is not None and row >= 0:
            selection = mesh.extract_cells(mesh.cell_data["patch_index"] == row)
            if selection.n_cells:
                plotter.add_mesh(
                    selection,
                    color="#ffac32",
                    opacity=0.65,
                    name="selected-patch",
                    pickable=False,
                    show_edges=True,
                    reset_camera=False,
                    render=False,
                )
        if render:
            plotter.render()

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
            if is_stl(path):
                self.window.inspect_server_stl(path)
            else:
                self.window.view_remote(target="geometry")
        else:
            self.window.report_error("Select an STL in the case tree")

    def surface_row(self):
        return (
            next(
                (
                    row
                    for row, surface in enumerate(self.state["surfaces"])
                    if surface["file"] == self.geometry_path
                ),
                -1,
            )
            if self.state
            else -1
        )

    def sync_surface_enabled(self):
        row = self.surface_row()
        with QSignalBlocker(self.use_surface):
            self.use_surface.setChecked(
                row >= 0 and self.surfaces.item(row, 0).checkState() == Qt.CheckState.Checked
            )

    def set_surface_enabled(self, enabled):
        row = self.surface_row()
        if row >= 0:
            self.surfaces.item(row, 0).setCheckState(
                Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked
            )

    def create_background(self):
        if not self.inspection or not self.state:
            self.window.report_error("Open a server STL before creating the rectangular domain")
            return
        if self.patch_upload_pending:
            self.window.report_error("Wait for the STL patch upload to finish")
            return
        previous = self.state["revisions"].get(BLOCK)
        if not self.window.may_discard_mesh():
            return
        if (
            previous
            and QMessageBox.question(
                self,
                "Replace blockMeshDict",
                "Replace the background blockMeshDict with a rectangular domain? A backup is kept on the server.",
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        dialog = BackgroundDomainDialog(self, self.inspection["bounds"])
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self.window.request(
            "create_background_mesh",
            case=self.window.case,
            path=self.geometry_path,
            surface_revision=self.inspection["revision"],
            block_revision=previous,
            padding=dialog.padding.value(),
            cells=[spin.value() for spin in dialog.cells],
        )

    def finish_patch_edit(self, inspection):
        if inspection["file"] != self.geometry_path:
            return
        self.patch_upload_pending = False
        self.inspection = inspection
        self.show_surface_info()

    def show_surface_info(self):
        if self.inspection:
            summary = self.inspection
            self.server_surface_label.setText(
                f"Server inspected {Path(summary['file']).name} · {summary['triangles']:,} triangles · "
                f"{len(summary['patches']):,} patches"
            )
        self.surface_controls.setVisible(self.inspection is not None)
        self.sync_surface_enabled()

    def inspect_stl(self):
        path, _ = QFileDialog.getOpenFileName(self, "Inspect STL", filter="STL (*.stl)")
        if path:
            self.load_geometry(path, None)

    def load_geometry(self, path, remote_path, geometry=None, inspection=None):
        try:
            self.geometry, self.region_names = (
                read_geometry(path, split=inspection is None) if geometry is None else geometry
            )
            if inspection and self.region_names != [
                patch["name"] for patch in inspection["patches"]
            ]:
                raise ValueError("The downloaded STL changed during inspection. Open it again.")
            self.geometry_path = remote_path
            self.inspection = inspection
            self.patch_upload_pending = False
            self.show_surface_info()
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
            editable = bool(self.state and remote_path)
            readonly(self.regions, (0,) if editable else (0, 1, 2))
            self.template_row.setVisible(editable and bool(self.state["fields"]))
            self.surface_browser.set_surface(
                self.geometry, editable=editable and inspection is not None
            )
            with QSignalBlocker(self.pages), QSignalBlocker(self.regions):
                self.pages.setCurrentWidget(self.surface_page)
                self.regions.selectRow(0)
            self.region_selected()
            self.preview()
        except Exception as error:
            self.window.report_error(f"Geometry failed: {error}")

    def start_region_selection(self):
        if self.geometry is None or not self.inspection:
            self.window.report_error("Open a server STL in this workspace first")
            return
        if self.patch_upload_pending:
            self.window.report_error("Wait for the STL patch upload to finish")
            return
        self.view.pick = None
        self.view.load(self.geometry)
        self.view.plotter.disable_picking()
        self.view.plotter.enable_cell_picking(
            callback=self.assign_region,
            through=False,
            show_message="Press R, drag over the triangles, then release to create a patch.",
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
        readonly(self.regions, (0,))
        self.surface_browser.set_surface(self.geometry, editable=True)
        row = self.region_names.index(name)
        with QSignalBlocker(self.regions):
            self.regions.selectRow(row)
        self.surface_browser.select_patch(row)
        self.view.pick = self.picked
        self.changed()
        # Region assignment changes the STL solids and is uploaded before dictionary changes.
        directory = Path(self.window.preview_cache.name) / str(uuid.uuid4())
        directory.mkdir()
        path = directory / Path(self.geometry_path).name
        write_geometry(path, self.geometry, self.region_names)
        self.patch_upload_pending = True
        self.window.request(
            "upload",
            case=self.window.case,
            path=self.geometry_path,
            local=str(path),
            inspect=True,
            patch_edit=True,
            expected_surface_revision=self.inspection["revision"],
            preview_root=str(directory),
        )
        self.preview()
