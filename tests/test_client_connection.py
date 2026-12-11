import warnings
from types import SimpleNamespace
from unittest.mock import Mock

from PySide6.QtCore import QSettings, QStandardPaths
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
