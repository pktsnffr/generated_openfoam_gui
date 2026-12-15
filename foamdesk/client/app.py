"""FoamDesk desktop entry point."""

import os
import re
import shlex
import shutil
import sys
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_API", "pyside6")

from PySide6.QtCore import QSettings, QStandardPaths, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QStyle,
    QTabWidget,
    QToolBar,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .meshing import MeshEditor
from .monitor import JobLog, TableMonitor
from .transport import PROFILE_FIELDS, VTK_COLLECTIONS, Remote
from .viewport import Viewport

JOB_ORDER = (
    "blockMesh",
    "decompose",
    "snappyHexMesh",
    "checkMesh",
    "solve",
    "restart",
    "reconstruct",
    "postprocess",
    "export",
)
SOLVER_JOBS = {"solve", "restart"}
VISUAL_TYPES = VTK_COLLECTIONS | {".vtk", ".vtu", ".vtp", ".stl", ".obj", ".ply"}
TIME_FOLDER = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


class ConnectionDialog(QDialog):
    def __init__(self, parent=None, profile=None):
        super().__init__(parent)
        profile = profile or {}
        self.setWindowTitle("Connect to OpenFOAM server")
        self.setMinimumWidth(460)
        form = QFormLayout(self)
        self.fields = {}
        for key, label, placeholder in [
            ("host", "Server / SSH alias", "simulation.example.com"),
            ("user", "SSH user", "Use SSH configuration"),
            ("key", "Private key path", "Use local SSH agent and default keys"),
            ("passphrase", "Key passphrase", "If your key requires a passphrase"),
            ("password", "SSH password", "Optional password authentication"),
        ]:
            field = QLineEdit()
            field.setPlaceholderText(placeholder)
            if key in {"password", "passphrase"}:
                field.setEchoMode(QLineEdit.EchoMode.Password)
            else:
                field.setText(profile.get(key, ""))
            self.fields[key] = field
            form.addRow(label, field)
        self.port = QSpinBox()
        self.port.setRange(0, 65535)
        self.port.setSpecialValueText("SSH configuration (default 22)")
        self.port.setValue(profile.get("port", 0))
        form.addRow("SSH port", self.port)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def settings(self):
        values = {key: field.text().strip() for key, field in self.fields.items()}
        # Passwords may contain leading or trailing whitespace.
        for key in ("password", "passphrase"):
            values[key] = self.fields[key].text()
            self.fields[key].clear()
        values["port"] = self.port.value()
        return values


