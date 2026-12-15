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
        self._combined = None
        self.pick = None
        self.pick_actor = None
        self.overlay = None
        self._active_pick = None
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
        for name, mesh in self.datasets.items():
            self.datasets[name] = mesh.compute_cell_sizes(length=False, area=True, volume=True)
        self._combined = None
        self.surface_changed(field="Volume")

    def load(self, source, *, prefer_volume=False, reset_camera=True):
        import pyvista as pv

        data = pv.read(source) if isinstance(source, (str, list)) else source
        datasets = {}

        def visit(item, prefix=""):
            if isinstance(item, pv.MultiBlock):
                for index in range(item.n_blocks):
                    visit(item[index], f"{prefix}/{item.get_block_name(index) or index}".strip("/"))
            elif item is not None and item.n_cells:
                datasets[prefix or "Geometry"] = item

        visit(data)
        if not datasets:
            raise ValueError("This dataset contains no cells")
        self.datasets = datasets
        self._combined = None
        previous_surface = self.surface.currentData() if not reset_camera else None
        self.surface.blockSignals(True)
        self.surface.clear()
        self.surface.addItem("All surfaces / volume", None)
        selected = 0
        for index, (name, mesh) in enumerate(self.datasets.items(), 1):
            self.surface.addItem(name, name)
            if prefer_volume and not selected and isinstance(mesh, pv.UnstructuredGrid):
                selected = index
        if previous_surface in datasets:
            selected = self.surface.findData(previous_surface)
        self.surface.setCurrentIndex(selected)
        self.surface.blockSignals(False)
        # Keep the complete data locally so surface and variable changes need no transfer.
        fit = reset_camera or self.plotter is None
        self.surface_changed()
        if fit and self.plotter is not None:
            self.plotter.reset_camera()

    @property
    def combined(self):
        if len(self.datasets) == 1:
            return next(iter(self.datasets.values()))
        if self._combined is None:
            import pyvista as pv

            self._combined = pv.MultiBlock(list(self.datasets.values())).combine()
        return self._combined

    def selected_data(self):
        mesh = self.datasets.get(self.surface.currentData())
        return mesh if mesh is not None else self.combined

    def surface_changed(self, *_, field=None):
        if not self.datasets:
            return
        mesh = self.datasets.get(self.surface.currentData())
        pieces = [mesh] if mesh is not None else list(self.datasets.values())
        point_arrays = set.intersection(*(set(piece.point_data.keys()) for piece in pieces))
        cell_arrays = set.intersection(*(set(piece.cell_data.keys()) for piece in pieces))
        previous = field or self.field.currentText()
        self.field.blockSignals(True)
        self.field.clear()
        self.field.addItems(["Solid color", *sorted(point_arrays | cell_arrays)])
        self.field.setCurrentIndex(max(0, self.field.findText(previous)))
        self.field.blockSignals(False)
        volume = sum(
            mesh.n_cells for mesh in self.datasets.values() if mesh.GetDataObjectType() == 4
        )
        self.stats.setText(
            f"Selected: {sum(piece.n_cells for piece in pieces):,} cells / elements"
            f" · {sum(piece.n_points for piece in pieces):,} nodes"
            f" · Loaded volume cells: {volume:,}"
        )
        self.redraw()

    def redraw(self, *_):
        if not self.datasets:
            return
        try:
            if self.plotter is None:
                from .interactor import ViewportInteractor

                self.hint.hide()
                self.plotter = ViewportInteractor(self)
                self.layout.addWidget(self.plotter.interactor, 1)
                self.plotter.set_background("#edf2f5")
            camera = self.plotter.camera_position
            parallel_scale = self.plotter.camera.parallel_scale
            self.plotter.clear_plane_widgets()
            self.plotter.clear()
            self.plotter.add_axes()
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
            if mode == "Full dataset":
                mesh = self.datasets.get(self.surface.currentData())
                if mesh is not None or len(self.datasets) == 1:
                    label = self.surface.currentData() or next(iter(self.datasets))
                    self.plotter.add_mesh(self.selected_data(), name=label, **options)
                elif getattr(self, "mesh_context", False):
                    for label, piece in self.datasets.items():
                        opacity = 0.15 if label.startswith("blockMesh") else 1
                        self.plotter.add_mesh(piece, name=label, opacity=opacity, **options)
                else:
                    import pyvista as pv

                    self.plotter.add_composite(pv.MultiBlock(self.datasets), **options)
            else:
                self.add_filter(mode, scalar, options)
            if self.overlay:
                self.overlay()
            self.plotter.camera_position = camera
            self.plotter.camera.parallel_scale = parallel_scale
            self.update_picker()
        except Exception as error:
            self.error(f"Visualization failed: {error}")

    def update_picker(self):
        if self.pick != self._active_pick:
            self.plotter.disable_picking()
            self._active_pick = None
            if self.pick:
                self.plotter.enable_surface_point_picking(
                    callback=self.pick,
                    picker="cell",
                    use_picker=True,
                    left_clicking=True,
                    show_message=False,
                    show_point=False,
                )
                self._active_pick = self.pick
        if self.pick:
            picker = self.plotter.iren.picker
            picker.InitializePickList()
            picker.SetPickFromList(self.pick_actor is not None)
            # Redraw replaces the marker actor, so the pick list must follow it.
            actor = self.plotter.renderer.actors.get(self.pick_actor)
            picker.SetTolerance(0.025)
            if actor is not None:
                picker.AddPickList(actor)
                dataset = actor.mapper.dataset
                if getattr(dataset, "n_verts", 0) == dataset.n_cells:
                    # Limit the hit radius to the visible point markers so nearby
                    # vertices in a triangulated rim do not steal the click.
                    picker.SetTolerance(0.004)

    def add_filter(self, mode, scalar, options):
        mesh = self.selected_data()
        if self.outline.isChecked():
            self.plotter.add_mesh(mesh.outline(), color="#81939d", pickable=False)
        if mode in {"Cutting plane", "Clip plane"}:
            method = (
                self.plotter.add_mesh_slice
                if mode == "Cutting plane"
                else self.plotter.add_mesh_clip_plane
            )
            method(mesh, normal=self.axis.currentText(), **options)
            return
        if scalar is None:
            self.stats.setText("Choose a scalar variable for the contour")
            return
        if scalar in mesh.cell_data:
            mesh = mesh.cell_data_to_point_data()
        if mesh.point_data[scalar].ndim > 1:
            import numpy as np

            mesh = mesh.copy(deep=False)
            mesh.point_data["magnitude"] = np.linalg.norm(mesh.point_data[scalar], axis=1)
            scalar = "magnitude"
            options["scalars"] = scalar
        contour = mesh.contour([self.iso.value()], scalars=scalar)
        if contour.n_cells:
            self.plotter.add_mesh(contour, **options)
        else:
            self.stats.setText(
                f"No contour at {self.iso.value():g}; choose a value inside {mesh.get_data_range(scalar)}"
            )

    def close_renderer(self):
        if self.plotter:
            self.layout.removeWidget(self.plotter)
            self.plotter.close()
            self.plotter.deleteLater()
            self.plotter = None
        self.datasets.clear()
        self._combined = None
        self._active_pick = None
        self.hint.show()
