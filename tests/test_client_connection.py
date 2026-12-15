import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from PySide6.QtCore import QSettings, QStandardPaths, Qt
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QMessageBox, QPushButton

from foamdesk.client import transport
from foamdesk.client.app import ConnectionDialog, OpenFOAMDialog, Window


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
    window.tabs.setCurrentWidget(window.data_plot)
    assert window.close()
    assert not preview.exists()
    assert not legacy.exists()
    assert saved.read_bytes() == b"explicitly saved"
    assert window.saved_connection.value("host") == "cluster"
    reopened = Window()
    assert reopened.tabs.currentWidget() is reopened.data_plot
    assert reopened.close()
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


def test_openfoam_dialog_can_install_and_activate_different_releases(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _: str(tmp_path))
    app = QApplication.instance() or QApplication([])
    window = Window()
    window.request = Mock()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    foundation = {"version": "14", "found": True, "bashrc": "/opt/openfoam14/etc/bashrc"}
    opencfd = {
        "version": "v2606",
        "found": True,
        "bashrc": "/usr/lib/openfoam/openfoam2606/etc/bashrc",
    }
    plans = [
        {
            "release": edition["version"],
            "supported": True,
            "description": "Install signed packages",
            "distribution": "Ubuntu",
        }
        for edition in (foundation, opencfd)
    ]
    window.update_server_info(
        {
            "openfoam": foundation,
            "openfoam_installations": [foundation, opencfd],
            "installation": plans[0],
            "installation_choices": plans,
            "workspace": "/cases",
            "install_log": "/install.log",
        }
    )

    def click_choice(dialog, text):
        installed, available = dialog.findChildren(QComboBox)
        installed.setCurrentIndex(1)
        available.setCurrentIndex(1)
        next(button for button in dialog.findChildren(QPushButton) if button.text() == text).click()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(OpenFOAMDialog, "exec", lambda dialog: click_choice(dialog, "Use selected"))
    window.choose_openfoam()
    window.request.assert_called_once_with("configure", bashrc=opencfd["bashrc"])

    window.request.reset_mock()
    monkeypatch.setattr(
        OpenFOAMDialog, "exec", lambda dialog: click_choice(dialog, "Install selected")
    )
    window.offer_install()
    window.request.assert_called_once_with("install", release="v2606")
    window.close()
    app.processEvents()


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
    window.tabs.setCurrentWidget(window.viewer)
    window.operation.setCurrentText("postprocess")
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


def test_residual_history_requests_next_chunk_immediately(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _: str(tmp_path))
    app = QApplication.instance() or QApplication([])
    window = Window()
    window.select_case("example")
    window.request = Mock()
    window.residual_job = "solver"
    job = {"id": "solver", "case": "example", "operation": "solve", "status": "running"}
    window.on_result("watch", {
        "request": {"job": "solver", "offset": 0},
        "data": {"job": job, "offset": 100, "more": True, "done": False,
                 "text": "Time = 1\nSolving for p, Initial residual = 0.1\n"},
    })
    window.request.assert_called_with("watch", job="solver", offset=100)
    assert "solver" in window.pending_jobs
    window.on_result("watch", {
        "request": {"job": "solver", "offset": 100},
        "data": {"job": job, "offset": 200, "more": False, "done": False,
                 "text": "Time = 2\nSolving for p, Initial residual = 0.05\n"},
    })
    assert list(window.curves["p"].getData()[0]) == [1, 2]
    window.close()
    app.processEvents()


def test_meshing_tab_loads_case_without_changing_operation(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _: str(tmp_path))
    app = QApplication.instance() or QApplication([])
    window = Window()
    window.info = {"mesh_editor": True}
    submit = Mock()
    window.remote = SimpleNamespace(isRunning=lambda: True, submit=submit)
    window.operation.setCurrentText("solve")

    window.select_case("first")
    submit.assert_not_called()
    window.tabs.setCurrentWidget(window.mesh_editor)
    submit.assert_called_once_with("mesh_settings", case="first")
    window.tabs.setCurrentWidget(window.viewer)
    window.tabs.setCurrentWidget(window.mesh_editor)
    submit.assert_called_once()
    assert window.operation.currentText() == "solve"

    window.select_case("second")
    submit.assert_called_with("mesh_settings", case="second")
    window.remote = None
    assert window.close()
    app.processEvents()


