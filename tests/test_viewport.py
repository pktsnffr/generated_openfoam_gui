from types import SimpleNamespace
from unittest.mock import Mock

from foamdesk.client.interactor import ViewportInteractor


def test_pointer_coordinates_follow_render_window_dimensions():
    interactor = Mock()
    widget = SimpleNamespace(
        ren_win=SimpleNamespace(GetSize=lambda: (1200, 800)),
        width=lambda: 800,
        height=lambda: 400,
        _Iren=interactor,
    )

    ViewportInteractor._setEventInformation(widget, 600, 150, False, True, "x")

    interactor.SetEventInformation.assert_called_once_with(900, 498, False, True, "x", 0, None)
