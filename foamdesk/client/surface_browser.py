"""Patch and vertex inspection for an imported triangulated surface."""

from PySide6.QtCore import (
    QAbstractTableModel,
    QItemSelectionModel,
    QModelIndex,
    QSignalBlocker,
    Qt,
    Signal,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from foamdesk.server.stl import edge_components

from .geometry import SurfaceTopology

SURFACE_ACTOR = "Imported surface"
VERTEX_ACTOR = "STL vertices"


class VertexModel(QAbstractTableModel):
    """Display geometry vertices without allocating a Qt item for each coordinate."""

    columns = ("Vertex ID", "X", "Y", "Z", "Patch rim")

    def __init__(self):
        super().__init__()
        self.points = ()
        self.ids = ()
        self.rim = set()

    def set_vertices(self, points, ids, rim):
        self.beginResetModel()
        self.points, self.ids, self.rim = points, ids, rim
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.ids)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.columns[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role != Qt.ItemDataRole.DisplayRole:
            return None
        vertex = int(self.ids[index.row()])
        column = index.column()
        if column == 0:
            return str(vertex)
        if column == 4:
            return "Yes" if vertex in self.rim else ""
        return f"{self.points[vertex][column - 1]:.7g}"


class SurfaceBrowser(QWidget):
    overlay_changed = Signal()
    vertices_changed = Signal()

    def __init__(self, patches, inspect, split):
        super().__init__()
        self.mesh = None
        self.topology = None
        self.patch_mesh = None
        self.patch_vertices = ()
        self.edges = ()
        self.loops = []
        self.active_edges = ()
        self.rim = set()
        patches.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        patches.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        patches.setMaximumHeight(170)
        layout = QVBoxLayout(self)
        tools = QHBoxLayout()
        open_file = QPushButton("Inspect local STL")
        open_file.clicked.connect(inspect)
        tools.addWidget(open_file)
        self.split_button = QPushButton("Create patch from triangle selection")
        self.split_button.setEnabled(False)
        self.split_button.clicked.connect(split)
        tools.addWidget(self.split_button)
        layout.addLayout(tools)
        layout.addWidget(patches)

        filters = QHBoxLayout()
        self.scope = QComboBox()
        self.scope.addItems(("Patch vertices", "Patch rim vertices", "All STL vertices"))
        self.scope.currentIndexChanged.connect(self.update_vertices)
        self.loop = QComboBox()
        self.loop.addItem("All patch rims")
        self.loop.currentIndexChanged.connect(self.loop_selected)
        self.loop.setEnabled(False)
        self.pick_vertices = QCheckBox("Pick vertices in 3D")
        self.pick_vertices.toggled.connect(self.overlay_changed)
        filters.addWidget(self.scope, 1)
        filters.addWidget(self.pick_vertices)
        layout.addLayout(filters)
        layout.addWidget(self.loop)
        self.summary = QLabel(
            "Open an STL, then select a patch by name or by clicking its surface."
        )
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.model = VertexModel()
        self.vertices = QTableView()
        self.vertices.setModel(self.model)
        self.vertices.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.vertices.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.vertices.setAlternatingRowColors(True)
        self.vertices.verticalHeader().hide()
        self.vertices.horizontalHeader().setStretchLastSection(True)
        for column in (0, 1, 2, 3):
            self.vertices.setColumnWidth(column, 83)
        self.vertices.selectionModel().selectionChanged.connect(self.vertices_changed)
        layout.addWidget(self.vertices, 1)
        self.scope.setEnabled(False)
        self.pick_vertices.setEnabled(False)

    def set_surface(self, mesh, *, editable):
        self.mesh = mesh
        self.topology = SurfaceTopology(mesh) if mesh is not None else None
        self.split_button.setEnabled(editable)
        self.scope.setEnabled(mesh is not None)
        self.pick_vertices.setEnabled(mesh is not None)
        with QSignalBlocker(self.pick_vertices):
            self.pick_vertices.setChecked(False)
        self.select_patch(-1)

    def select_patch(self, region):
        self.patch_mesh = None
        self.patch_vertices = ()
        self.edges = ()
        self.loops = []
        self.active_edges = ()
        self.rim = set()
        if self.topology is not None and region >= 0:
            cells, self.patch_vertices, self.edges = self.topology.patch(region)
            if len(cells):
                self.patch_mesh = self.mesh.extract_cells(cells)
                self.rim = set(map(int, self.edges.ravel()))
                self.loops = edge_components(self.edges.tolist())
                self.summary.setText(
                    f"{len(cells):,} triangles · {len(self.patch_vertices):,} patch vertices · "
                    f"{len(self.rim):,} rim vertices · "
                    f"{sum(closed for _, closed in self.loops):,} closed boundary loops"
                )
        elif self.topology is not None:
            self.summary.setText(
                f"{len(self.topology.points):,} unique STL vertices · Select a patch"
            )
        else:
            self.summary.setText(
                "Open an STL, then select a patch by name or by clicking its surface."
            )
        with QSignalBlocker(self.loop):
            self.loop.clear()
            self.loop.addItem("All patch rims")
            for number, (edges, closed) in enumerate(self.loops, start=1):
                count = len({i for edge in edges for i in edge})
                label = "Loop" if closed else "Open rim"
                self.loop.addItem(f"{label} {number} · {count:,} vertices")
            self.loop.setEnabled(bool(self.loops))
        self.update_vertices()

    def loop_selected(self, index):
        if index > 0:
            with QSignalBlocker(self.scope):
                self.scope.setCurrentIndex(1)
        self.update_vertices()

    def update_vertices(self, *_):
        import numpy as np

        if self.scope.currentIndex() != 1:
            with QSignalBlocker(self.loop):
                self.loop.setCurrentIndex(0)
        index = self.loop.currentIndex()
        individual = index > 0
        self.active_edges = np.asarray(self.loops[index - 1][0]) if individual else self.edges
        if self.topology is None:
            self.model.set_vertices((), (), set())
        else:
            points = self.topology.points
            if self.scope.currentIndex() == 2:
                ids = np.arange(len(points))
            elif self.scope.currentIndex() == 1:
                ids = np.unique(self.active_edges).astype(int)
            else:
                ids = np.asarray(self.patch_vertices, dtype=int)
            self.model.set_vertices(points, ids, self.rim)
        self.overlay_changed.emit()

    def pick_vertex(self, vertex):
        import numpy as np

        row = int(np.searchsorted(self.model.ids, vertex))
        if row < len(self.model.ids) and self.model.ids[row] == vertex:
            index = self.model.index(row, 0)
            self.vertices.selectionModel().setCurrentIndex(
                index,
                QItemSelectionModel.SelectionFlag.ClearAndSelect
                | QItemSelectionModel.SelectionFlag.Rows,
            )
            self.vertices.scrollTo(index)

    def draw_overlay(self, plotter):
        import numpy as np
        import pyvista as pv

        for actor in ("STL patch", "Patch rim", VERTEX_ACTOR):
            plotter.remove_actor(actor, render=False)
        if self.patch_mesh is not None:
            plotter.add_mesh(
                self.patch_mesh,
                name="STL patch",
                color="#f0a33e",
                show_edges=True,
                edge_color="#a86624",
                pickable=False,
                reset_camera=False,
                render=False,
            )
        if len(self.active_edges):
            points, edge_ids = np.unique(self.active_edges, return_inverse=True)
            lines = np.column_stack((np.full(len(self.active_edges), 2), edge_ids.reshape(-1, 2)))
            plotter.add_mesh(
                pv.PolyData(self.topology.points[points], lines=lines),
                name="Patch rim",
                color="#813a14",
                line_width=4,
                pickable=False,
                reset_camera=False,
                render=False,
            )
        if self.pick_vertices.isChecked() and len(self.model.ids):
            markers = pv.PolyData(self.topology.points[self.model.ids])
            markers.cell_data["stl_vertex_id"] = self.model.ids
            plotter.add_mesh(
                markers,
                name=VERTEX_ACTOR,
                color="#153b55",
                point_size=11,
                render_points_as_spheres=True,
                reset_camera=False,
                render=False,
            )
        self.draw_vertices(plotter)

    def draw_vertices(self, plotter):
        import pyvista as pv

        for actor in ("Selected STL vertices", "STL vertex IDs"):
            plotter.remove_actor(actor, render=False)
        ids = [
            int(self.model.ids[index.row()])
            for index in self.vertices.selectionModel().selectedRows()
        ]
        if not ids:
            return
        points = self.topology.points[ids]
        plotter.add_mesh(
            pv.PolyData(points),
            name="Selected STL vertices",
            color="#68e3ff",
            point_size=17,
            render_points_as_spheres=True,
            pickable=False,
            reset_camera=False,
            render=False,
        )
        plotter.add_point_labels(
            points[:32],
            [str(vertex) for vertex in ids[:32]],
            name="STL vertex IDs",
            show_points=False,
            always_visible=True,
            shape_color="#f0f8fb",
            text_color="#153b55",
            reset_camera=False,
            render=False,
        )