def test_install_visibility_case_operations_and_deleted_tree(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _: str(tmp_path))
    app = QApplication.instance() or QApplication([])
    window = Window()
    window.request = Mock()
    assert not window.install_action.isVisible()
    info = {
        "openfoam": {"found": True, "version": "14"},
        "workspace": "/cases",
        "mesh_editor": True,
    }
    window.update_server_info(info)
    assert not window.install_action.isVisible()
    window.update_server_info({**info, "openfoam": {"found": False}})
    assert window.install_action.isVisible()
    window.on_result("cases", {"request": {}, "data": ["first", "second"]})
    window.select_case("first")
    window.on_result(
        "history", {"request": {"case": "first"}, "data": [{"time": 0, "message": "created first"}]}
    )
    window.log("first log")
    assert window.operations.count() == 1
    window.select_case("second")
    window.refresh()
    window.request.assert_any_call("history", case="second")
    assert window.operations.count() == 0
    assert not window.console.toPlainText()
    window.on_result(
        "history", {"request": {"case": "first"}, "data": [{"time": 0, "message": "stale first"}]}
    )
    assert window.operations.count() == 0
    window.on_result("cases", {"request": {}, "data": ["second"]})
    assert window.files.topLevelItemCount() == 1
    window.update_case_tree("second", [{"path": "processor0/0/U"}])
    window.update_case_tree("second", [])
    assert window.files.topLevelItem(0).childCount() == 0
    window.on_result("cases", {"request": {}, "data": []})
    assert window.case is None
    window.close()
    app.processEvents()


def test_graphical_boundary_edits_survive_patch_switch_and_json(tmp_path, monkeypatch):
    import json

    import pyvista as pv

    from foamdesk.client.viewport import Viewport

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _: str(tmp_path))
    monkeypatch.setattr(Viewport, "load", Mock())
    app = QApplication.instance() or QApplication([])
    window = Window()
    window.request = Mock()
    window.select_case("edited")
    data = {
        "revisions": {},
        "vertices": [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]],
        "scale": [1, 1, 1],
        "blocks": [],
        "surfaces": [],
        "inside_point": [0, 0, 0],
        "patches": [
            {"name": "inlet", "original": "inlet", "type": "patch", "faces": [[0, 1, 2, 3]]},
            {"name": "outlet", "original": "outlet", "type": "patch", "faces": []},
        ],
        "fields": [
            {
                "path": "0/U",
                "boundaries": {"inlet": {"type": "fixedValue"}, "outlet": {"type": "zeroGradient"}},
            }
        ],
    }
    editor = window.mesh_editor
    editor.load(data)
    assert not editor.dirty
    geometry = pv.Cube().triangulate()
    editor.load_geometry("example.stl", "constant/geometry/example.stl", (geometry, ["body"]))
    assert editor.regions.rowCount() == 1
    assert not editor.dirty
    editor.patches.selectRow(0)
    assert not editor.dirty
    editor.condition_type.setCurrentText("fixedValue")
    editor.condition_value.setText("uniform (2 0 0)")
    editor.apply_condition()
    editor.patches.selectRow(1)
    editor.patches.item(0, 0).setText("feed")
    editor.save()
    (action,) = window.request.call_args.args
    submitted = json.loads(json.dumps(window.request.call_args.kwargs["settings"]))
    assert action == "save_mesh_settings"
    assert submitted["patches"][0]["name"] == "feed"
    assert submitted["fields"][0]["boundaries"]["inlet"]["value"]["__foam_tokens__"] == [
        "uniform",
        [2, 0, 0],
    ]
    editor.dirty = False
    window.close()
    app.processEvents()


def test_picked_vertex_changes_only_the_selected_corner(tmp_path, monkeypatch):
    from foamdesk.client.viewport import Viewport

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _: str(tmp_path))
    monkeypatch.setattr(Viewport, "load", Mock())
    app = QApplication.instance() or QApplication([])
    window = Window()
    window.request = Mock()
    window.select_case("edited")
    editor = window.mesh_editor
    editor.load(
        {
            "vertices": [[x, y, z] for z in (0, 1) for x, y in ((0, 0), (1, 0), (1, 1), (0, 1))]
            + [[1.2, 1, 1]],
            "scale": [1, 1, 1],
            "inside_point": [0, 0, 0],
            "blocks": [{"vertices": list(range(8)), "cells": [2, 3, 4], "index": 2}],
            "patches": [],
            "fields": [],
            "surfaces": [],
            "revisions": {},
        }
    )

    editor.blocks.selectRow(0)
    editor.pages.setCurrentIndex(1)
    editor.pick_vertex(8)
    assert editor.vertices.currentRow() == 8
    assert not editor.dirty

    editor.pages.setCurrentIndex(0)
    editor.pick_corners.setChecked(True)
    editor.corner.setCurrentIndex(6)
    editor.pick_vertex(8)
    assert editor.dirty
    editor.save()
    window.request.assert_called_once()
    assert window.request.call_args.args == ("save_mesh_settings",)
    assert window.request.call_args.kwargs["settings"]["blocks"] == [
        {"vertices": [0, 1, 2, 3, 4, 5, 8, 7], "cells": [2, 3, 4], "index": 2}
    ]
    editor.dirty = False
    window.close()
    app.processEvents()
