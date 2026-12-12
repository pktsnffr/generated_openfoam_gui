"""Local VTK rendering with named surfaces and interactive inspection filters."""

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class Viewport(QWidget):
    def __init__(self, error, parent=None):
        super().__init__(parent)
        self.error = error
        self.plotter = None
        self.datasets = {}
        self.pick = None
        self.layout = QVBoxLayout(self)
        row = QHBoxLayout()
        self.surface = QComboBox()
        self.surface.setMinimumWidth(160)
        self.surface.currentIndexChanged.connect(self.surface_changed)
        row.addWidget(QLabel("Surface"))
        row.addWidget(self.surface, 1)
        self.layout.addLayout(row)
        row = QHBoxLayout()
        self.field = QComboBox()
        self.field.currentTextChanged.connect(self.redraw)
        self.style = QComboBox()
        self.style.addItems(["Surface", "Surface with edges", "Wireframe", "Nodes"])
        self.style.currentTextChanged.connect(self.redraw)
        for label, widget in [
            ("Variable", self.field),
            ("Display", self.style),
        ]:
            row.addWidget(QLabel(label))
            row.addWidget(widget, 1)
        self.layout.addLayout(row)
        row = QHBoxLayout()
        self.filter = QComboBox()
        self.filter.addItems(["Full dataset", "Cutting plane", "Clip plane", "Contour"])
        self.filter.currentTextChanged.connect(self.redraw)
        self.axis = QComboBox()
        self.axis.addItems(["x", "y", "z"])
        self.axis.currentTextChanged.connect(self.redraw)
        self.iso = QDoubleSpinBox()
        self.iso.setRange(-1e30, 1e30)
        self.iso.setDecimals(8)
        self.iso.setKeyboardTracking(False)
        self.iso.valueChanged.connect(self.redraw)
        self.outline = QCheckBox("Context outline")
        self.outline.setChecked(True)
        self.outline.toggled.connect(self.redraw)
        for widget in [self.filter, self.axis, self.iso, self.outline]:
            row.addWidget(widget)
        reset = QPushButton("Fit view")
        reset.clicked.connect(lambda: self.plotter.reset_camera() if self.plotter else None)
        row.addWidget(reset)
        sizes = QPushButton("Cell sizes")
        sizes.clicked.connect(self.cell_sizes)
        row.addWidget(sizes)
        self.layout.addLayout(row)
        self.stats = QLabel("Open geometry, a generated mesh, or a VTK result.")
        self.stats.setWordWrap(True)
        self.layout.addWidget(self.stats)
        self.hint = QLabel("3D viewport loads when data are opened")
        self.layout.addWidget(self.hint, 1)
        self.iso.hide()
        self.axis.hide()

    def cell_sizes(self):
        if not self.datasets:
            return
        import pyvista as pv

        for name, mesh in self.datasets.items():
            self.datasets[name] = mesh.compute_cell_sizes(length=False, area=True, volume=True)
        self.combined = pv.MultiBlock(list(self.datasets.values())).combine()
        self.surface_changed()
        self.field.setCurrentText("Volume")

    def load(self, source):
        import pyvista as pv

        data = pv.read(source) if isinstance(source, (str, list)) else source
        self.datasets = {}

        def visit(item, prefix=""):
            if isinstance(item, pv.MultiBlock):
                for index in range(item.n_blocks):
                    visit(item[index], f"{prefix}/{item.get_block_name(index) or index}".strip("/"))
            elif item is not None and item.n_cells:
                self.datasets[prefix or "Geometry"] = item

        visit(data)
        if not self.datasets:
            raise ValueError("This dataset contains no cells")
        self.combined = pv.MultiBlock(list(self.datasets.values())).combine()
        self.surface.blockSignals(True)
        self.surface.clear()
        self.surface.addItem("All surfaces / volume", None)
        for name in self.datasets:
            self.surface.addItem(name, name)
        self.surface.blockSignals(False)
        # Keep the complete data locally so surface and variable changes need no transfer.
        self.surface_changed()
        self.plotter.reset_camera()

    def selected_data(self):
        return self.datasets.get(self.surface.currentData(), self.combined)

    def surface_changed(self):
        if not self.datasets:
            return
        data = self.selected_data()
        previous = self.field.currentText()
        arrays = sorted(set(data.point_data.keys()) | set(data.cell_data.keys()))
        self.field.blockSignals(True)
        self.field.clear()
        self.field.addItems(["Solid color", *arrays])
        self.field.setCurrentIndex(max(0, self.field.findText(previous)))
        self.field.blockSignals(False)
        volume = sum(
            mesh.n_cells for mesh in self.datasets.values() if mesh.GetDataObjectType() == 4
        )
        self.stats.setText(
            f"Selected: {data.n_cells:,} cells / elements · {data.n_points:,} nodes"
            f" · Loaded volume cells: {volume:,}"
        )
        self.redraw()

    def redraw(self, *_):
        if not self.datasets:
            return
        try:
            if self.plotter is None:
                from pyvistaqt import QtInteractor

                self.hint.hide()
                self.plotter = QtInteractor(self)
                self.layout.addWidget(self.plotter.interactor, 1)
                self.plotter.set_background("#edf2f5")
            camera = self.plotter.camera_position
            self.plotter.clear_plane_widgets()
            self.plotter.clear()
            self.plotter.add_axes()
            mesh = self.selected_data()
            name = self.field.currentText()
            scalar = None if name == "Solid color" else name
            options = {
                "scalars": scalar,
                "show_edges": self.style.currentIndex() == 1,
                "style": {2: "wireframe", 3: "points"}.get(self.style.currentIndex(), "surface"),
                "point_size": 4,
                "render_points_as_spheres": True,
            }
            if scalar is None:
                options["color"] = "#8fb9ca"
            mode = self.filter.currentText()
            self.axis.setVisible(mode in {"Cutting plane", "Clip plane"})
            self.iso.setVisible(mode == "Contour")
            self.axis.setEnabled(mode in {"Cutting plane", "Clip plane"})
            self.iso.setEnabled(mode == "Contour")
            if mode != "Full dataset" and self.outline.isChecked():
                self.plotter.add_mesh(mesh.outline(), color="#81939d")
            if mode in {"Cutting plane", "Clip plane"}:
                method = (
                    self.plotter.add_mesh_slice
                    if mode == "Cutting plane"
                    else self.plotter.add_mesh_clip_plane
                )
                method(mesh, normal=self.axis.currentText(), **options)
            elif mode == "Contour":
                if scalar is None:
                    self.stats.setText("Choose a scalar variable for the contour")
                else:
                    if scalar in mesh.cell_data:
                        mesh = mesh.cell_data_to_point_data()
                    if mesh.point_data[scalar].ndim > 1:
                        import numpy as np

                        mesh = mesh.copy()
                        mesh["magnitude"] = np.linalg.norm(mesh.point_data[scalar], axis=1)
                        scalar = "magnitude"
                        options["scalars"] = scalar
                    contour = mesh.contour([self.iso.value()], scalars=scalar)
                    if contour.n_cells:
                        self.plotter.add_mesh(contour, **options)
                    else:
                        self.stats.setText(
                            f"No contour at {self.iso.value():g}; choose a value inside {mesh.get_data_range(scalar)}"
                        )
            else:
                if getattr(self, "mesh_context", False) and self.surface.currentIndex() == 0:
                    for label, piece in self.datasets.items():
                        opacity = (
                            0.15 if label.startswith("blockMesh") and len(self.datasets) > 1 else 1
                        )
                        self.plotter.add_mesh(piece, opacity=opacity, **options)
                else:
                    self.plotter.add_mesh(mesh, **options)
            self.plotter.camera_position = camera
            if self.pick:
                self.plotter.disable_picking()
                self.plotter.enable_surface_point_picking(
                    callback=self.pick,
                    use_picker=True,
                    left_clicking=True,
                    show_message=False,
                    show_point=False,
                )
        except Exception as error:
            self.error(f"Visualization failed: {error}")

    def close_renderer(self):
        if self.plotter:
            self.layout.removeWidget(self.plotter)
            self.plotter.close()
            self.plotter.deleteLater()
            self.plotter = None
        self.datasets.clear()
        if hasattr(self, "combined"):
            del self.combined
        self.hint.show()
