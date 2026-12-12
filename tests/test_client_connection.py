import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from PySide6.QtCore import QSettings, QStandardPaths, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from foamdesk.client import transport
from foamdesk.client.app import ConnectionDialog, Window


def test_windows_worker_filters_only_the_tornado_bridge_notice(tmp_path, monkeypatch):
    monkeypatch.setattr(transport, "sys", SimpleNamespace(platform="win32"))
    remote = transport.Remote({}, tmp_path)

    async def session():
        warnings.warn(
            "Proactor event loop does not implement add_reader family of methods required for zmq."
            " Registering an additional selector thread for add_reader support via tornado.",
            RuntimeWarning,
            stacklevel=1,
        )
        warnings.warn("A different transport warning", RuntimeWarning, stacklevel=1)

    monkeypatch.setattr(remote, "session", session)
    with warnings.catch_warnings(record=True) as captured:
        warnings.simplefilter("always")
        remote.run()

    assert [str(item.message) for item in captured] == ["A different transport warning"]


def test_close_clears_temporary_previews_and_preserves_downloads(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _: str(tmp_path))
    app = QApplication.instance() or QApplication([])
    window = Window()
    preview = Path(window.preview_cache.name)
    (preview / "render.vtk").write_text("temporary preview")
    legacy = tmp_path / "cache"
    legacy.mkdir()
    (legacy / "old-preview").touch()
    saved = tmp_path / "saved-case.zip"
    saved.write_bytes(b"explicitly saved")
    window.saved_connection.setValue("host", "cluster")
    assert window.close()
    assert not preview.exists()
    assert not legacy.exists()
    assert saved.read_bytes() == b"explicitly saved"
    assert window.saved_connection.value("host") == "cluster"
    app.processEvents()


def test_install_connects_first_and_successful_connection_restores_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _: str(tmp_path))
    app = QApplication.instance() or QApplication([])
    window = Window()
    connect_server = Mock()
    monkeypatch.setattr(window, "connect_server", connect_server)
    window.install_openfoam()
    connect_server.assert_called_once_with(install=True)

    submit = Mock()
    window.remote = SimpleNamespace(
        settings={
            "host": "cluster",
            "port": 2222,
            "user": "engineer",
            "key": "/keys/cluster",
            "password": "transient",
            "passphrase": "transient",
        },
        isRunning=lambda: True,
        submit=submit,
    )
    window.install_openfoam()
    assert window.install_requested
    assert not window.saved_connection.allKeys()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    info = {
        "openfoam": {"found": False},
        "workspace": "/cases",
        "install_log": "/install.log",
        "installation": {
            "supported": True,
            "release": "14",
            "distribution": "Ubuntu",
            "description": "Install signed packages",
        },
    }
    window.on_connected(info)
    app.processEvents()
    submit.assert_any_call("install")

    saved = QSettings(str(tmp_path / "connection.ini"), QSettings.Format.IniFormat)
    assert set(saved.allKeys()) == {"host", "port", "user", "key"}
    profile = {field: saved.value(field) for field in saved.allKeys()}
    profile["port"] = int(profile["port"])
    dialog = ConnectionDialog(profile=profile)
    assert dialog.settings() == {**profile, "password": "", "passphrase": ""}

    window.on_disconnected()
    assert window.info is None
    assert not window.install_in_progress
    window.remote = None
    window.close()


def test_case_tree_monitor_and_job_advancement_keep_solver_history(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _: str(tmp_path))
    app = QApplication.instance() or QApplication([])
    window = Window()
    window.select_case("example")
    window.info = {"workspace": "/cases"}
    window.request = Mock()
    data_path = "postProcessing/probes/0/U"
    entries = [
        {"path": "constant/geometry", "directory": True},
        {"path": "constant/geometry/body.stl.gz"},
        {"path": "postProcessing/probes/0", "directory": True},
        {"path": "2.5", "directory": True},
        {"path": "2.5/U"},
        {"path": data_path},
    ]
    window.on_result("cases", {"request": {}, "data": ["example"]})
    window.update_case_tree("example", entries)
    root = window.files.topLevelItem(0)
    outputs = next(
        root.child(i) for i in range(root.childCount()) if root.child(i).text(0) == "postProcessing"
    )
    outputs.setExpanded(True)
    data_item = outputs.child(0).child(0).child(0)
    assert data_item.data(0, Qt.ItemDataRole.UserRole) == ("example", data_path, False)
    window.files.setCurrentItem(data_item)
    window.update_case_tree("example", entries)
    assert window.selected_path() == data_path
    window.monitor_data_file()
    window.poll()
    window.request.assert_called_with("tail_file", case="example", path=data_path, offset=0)
    window.on_result(
        "tail_file",
        {
            "request": {"case": "example", "path": data_path, "offset": 0},
            "data": {"offset": 20, "reset": False, "text": "0,1,2\n1,3,4\n"},
        },
    )
    assert list(window.data_curves["Column 1"].getData()[1]) == [1, 3]
    assert window.result_time.findData("2.5") >= 0
    time_node = next(
        root.child(i) for i in range(root.childCount()) if root.child(i).text(0) == "2.5"
    )
    window.files.setCurrentItem(time_node.child(0))
    window.workspace_changed("Results")
    window.use_selected_field()
    assert window.operation.currentText() == "postprocess"
    assert window.result_time.currentData() == "2.5"
    assert window.export_fields.text() == "U"
    window.operation.setCurrentText("blockMesh")
    window.advance_operation({"operation": "blockMesh", "cpus": 2})
    assert window.operation.currentText() == "decompose"

    window.operation.setCurrentText("solve")
    job = {"id": "solver", "case": "example", "operation": "solve", "status": "running", "cpus": 2}
    window.on_result("start_job", {"request": {"case": "example"}, "data": job})

    def log_chunk(offset, status, step, done):
        window.on_result(
            "watch",
            {
                "request": {"job": "solver", "offset": offset},
                "data": {
                    "job": {**job, "status": status},
                    "offset": offset + 100,
                    "done": done,
                    "text": f"Time = {step}s\nSolving for p, Initial residual = 0.1\n",
                },
            },
        )

    log_chunk(0, "running", 0.1, False)
    log_chunk(100, "completed", 0.4, True)
    assert window.operation.currentText() == "reconstruct"
    window.watch_job("another-job", "reconstruct")
    assert list(window.curves["p"].getData()[0]) == [1, 2]
    window.close()
    app.processEvents()