class OpenFOAMDialog(QDialog):
    def __init__(self, info, parent, *, installing=False):
        super().__init__(parent)
        self.setWindowTitle("OpenFOAM installations")
        self.setMinimumWidth(540)
        self.choice = None
        form = QFormLayout(self)
        active = info["openfoam"]
        installed = QComboBox()
        for item in info.get("openfoam_installations", [active] if active.get("found") else []):
            label = f"OpenFOAM {item['version']} — {item['bashrc']}"
            if item["bashrc"] == active.get("bashrc"):
                label += " (active)"
            installed.addItem(label, item["bashrc"])
        installed.setPlaceholderText("No working installation detected")
        if installed.count():
            installed.setCurrentIndex(max(0, installed.findData(active.get("bashrc"))))
        use = QPushButton("Use selected")
        use.setEnabled(installed.count() > 0)
        use.clicked.connect(lambda: self.choose("configure", installed.currentData()))
        row = QHBoxLayout()
        row.addWidget(installed, 1)
        row.addWidget(use)
        form.addRow("Installed", row)

        releases = QComboBox()
        for plan in info.get("installation_choices", [info["installation"]]):
            releases.addItem(plan.get("name", f"OpenFOAM {plan['release']}"), plan)
        install = QPushButton("Install selected")
        install.clicked.connect(lambda: self.choose("install", releases.currentData()))
        options = QHBoxLayout()
        options.addWidget(releases, 1)
        options.addWidget(install)
        form.addRow("Available to install", options)
        detail = QLabel()
        detail.setWordWrap(True)
        form.addRow(detail)

        def show_plan():
            plan = releases.currentData()
            install.setEnabled(bool(plan and plan["supported"]))
            detail.setText(plan["description"] if plan else "")

        releases.currentIndexChanged.connect(show_plan)
        show_plan()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        custom = buttons.addButton("Enter bashrc path", QDialogButtonBox.ButtonRole.ActionRole)
        custom.clicked.connect(lambda: self.choose("custom", None))
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        (releases if installing or not installed.count() else installed).setFocus()

    def choose(self, action, value):
        self.choice = action, value
        self.accept()


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("FoamDesk — OpenFOAM workbench")
        self.resize(1440, 900)
        self.remote = None
        self.case = None
        self.current_file = None
        self.file_revision = None
        self.current_job = None
        self.residual_job = None
        self.workflow_job = None
        self.job_logs = {}
        self.pending_jobs = set()
        self.case_paths = set()
        self.plotter = None
        self.curves = {}
        self.data_file = None
        self.data_offset = 0
        self.data_monitor = TableMonitor()
        self.data_curves = {}
        self.data_polling = False
        self.info = None
        self.server_identity = None
        self.install_requested = False
        self.install_in_progress = False
        self.closing = False
        self.preview_cache = TemporaryDirectory(prefix="foamdesk-preview-")
        self.local_state = Path(
            QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
        )
        self.local_state.mkdir(parents=True, exist_ok=True)
        self.saved_connection = QSettings(
            str(self.local_state / "connection.ini"), QSettings.Format.IniFormat
        )
        self.view_preferences = QSettings(
            str(self.local_state / "view.ini"), QSettings.Format.IniFormat
        )
        self.tree_revision = None
        self.tree_pending = False
        self.tree_tick = 0
        self.preview_job_request = None
        self.mesh_export_job = None
        self.pending_geometry = None
        self.mesh_settings_pending = False
        self.build_interface()
        self.restore_view()
        self.tabs.currentChanged.connect(self.load_active_mesh)
        self.timer = QTimer(self)
        self.timer.setInterval(1500)
        self.timer.timeout.connect(self.poll)
        self.timer.start()

    def action(self, toolbar, title, callback):
        action = QAction(title, self)
        action.triggered.connect(callback)
        toolbar.addAction(action)
        return action

    def build_interface(self):
        toolbar = QToolBar("Connection and cases")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)
        self.action(toolbar, "Connect", self.connect_server)
        self.action(toolbar, "Disconnect", self.disconnect_server)
        toolbar.addSeparator()
        self.install_action = self.action(toolbar, "Install OpenFOAM", self.install_openfoam)
        self.install_action.setVisible(False)
        self.installations_action = self.action(
            toolbar, "OpenFOAM installations", lambda: self.request("hello")
        )
        self.installations_action.setEnabled(False)
        self.action(toolbar, "Save install log", self.save_install_log)
        toolbar.addSeparator()
        self.action(toolbar, "New tutorial case", self.new_case)
        self.action(toolbar, "Import remote case", self.import_case)
        self.action(toolbar, "New case file", self.new_file)
        self.action(toolbar, "Refresh", self.refresh)

        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)
        self.viewer = Viewport(self.report_error)
        self.viewer.setObjectName("results")
        tools = QHBoxLayout()
        for title, callback in [
            ("Open local VTK / geometry", self.open_local),
            ("View selected remote file", self.view_remote),
            ("Download and view VTK export", self.download_export),
        ]:
            button = QPushButton(title)
            button.clicked.connect(callback)
            tools.addWidget(button)
        self.viewer.layout.insertLayout(0, tools)
        self.color_field = self.viewer.field
        self.tabs.addTab(self.viewer, "3D view")

        parameter_page = QWidget()
        parameter_page.setObjectName("parameters")
        parameters = QVBoxLayout(parameter_page)
        entry_row = QHBoxLayout()
        self.entry_key = QComboBox()
        self.entry_key.setEditable(True)
        self.entry_key.addItems(
            [
                "endTime",
                "deltaT",
                "writeInterval",
                "startFrom",
                "stopAt",
                "solver",
                "runTimeModifiable",
                "SIMPLE/nNonOrthogonalCorrectors",
            ]
        )
        self.entry_key.setToolTip("Any dictionary entry or slash-separated nested path")
        self.entry_value = QLineEdit()
        self.entry_value.setPlaceholderText("Scalar, word, vector, list or dictionary value")
        entry_row.addWidget(self.entry_key)
        entry_row.addWidget(self.entry_value, 1)
        for title, callback in [("Read entry", self.read_entry), ("Set entry", self.set_entry)]:
            button = QPushButton(title)
            button.clicked.connect(callback)
            entry_row.addWidget(button)
        parameters.addLayout(entry_row)
        self.file_label = QLabel("Select a case file from the tree")
        parameters.addWidget(self.file_label)
        self.editor = QPlainTextEdit()
        self.editor.setFont(QFont("monospace", 11))
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.editor.setReadOnly(True)
        parameters.addWidget(self.editor, 1)
        save_row = QHBoxLayout()
        self.validate = QCheckBox("Validate with foamDictionary before saving")
        self.validate.setChecked(True)
        save_row.addWidget(self.validate)
        save_row.addStretch()
        save = QPushButton("Save case file to server")
        save.setToolTip(
            "Updates the selected server file and keeps its previous contents in a backup"
        )
        save.clicked.connect(self.save_file)
        save_row.addWidget(save)
        parameters.addLayout(save_row)
        self.tabs.addTab(parameter_page, "Case parameters")

        import pyqtgraph as pg

        self.plot = pg.PlotWidget(background="w")
        self.plot.setObjectName("residuals")
        self.plot.addLegend()
        self.plot.setLabel("bottom", "Solver iteration")
        self.plot.setLabel("left", "Initial residual")
        self.plot.setLogMode(y=True)
        self.plot.showGrid(x=True, y=True, alpha=0.2)
        self.tabs.addTab(self.plot, "Live residuals")
        self.data_plot = pg.PlotWidget(background="w")
        self.data_plot.setObjectName("sampled_data")
        self.data_plot.addLegend()
        self.data_plot.setLabel("bottom", "Simulation time")
        self.data_plot.showGrid(x=True, y=True, alpha=0.2)
        self.tabs.addTab(self.data_plot, "Sampled data")

        self.mesh_editor = MeshEditor(self)
        self.mesh_editor.setObjectName("meshing")
        self.tabs.addTab(self.mesh_editor, "Meshing")
        self.build_server_console(toolbar)

        self.files = QTreeWidget()
        self.files.setMinimumWidth(210)
        self.files.setHeaderLabel("Cases and files")
        self.files.itemClicked.connect(self.choose_item)
        self.files.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.files.customContextMenuRequested.connect(self.case_menu)
        self.files.itemDoubleClicked.connect(self.open_result)
        self.dock("Case browser", self.files, Qt.DockWidgetArea.LeftDockWidgetArea)

        job_panel = QWidget()
        jobs_layout = QVBoxLayout(job_panel)
        self.operation = QComboBox()
        self.operation.setEditable(True)
        self.operation.addItems(JOB_ORDER)
        self.operation.setToolTip(
            "Choose an operation or enter an OpenFOAM executable and arguments"
        )
        jobs_layout.addWidget(self.operation)
        self.processes = QSpinBox()
        self.processes.setRange(1, 256)
        self.processes.setPrefix("CPUs  ")
        self.processes.setToolTip(
            "Number of CPUs to use for parallel meshing, mesh checks and solving"
        )
        jobs_layout.addWidget(self.processes)
        self.result_time = QComboBox()
        self.result_time.addItem("Latest result time", None)
        self.result_time.setToolTip("Time folder to use for post-processing or VTK export")
        jobs_layout.addWidget(self.result_time)
        self.post_function = QLineEdit()
        self.post_function.setPlaceholderText("Function, e.g. vorticity · blank uses case settings")
        jobs_layout.addWidget(self.post_function)
        self.export_fields = QLineEdit()
        self.export_fields.setPlaceholderText("Result fields, e.g. p U")
        jobs_layout.addWidget(self.export_fields)
        self.use_field = QPushButton("Use selected result field")
        self.use_field.clicked.connect(self.use_selected_field)
        jobs_layout.addWidget(self.use_field)
        self.surface_only = QCheckBox("Export boundary surfaces only")
        self.surface_only.setChecked(True)
        jobs_layout.addWidget(self.surface_only)
        self.operation.currentTextChanged.connect(self.show_operation_options)
        self.show_operation_options(self.operation.currentText())
        for title, callback in [
            ("Start operation", self.start_job),
            ("Write and stop solver", self.graceful_stop),
            ("Cancel selected job", self.cancel_job),
            ("Download selected file", self.download_file),
            ("Zip Download", self.download_case_zip),
            ("Download and view VTK export", self.download_export),
            ("Monitor selected data file", self.monitor_data_file),
        ]:
            button = QPushButton(title)
            button.clicked.connect(callback)
            jobs_layout.addWidget(button)
        self.jobs = QTreeWidget()
        self.jobs.setHeaderLabels(["Operation", "Status"])
        self.jobs.itemClicked.connect(self.select_job)
        jobs_layout.addWidget(self.jobs)
        self.dock("Simulation jobs", job_panel, Qt.DockWidgetArea.RightDockWidgetArea)
        self.operations = QListWidget()
        self.dock("Case operations", self.operations, Qt.DockWidgetArea.BottomDockWidgetArea)
        self.console = QPlainTextEdit()
        self.console.setReadOnly(True)
        self.console.setMaximumBlockCount(5000)
        self.console.setFont(QFont("monospace", 10))
        self.dock(
            "Logs and installation output", self.console, Qt.DockWidgetArea.BottomDockWidgetArea
        )
        self.statusBar().showMessage("Disconnected")
        self.setStyleSheet("""
            QMainWindow { background: #f3f5f7; }
            QToolBar { spacing: 8px; padding: 8px; background: #e8eef3; }
            QDockWidget::title { background: #dce7ef; padding: 7px; }
            QPushButton { padding: 6px 10px; }
            QTreeWidget, QPlainTextEdit { background: #fff; }
        """)

    def dock(self, name, widget, area):
        dock = QDockWidget(name, self)
        dock.setObjectName(name)
        dock.setWidget(widget)
        self.addDockWidget(area, dock)

    def build_server_console(self, toolbar):
        page = QWidget()
        page.setObjectName("server_console")
        layout = QVBoxLayout(page)
        layout.addWidget(
            QLabel(
                "Commands run on the connected server in the selected case, with OpenFOAM initialized."
            )
        )
        self.server_output = QPlainTextEdit()
        self.server_output.setReadOnly(True)
        self.server_output.setMaximumBlockCount(5000)
        layout.addWidget(self.server_output, 1)
        row = QHBoxLayout()
        self.server_command = QLineEdit()
        self.server_command.setPlaceholderText("Shell command, for example pwd or foamListTimes")
        self.server_command.returnPressed.connect(self.send_server_command)
        row.addWidget(self.server_command, 1)
        send = QPushButton("Run on server")
        send.clicked.connect(self.send_server_command)
        row.addWidget(send)
        layout.addLayout(row)
        index = self.tabs.addTab(page, "Server console")
        self.tabs.setTabVisible(index, False)

        def show_console(checked):
            self.tabs.setTabVisible(index, checked)
            if checked:
                self.tabs.setCurrentIndex(index)

        self.server_console_action = QAction("Server console", self)
        self.server_console_action.setCheckable(True)
        self.server_console_action.toggled.connect(show_console)
        toolbar.addAction(self.server_console_action)

    def restore_view(self):
        name = self.view_preferences.value("active_view", "", type=str)
        for index in range(self.tabs.count()):
            if self.tabs.widget(index).objectName() == name:
                if name == "server_console":
                    self.server_console_action.setChecked(True)
                else:
                    self.tabs.setCurrentIndex(index)
                break

    def send_server_command(self):
        command = self.server_command.text().strip()
        if not self.case or not command:
            self.report_error("Select a case and enter a server command")
            return
        self.request(
            "start_job",
            case=self.case,
            operation="custom",
            arguments=["bash", "-c", command],
            request_id=str(uuid.uuid4()),
        )
        self.server_command.clear()

    def may_discard_mesh(self):
        if not self.mesh_editor.dirty:
            return True
        return (
            QMessageBox.question(self, "Unsaved mesh settings", "Discard unsaved mesh settings?")
            == QMessageBox.StandardButton.Yes
        )

    def refresh_tree(self):
        if not self.case or self.tree_pending:
            return
        if self.info and self.info.get("mesh_editor"):
            self.tree_pending = True
            self.request("file_snapshot", case=self.case, known_revision=self.tree_revision)
        else:
            self.request("files", case=self.case)

    def case_menu(self, position):
        item = self.files.itemAt(position)
        value = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        if not value or value[2] or PurePosixPath(value[1]).name.lower() != "allclean":
            return
        menu = QMenu(self)
        clear = menu.addAction("Clear case")
        if menu.exec(self.files.viewport().mapToGlobal(position)) == clear:
            if value[0] != self.case:
                if not self.may_discard():
                    return
                self.select_case(value[0])
                self.refresh()
            if (
                QMessageBox.question(
                    self,
                    "Clear case",
                    "Run Allclean? This removes generated case data according to the server script.",
                )
                == QMessageBox.StandardButton.Yes
            ):
                self.request(
                    "start_job",
                    case=self.case,
                    operation="clear",
                    arguments=[value[1]],
                    request_id=str(uuid.uuid4()),
                )

    def preview_mesh(self):
        if not self.case:
            self.report_error("Select a case to inspect its generated mesh")
            return
        if self.info and not self.info.get("mesh_editor"):
            self.report_error(
                "Reconnect after server jobs finish to enable the updated mesh preview"
            )
            return
        if self.mesh_editor.dirty:
            self.report_error("Save mesh settings before exporting the generated mesh")
            return
        self.preview_job_request = str(uuid.uuid4())
        self.request(
            "start_job",
            case=self.case,
            operation="export",
            request_id=self.preview_job_request,
            surface_only=False,
            mesh_only=True,
        )

    def log(self, text):
        self.console.moveCursor(self.console.textCursor().MoveOperation.End)
        self.console.insertPlainText(text)
        self.console.ensureCursorVisible()

    def saved(self, message):
        self.log(f"\n{message}\n")
        self.statusBar().showMessage(message, 15000)

    def report_error(self, message):
        self.pending_jobs.clear()
        self.data_polling = False
        self.tree_pending = False
        if message.startswith("mesh_settings:"):
            self.mesh_settings_pending = False
        if message.startswith("upload:"):
            self.mesh_editor.patch_upload_pending = False
        if message.startswith("tail_file:"):
            self.data_file = None
        if message.startswith("install:"):
            self.install_in_progress = False
        self.editor.setReadOnly(self.current_file is None)
        self.log("\n" + message + "\n")
        self.statusBar().showMessage(message, 15000)

    def request(self, action, **params):
        if not self.info or not self.remote or not self.remote.isRunning():
            self.report_error("Connect to a server first")
            return
        if action == "read_file":
            self.loading_path = params["path"]
            self.editor.setReadOnly(True)
            self.editor.document().setModified(False)
        if action == "mesh_settings":
            if self.mesh_settings_pending:
                return
            self.mesh_settings_pending = True
        if action == "entry" and params.get("value") is not None:
            self.editor.setReadOnly(True)
        self.remote.submit(action, **params)

    def connect_server(self, *, install=False):
        if self.remote and self.remote.isRunning():
            self.report_error("Disconnect the current server before connecting another")
            return
        profile = {
            field: self.saved_connection.value(field, "", type=str) for field in PROFILE_FIELDS
        }
        profile["host"] = profile["host"] or os.environ.get("FOAMDESK_HOST", "")
        profile["port"] = self.saved_connection.value("port", 0, type=int)
        dialog = ConnectionDialog(self, profile)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        settings = dialog.settings()
        if not settings["host"]:
            return
        identity = tuple(settings[field] for field in ("host", "port", "user"))
        if self.server_identity and identity != self.server_identity and not self.may_discard():
            return
        self.info = None
        self.install_requested = install
        self.remote = Remote(settings, self.local_state)
        self.remote.connected.connect(self.on_connected)
        self.remote.result.connect(self.on_result)
        self.remote.output.connect(self.log)
        self.remote.error.connect(self.report_error)
        self.remote.prompt.connect(self.answer_prompt)
        self.remote.disconnected.connect(self.on_disconnected)
        self.statusBar().showMessage("Connecting and checking remote agent…")
        self.remote.start()

    def answer_prompt(self, title, message, password):
        if password:
            value, accepted = QInputDialog.getText(
                self, title, message, QLineEdit.EchoMode.Password
            )
            self.remote.answer(value if accepted else None)
        else:
            accepted = QMessageBox.question(self, title, message) == QMessageBox.StandardButton.Yes
            self.remote.answer("yes" if accepted else None)

    def on_connected(self, info):
        settings = self.remote.settings
        identity = tuple(settings.get(field) for field in ("host", "port", "user"))
        if self.server_identity != identity:
            self.files.clear()
            self.select_case(None)
        self.server_identity = identity
        for field in PROFILE_FIELDS:
            self.saved_connection.setValue(field, settings.get(field, ""))
        self.saved_connection.sync()
        requested = self.install_requested
        self.install_requested = False
        self.update_server_info(info)
        self.refresh()
        self.load_active_mesh()
        foam = info["openfoam"]
        if requested or not foam.get("found"):
            QTimer.singleShot(0, self.offer_install)

    def update_server_info(self, info):
        self.info = info
        foam = info["openfoam"]
        self.install_action.setVisible(not foam.get("found", False))
        self.installations_action.setEnabled(True)
        description = f"OpenFOAM {foam.get('version')}" if foam.get("found") else "OpenFOAM missing"
        version = info.get("agent_version", "0.1.0")
        self.statusBar().showMessage(
            f"Connected · {description} · Agent {version} · {info['workspace']}"
        )

    def disconnect_server(self):
        if self.remote:
            self.remote.stop()

    def on_disconnected(self):
        self.pending_jobs.clear()
        self.mesh_settings_pending = False
        self.data_polling = False
        if self.info or self.statusBar().currentMessage().startswith("Connecting"):
            self.statusBar().showMessage("Disconnected · remote jobs continue running")
        self.info = None
        self.install_action.setVisible(False)
        self.installations_action.setEnabled(False)
        self.install_in_progress = False
        self.install_requested = False

    def install_openfoam(self):
        if self.info:
            self.offer_install()
        elif self.remote and self.remote.isRunning():
            self.install_requested = True
            self.statusBar().showMessage(
                "Connecting · installation will be offered after the agent check"
            )
        else:
            self.connect_server(install=True)

    def offer_install(self):
        if not self.info or self.install_in_progress:
            return
        if "installation_choices" in self.info:
            self.choose_openfoam(installing=True)
        else:
            self.confirm_install(self.info["installation"])

    def choose_openfoam(self, *, installing=False):
        if self.install_in_progress:
            return
        dialog = OpenFOAMDialog(self.info, self, installing=installing)
        if dialog.exec() != QDialog.DialogCode.Accepted or dialog.choice is None:
            return
        action, value = dialog.choice
        if action == "install":
            self.confirm_install(value)
        elif action == "custom":
            self.configure_openfoam()
        elif value and value != self.info["openfoam"].get("bashrc") and self.may_discard_mesh():
            self.request("configure", bashrc=value)

    def confirm_install(self, plan):
        if not plan["supported"]:
            self.report_error(plan["description"])
            return
        name = plan.get("name", f"OpenFOAM {plan['release']}")
        message = (
            f"Install {name} on {plan['distribution']}?\n\n"
            f"{plan['description']}\n\n"
            "Sudo authentication will be requested here when needed.\n"
            f"Output will be saved on the server to\n{self.info['install_log']}"
        )
        if (
            QMessageBox.question(self, "Install OpenFOAM", message)
            == QMessageBox.StandardButton.Yes
        ):
            self.install_in_progress = True
            if "installation_choices" in self.info:
                self.request("install", release=plan["release"])
            else:
                self.request("install")

    def configure_openfoam(self):
        path, accepted = QInputDialog.getText(
            self, "OpenFOAM environment", "Remote path to OpenFOAM etc/bashrc"
        )
        if accepted and path and self.may_discard_mesh():
            self.request("configure", bashrc=path)

    def save_install_log(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "Save installation log", "OpenFoamInstallLog.txt"
        )
        if path:
            self.request("install_log", local=path)

    def new_case(self):
        self.request("tutorials")

    def import_case(self):
        source, accepted = QInputDialog.getText(
            self, "Import case", "Existing remote case directory to copy"
        )
        if accepted and source:
            self.create_case(source)

    def create_case(self, source, tutorial=None):
        name, accepted = QInputDialog.getText(self, "Create case", "Case name")
        if accepted and name:
            self.request("create_case", name=name, source=source, tutorial=tutorial)

    def may_discard(self):
        if not self.may_discard_mesh():
            return False
        if not self.editor.document().isModified():
            return True
        return (
            QMessageBox.question(self, "Unsaved case file", "Discard unsaved edits?")
            == QMessageBox.StandardButton.Yes
        )

    def choose_item(self, item, column):
        value = item.data(0, Qt.ItemDataRole.UserRole)
        if not value:
            return
        case, path, directory = value
        read = path and not directory and not self.is_result(path)
        if (read or case != self.case) and not self.may_discard():
            return
        if case != self.case:
            self.select_case(case)
            self.refresh()
        if read:
            self.request("read_file", case=case, path=path)

    @staticmethod
    def can_view(path):
        path = path.lower()
        return path.endswith(".stl.gz") or PurePosixPath(path).suffix in VISUAL_TYPES

    def is_result(self, path):
        return path.startswith(
            ("postProcessing/", "VTK/", "constant/geometry/", "constant/triSurface/")
        ) or self.can_view(path)

    def open_result(self, item, column):
        value = item.data(0, Qt.ItemDataRole.UserRole)
        if not value or value[2] or value[0] != self.case:
            return
        path = value[1]
        if self.can_view(path):
            self.view_remote()
        elif path.startswith("postProcessing/"):
            self.monitor_data_file()

    def select_case(self, case):
        self.case = case
        self.tree_revision = None
        self.tree_pending = False
        self.mesh_export_job = None
        self.pending_geometry = None
        self.mesh_settings_pending = False
        self.mesh_editor.reset()
        self.viewer.close_renderer()
        self.plotter = None
        self.console.clear()
        self.server_output.clear()
        self.operations.clear()
        self.current_file = self.loading_path = self.file_revision = self.data_file = None
        self.data_polling = False
        self.current_job = self.residual_job = self.workflow_job = None
        self.job_logs.clear()
        self.pending_jobs.clear()
        self.case_paths.clear()
        self.result_time.clear()
        self.result_time.addItem("Latest result time", None)
        self.plot.clear()
        self.curves.clear()
        self.jobs.clear()
        self.data_plot.clear()
        self.data_curves.clear()
        self.file_label.setText("Select a case file from the tree")
        self.editor.clear()
        self.editor.setReadOnly(True)
        self.editor.document().setModified(False)
        self.load_active_mesh()

    def refresh(self):
        self.request("cases")
        if self.case:
            self.refresh_tree()
            self.request("jobs", case=self.case)
            if self.info and self.info.get("mesh_editor"):
                self.request("history", case=self.case)

    def show_file(self, data, path):
        self.current_file = path
        self.file_revision = data["revision"]
        self.file_label.setText(f"Server case file · {self.case}/{path}")
        self.editor.setPlainText(data["text"])
        self.editor.setReadOnly(False)
        self.editor.document().setModified(False)
        self.tabs.setCurrentIndex(1)

    def save_file(self):
        if self.case and self.current_file:
            self.request(
                "save_file",
                case=self.case,
                path=self.current_file,
                text=self.editor.toPlainText(),
                expected_revision=self.file_revision,
                validate=self.validate.isChecked(),
            )

    def new_file(self):
        if not self.case or not self.may_discard():
            return
        path, accepted = QInputDialog.getText(
            self, "New case file", "Relative path, for example system/functions"
        )
        if accepted and path:
            self.current_file = path
            self.file_revision = None
            self.file_label.setText(f"New server case file · {self.case}/{path}")
            self.editor.clear()
            self.editor.setReadOnly(False)
            self.editor.document().setModified(True)
            self.tabs.setCurrentIndex(1)

    def read_entry(self):
        if self.current_file:
            self.request(
                "entry", case=self.case, path=self.current_file, key=self.entry_key.currentText()
            )

    def set_entry(self):
        if self.editor.document().isModified():
            self.report_error("Save or reload the file before setting a dictionary entry")
            return
        if self.current_file:
            self.request(
                "entry",
                case=self.case,
                path=self.current_file,
                key=self.entry_key.currentText(),
                value=self.entry_value.text(),
                expected_revision=self.file_revision,
            )

    def start_job(self):
        if not self.case:
            self.report_error("Select a case first")
            return
        if self.editor.document().isModified() or self.mesh_editor.dirty:
            self.report_error("Save your case-file and mesh edits before starting an operation")
            return
        operation = self.operation.currentText()
        arguments = None
        if self.operation.findText(operation) < 0:
            try:
                arguments = shlex.split(operation)
            except ValueError as error:
                self.report_error(str(error))
                return
            operation = "custom"
        self.request(
            "start_job",
            case=self.case,
            operation=operation,
            arguments=arguments,
            fields=self.export_fields.text().split(),
            surface_only=self.surface_only.isChecked(),
            request_id=str(uuid.uuid4()),
            processes=self.processes.value(),
            result_time=self.result_time.currentData(),
            function=self.post_function.text().strip(),
        )

    def show_operation_options(self, operation):
        result_operation = operation in {"postprocess", "export"}
        self.result_time.setVisible(result_operation)
        self.export_fields.setVisible(result_operation)
        self.use_field.setVisible(result_operation)
        self.post_function.setVisible(operation == "postprocess")
        self.surface_only.setVisible(operation == "export")

    def use_selected_field(self):
        path = self.selected_path()
        parts = PurePosixPath(path).parts if path else ()
        index = self.result_time.findData(parts[0]) if len(parts) == 2 else -1
        if index < 0:
            self.report_error("Select a field in a result time folder, such as 2.5/U")
            return
        self.result_time.setCurrentIndex(index)
        self.export_fields.setText(parts[1].removesuffix(".gz"))

    def graceful_stop(self):
        if self.case:
            self.request("graceful_stop", case=self.case)

    def cancel_job(self):
        if self.current_job:
            self.request("cancel", job=self.current_job)

    def select_job(self, item, column):
        identifier = item.data(0, Qt.ItemDataRole.UserRole)
        if identifier != self.current_job:
            history = self.job_logs.get(identifier)
            self.console.setPlainText("".join(history.text) if history else "")
        self.watch_job(identifier, item.text(0))

    def watch_job(self, identifier, operation):
        self.current_job = identifier
        if operation in SOLVER_JOBS:
            self.show_residual_job(identifier)

    def show_residual_job(self, identifier):
        if identifier != self.residual_job:
            self.residual_job = identifier
            self.plot.clear()
            self.curves.clear()
            history = self.job_logs.get(identifier)
            if history:
                self.plot_samples(self.plot, self.curves, history.residuals.series, symbols=True)

    def poll(self):
        if not self.info:
            return
        self.tree_tick += 1
        if self.tree_tick % 6 == 0:
            self.request("cases")
            self.refresh_tree()
        for identifier in dict.fromkeys((self.current_job, self.residual_job, self.workflow_job)):
            if identifier and identifier not in self.pending_jobs:
                history = self.job_logs.setdefault(identifier, JobLog())
                if not history.done:
                    self.pending_jobs.add(identifier)
                    self.request("watch", job=identifier, offset=history.offset)
        if self.info and self.data_file and not self.data_polling:
            self.data_polling = True
            self.request("tail_file", case=self.case, path=self.data_file, offset=self.data_offset)

    def monitor_data_file(self):
        path = self.selected_path()
        if not path:
            self.report_error("Select a data file inside the case browser")
        elif path != self.data_file:
            self.data_file = path
            self.data_offset = 0
            self.data_monitor = TableMonitor()
            self.data_plot.clear()
            self.data_curves.clear()
        if path:
            self.tabs.setCurrentIndex(3)
            self.statusBar().showMessage(f"Monitoring {path}")

    def load_active_mesh(self):
        if (
            self.tabs.currentWidget() is self.mesh_editor
            and self.case
            and self.info
            and self.info.get("mesh_editor")
            and self.mesh_editor.state is None
            and not self.mesh_settings_pending
        ):
            self.mesh_editor.reload()

    def selected_path(self):
        item = self.files.currentItem()
        value = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        return value[1] if value and value[0] == self.case and not value[2] else None

    def download_file(self):
        path = self.selected_path()
        if path:
            local, _ = QFileDialog.getSaveFileName(self, "Download case file", Path(path).name)
            if local:
                self.request("download", case=self.case, path=path, local=local)

    def download_case_zip(self):
        if not self.case:
            self.report_error("Select a case to download")
            return
        if not self.info or not self.info.get("case_zip"):
            self.report_error("Connect to an updated server agent to download a case ZIP")
            return
        local, _ = QFileDialog.getSaveFileName(
            self,
            "Save the full OpenFOAM case on this computer",
            f"{self.case}.zip",
            "ZIP archive (*.zip)",
        )
        if local:
            if Path(local).suffix.lower() != ".zip":
                local += ".zip"
                if (
                    Path(local).exists()
                    and QMessageBox.question(
                        self,
                        "Replace saved case ZIP",
                        f"Replace the existing file {local}?",
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                        QMessageBox.StandardButton.No,
                    )
                    != QMessageBox.StandardButton.Yes
                ):
                    return
            self.saved(
                f"Preparing {self.case} dictionaries, geometry, mesh and results for {local}"
            )
            self.request("case_zip", case=self.case, local=local)

    def view_remote(self, checked=False, *, target="results"):
        path = self.selected_path()
        if not path or not self.can_view(path):
            self.report_error("Select a geometry or VTK file in the case browser")
            return
        directory = Path(self.preview_cache.name) / str(uuid.uuid4())
        directory.mkdir(parents=True)
        self.request(
            "download",
            case=self.case,
            path=path,
            local=str(directory.joinpath(*PurePosixPath(path).parts)),
            view=True,
            target=target,
        )

    def inspect_server_stl(self, path):
        if not self.info or not self.info.get("server_stl_inspection"):
            self.report_error(
                "Reconnect after server jobs finish to update the STL inspection agent"
            )
            return
        if not self.may_discard_mesh():
            return
        directory = Path(self.preview_cache.name) / str(uuid.uuid4())
        self.request(
            "inspect_surface",
            case=self.case,
            path=path,
            local=str(directory.joinpath(*PurePosixPath(path).parts)),
        )

    def upload_geometry(self):
        if not self.case:
            self.report_error("Select a case first")
            return
        if not self.info or not self.info.get("server_stl_inspection"):
            self.report_error(
                "Reconnect after server jobs finish to update the STL inspection agent"
            )
            return
        if not self.may_discard_mesh():
            return
        local, _ = QFileDialog.getOpenFileName(
            self,
            "Upload geometry",
            filter="Geometry (*.stl *.stl.gz *.obj *.ply *.vtk *.vtp);;All files (*)",
        )
        if local:
            try:
                from foamdesk.server.stl import is_stl, surface_name

                source = Path(local)
                stem = source.name.removesuffix(source.suffix)
                compressed = source.name.lower().endswith(".stl.gz")
                if compressed:
                    stem = stem[:-4]
                filename = surface_name(stem).replace(".", "_") + (
                    ".stl.gz" if compressed else ".stl"
                )
                if not is_stl(source):
                    from .geometry import read_geometry, write_geometry

                    directory = Path(self.preview_cache.name) / str(uuid.uuid4())
                    directory.mkdir()
                    local = str(directory / filename)
                    write_geometry(local, *read_geometry(source))
                remote = f"{self.geometry_folder()}/{filename}"
                directory = Path(self.preview_cache.name) / str(uuid.uuid4())
                self.request(
                    "upload",
                    case=self.case,
                    path=remote,
                    local=local,
                    inspect=True,
                    preview_root=str(directory),
                )
            except Exception as error:
                self.report_error(f"Geometry upload failed: {error}")

    def geometry_folder(self):
        if self.info and self.info["openfoam"].get("family") == "opencfd":
            return "constant/triSurface"
        if "constant/triSurface" in self.case_paths and "constant/geometry" not in self.case_paths:
            return "constant/triSurface"
        return "constant/geometry"

    def download_export(self, checked=False, *, target="results"):
        if self.case:
            directory = Path(self.preview_cache.name) / str(uuid.uuid4())
            directory.mkdir(parents=True)
            self.request(
                "download",
                case=self.case,
                path="foamdesk-export.zip",
                local=str(directory / "foamdesk-export.zip"),
                view=True,
                target=target,
            )

    def open_local(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open geometry or simulation data",
            filter="VTK and geometry (*.vtk *.vtu *.vtp *.vtm *.foam *.stl *.obj *.ply);;All files (*)",
        )
        if path:
            self.render(path)

    def render(self, path, target="results"):
        try:
            view = self.mesh_editor.view if target == "mesh" else self.viewer
            if target == "mesh":
                view.pick = None
            view.load(path, prefer_volume=target == "mesh")
            self.plotter = self.viewer.plotter
            self.tabs.setCurrentIndex(4 if target == "mesh" else 0)
            self.statusBar().showMessage(
                "Local VTK preview · temporary server downloads are cleared on close"
            )
        except Exception as error:
            self.report_error(f"Visualization failed: {error}")

    def color_changed(self, name):
        self.viewer.redraw()

    def plot_samples(self, plot, curves, series, *, symbols=False):
        for index, (name, samples) in enumerate(series.items()):
            if name not in curves:
                color = QColor.fromHsv((index * 79) % 360, 200, 165)
                options = (
                    {"symbol": "o", "symbolSize": 4, "symbolBrush": color, "symbolPen": None}
                    if symbols
                    else {}
                )
                curves[name] = plot.plot(name=name, pen=color, **options)
            x, y = zip(*samples)
            curves[name].setData(x, y)

    def update_case_tree(self, name, entries):
        nodes = self.files.findItems(name, Qt.MatchFlag.MatchExactly)
        if not nodes:
            return
        root = nodes[0]
        children = [root.child(i) for i in range(root.childCount())]
        expanded = set()
        while children:
            node = children.pop()
            if node.isExpanded():
                expanded.add(node.data(0, Qt.ItemDataRole.UserRole)[1])
            children.extend(node.child(i) for i in range(node.childCount()))
        selection = self.files.currentItem()
        selected = selection.data(0, Qt.ItemDataRole.UserRole) if selection else None
        self.files.setUpdatesEnabled(False)
        root.takeChildren()
        folders = {"": root}
        style = self.style()
        icon = style.standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        for entry in sorted(entries, key=lambda entry: (not entry.get("directory"), entry["path"])):
            directory = entry.get("directory", False)
            parts = PurePosixPath(entry["path"]).parts
            parent = root
            for index, part in enumerate(parts):
                path = "/".join(parts[: index + 1])
                node = folders.get(path)
                if node is None:
                    is_dir = directory or index < len(parts) - 1
                    node = QTreeWidgetItem(parent, [part])
                    value = (name, path, is_dir)
                    node.setData(0, Qt.ItemDataRole.UserRole, value)
                    node.setToolTip(0, path)
                    if is_dir:
                        folders[path] = node
                        node.setIcon(0, icon)
                        node.setExpanded(path in expanded)
                    if value == selected:
                        self.files.setCurrentItem(node)
                parent = node
        root.setExpanded(True)
        self.files.setUpdatesEnabled(True)
        self.case_paths = {entry["path"] for entry in entries} | folders.keys()
        times = sorted((path for path in folders if TIME_FOLDER.fullmatch(path)), key=float)
        selected_time = self.result_time.currentData()
        self.result_time.clear()
        self.result_time.addItem("Latest result time", None)
        for name in times:
            self.result_time.addItem(f"Result time {name}", name)
        self.result_time.setCurrentIndex(max(0, self.result_time.findData(selected_time)))

    def advance_operation(self, job):
        operation = job["operation"]
        if self.operation.currentText() != operation:
            return
        stages = list(JOB_ORDER)
        stages.remove("restart")
        if job.get("cpus", 1) == 1:
            stages.remove("decompose")
            stages.remove("reconstruct")
        if "system/snappyHexMeshDict" not in self.case_paths:
            stages.remove("snappyHexMesh")
        if operation == "restart":
            operation = "solve"
        if operation in stages[:-1]:
            self.operation.setCurrentText(stages[stages.index(operation) + 1])

    def show_mesh_settings(self, settings):
        geometry = self.pending_geometry
        self.pending_geometry = None
        self.mesh_editor.load(settings, preview=geometry is None)
        if geometry:
            self.mesh_editor.load_geometry(*geometry)
            self.tabs.setCurrentIndex(4)

    def show_server_surface(self, path, surface):
        self.mesh_editor.load(surface.pop("settings"), preview=False)
        self.mesh_editor.load_geometry(path, surface["file"], inspection=surface)
        self.tabs.setCurrentIndex(4)

    def on_result(self, action, envelope):
        request, data = envelope["request"], envelope["data"]
        local_save = action == "case_zip" or (action == "download" and not request.get("view"))
        if request.get("case") and request["case"] != self.case and not local_save:
            return
        if action == "mesh_settings":
            self.mesh_settings_pending = False
        if action == "file_snapshot":
            self.tree_pending = False
            self.tree_revision = data["revision"]
            if data["entries"] is not None:
                self.update_case_tree(self.case, data["entries"])
        elif action == "history":
            self.operations.clear()
            for event in data:
                self.operations.addItem(
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(event["time"]))
                    + "  "
                    + event["message"]
                )
            self.operations.scrollToBottom()
        elif action == "inspect_surface":
            self.show_server_surface(data["local"], data)
            self.refresh_tree()
        elif action in {"mesh_settings", "save_mesh_settings", "create_background_mesh"}:
            self.show_mesh_settings(data)
            if action == "save_mesh_settings":
                self.saved(
                    "Saved blockMesh/snappyHexMesh dictionaries and initial-field boundary conditions on the server"
                )
                self.refresh()
            elif action == "create_background_mesh":
                self.saved("Saved the STL-based blockMeshDict and snappyHexMeshDict on the server")
                self.refresh()
        elif action in {"install", "configure", "hello"}:
            previous = (self.info or {}).get("openfoam", {}).get("bashrc")
            self.install_in_progress = False
            self.update_server_info(data)
            if previous != data["openfoam"].get("bashrc") and self.case:
                self.mesh_settings_pending = False
                self.mesh_editor.reset()
                self.load_active_mesh()
            if action == "hello":
                self.choose_openfoam()
        elif action == "cases":
            for index in range(self.files.topLevelItemCount() - 1, -1, -1):
                if self.files.topLevelItem(index).text(0) not in data:
                    self.files.takeTopLevelItem(index)
            if self.case and self.case not in data:
                self.select_case(None)
            existing = {
                self.files.topLevelItem(i).text(0) for i in range(self.files.topLevelItemCount())
            }
            for name in data:
                if name not in existing:
                    node = QTreeWidgetItem([name])
                    node.setData(0, Qt.ItemDataRole.UserRole, (name, None, True))
                    self.files.addTopLevelItem(node)
        elif action == "tutorials":
            if not data:
                self.report_error(
                    "No tutorial cases were found in the server's OpenFOAM installation"
                )
                return
            tutorial, accepted = QInputDialog.getItem(
                self, "New tutorial case", "OpenFOAM tutorial", data, editable=False
            )
            if accepted and self.may_discard():
                self.create_case("tutorial", tutorial)
        elif action == "create_case":
            self.select_case(request["name"])
            self.refresh()
        elif action == "files":
            self.update_case_tree(self.case, data)
        elif action == "read_file":
            if request["path"] == self.loading_path and not self.editor.document().isModified():
                self.show_file(data, request["path"])
        elif action == "save_file":
            location = f"{self.info['workspace']}/{self.case}/{request['path']}"
            backup = (
                " (previous version saved under .foamdesk-backups)"
                if request["expected_revision"] is not None
                else ""
            )
            self.saved(f"Saved server case file {location}{backup}")
            if request["path"] == self.current_file:
                self.file_revision = data["revision"]
                if self.editor.toPlainText() == request["text"]:
                    self.editor.document().setModified(False)
            self.refresh()
        elif action == "entry":
            if "value" in data:
                self.entry_value.setText(data["value"])
            elif request["path"] == self.current_file:
                self.show_file(data, request["path"])
                self.saved(
                    f"Updated {request['key']} in server case file {self.info['workspace']}/{self.case}/{request['path']}"
                )
                self.refresh()
        elif action == "start_job":
            if request.get("request_id") == self.preview_job_request:
                self.mesh_export_job = data["id"]
                self.preview_job_request = None
            if (
                request.get("operation") == "custom"
                and request.get("arguments", [None])[0] == "bash"
            ):
                self.server_output.appendPlainText("$ " + request["arguments"][-1])
            self.workflow_job = data["id"]
            self.watch_job(data["id"], data["operation"])
            self.jobs.clear()
            item = QTreeWidgetItem([data["operation"], data["status"]])
            item.setData(0, Qt.ItemDataRole.UserRole, data["id"])
            self.jobs.addTopLevelItem(item)
            self.request("jobs", case=self.case)
            if self.info and self.info.get("mesh_editor"):
                self.request("history", case=self.case)
        elif action == "jobs":
            self.jobs.clear()
            for record in data:
                item = QTreeWidgetItem([record["operation"], record["status"]])
                item.setData(0, Qt.ItemDataRole.UserRole, record["id"])
                self.jobs.addTopLevelItem(item)
            if data and not self.current_job:
                self.watch_job(data[0]["id"], data[0]["operation"])
            if not self.residual_job:
                last_solve = next(
                    (record for record in data if record["operation"] in SOLVER_JOBS), None
                )
                if last_solve:
                    self.show_residual_job(last_solve["id"])
        elif action == "watch":
            identifier = request["job"]
            self.pending_jobs.discard(identifier)
            job = data["job"]
            if job.get("case") != self.case:
                return
            history = self.job_logs.setdefault(identifier, JobLog())
            if request["offset"] != history.offset:
                return
            more = data.get("more", data["offset"] - request["offset"] == 65536)
            history.offset = data["offset"]
            history.done = data.get("done", False)
            if data["text"]:
                history.text.append(data["text"])
                if identifier == self.current_job:
                    self.log(data["text"])
                    if job["operation"] == "custom":
                        self.server_output.insertPlainText(data["text"])
                if job["operation"] in SOLVER_JOBS:
                    series = history.residuals.feed(data["text"])
                    if identifier == self.residual_job and not more:
                        self.plot_samples(self.plot, self.curves, series, symbols=True)
            if more and identifier in (self.current_job, self.residual_job, self.workflow_job):
                self.pending_jobs.add(identifier)
                self.request("watch", job=identifier, offset=history.offset)
            for index in range(self.jobs.topLevelItemCount()):
                item = self.jobs.topLevelItem(index)
                if item.data(0, Qt.ItemDataRole.UserRole) == identifier:
                    item.setText(1, job["status"])
            if identifier == self.workflow_job and job["status"] not in {"queued", "running"}:
                self.workflow_job = None
                if job["status"] == "completed":
                    self.advance_operation(job)
                self.refresh()
                if job["status"] == "completed":
                    if job["operation"] == "clear":
                        self.mesh_editor.reset()
                        self.viewer.close_renderer()
                        self.plotter = None
                    if identifier == self.mesh_export_job:
                        self.mesh_export_job = None
                        self.download_export(target="mesh")
                    elif (
                        job["operation"] in {"blockMesh", "snappyHexMesh"}
                        and self.mesh_editor.auto_view.isChecked()
                    ):
                        self.preview_mesh()
        elif action == "tail_file":
            self.data_polling = False
            if request["path"] != self.data_file or request["offset"] != self.data_offset:
                return
            self.data_offset = data["offset"]
            if data["reset"]:
                self.data_monitor = TableMonitor()
                self.data_plot.clear()
                self.data_curves.clear()
            if data["text"]:
                self.plot_samples(
                    self.data_plot, self.data_curves, self.data_monitor.feed(data["text"])
                )
        elif action == "upload":
            self.saved(
                f"Saved geometry on server at {self.info['workspace']}/{self.case}/{request['path']}"
            )
            self.refresh()
            if "surface" in envelope:
                surface = envelope["surface"]
                if request.get("patch_edit"):
                    self.mesh_editor.finish_patch_edit(surface)
                else:
                    self.show_server_surface(data, surface)
        elif action == "download":
            path = Path(data)
            if not request.get("view"):
                self.saved(f"Saved {request['path']} on this computer at {path}")
            elif request.get("target") == "geometry":
                if self.mesh_editor.state is None:
                    self.pending_geometry = (str(path), request["path"])
                    self.request("mesh_settings", case=self.case)
                else:
                    self.mesh_editor.load_geometry(str(path), request["path"])
                self.tabs.setCurrentIndex(4)
            elif path.suffix == ".zip":
                try:
                    with zipfile.ZipFile(path) as archive:
                        for name in archive.namelist():
                            if (
                                not (path.parent / name)
                                .resolve()
                                .is_relative_to(path.parent.resolve())
                            ):
                                raise ValueError("Archive contains an invalid path")
                        archive.extractall(path.parent)
                    candidates = (
                        sorted(path.parent.rglob("*.vtm"))
                        or sorted(path.parent.rglob("*.vtk"))
                        or sorted(path.parent.rglob("*.vtu"))
                    )
                    if candidates:
                        self.render(
                            [str(candidate) for candidate in candidates],
                            request.get("target", "results"),
                        )
                    else:
                        self.report_error(
                            f"Export downloaded to {path.parent}, but has no supported VTK dataset"
                        )
                except Exception as error:
                    self.report_error(str(error))
            elif path.suffix.lower() in VISUAL_TYPES:
                self.render(str(path), request.get("target", "results"))
        elif action == "install_log":
            self.saved(f"Saved server installation log on this computer at {data}")
        elif action == "case_zip":
            self.saved(f"Saved full case {request['case']} on this computer at {data}")
        elif action == "graceful_stop":
            self.log(
                "\nRequested stopAt writeNow. The solver must support runtime dictionary rereading.\n"
            )

    def closeEvent(self, event):
        if not self.closing and not self.may_discard():
            event.ignore()
            return
        if self.remote and self.remote.isRunning():
            if not self.closing:
                self.closing = True
                self.timer.stop()
                self.setEnabled(False)
                self.statusBar().showMessage("Closing connection and cleaning up temporary files…")
                self.remote.finished.connect(self.close, Qt.ConnectionType.QueuedConnection)
                self.remote.stop()
                if not self.remote.isRunning():
                    QTimer.singleShot(0, self.close)
            event.ignore()
            return
        self.timer.stop()
        self.viewer.close_renderer()
        self.mesh_editor.reset()
        self.plotter = None
        self.saved_connection.sync()
        try:
            self.preview_cache.cleanup()
            legacy_cache = self.local_state / "cache"
            if legacy_cache.is_dir() and not legacy_cache.is_symlink():
                shutil.rmtree(legacy_cache)
        except OSError as error:
            self.setEnabled(True)
            self.report_error(f"Unable to remove temporary files: {error}")
            event.ignore()
            return
        self.view_preferences.setValue("active_view", self.tabs.currentWidget().objectName())
        self.view_preferences.sync()
        event.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("FoamDesk")
    window = Window()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
