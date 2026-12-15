"""Qt and VTK coordinate handling for the embedded viewport."""

from pyvistaqt import QtInteractor


class ViewportInteractor(QtInteractor):
    def _setEventInformation(self, x, y, ctrl, shift, key, repeat=0, keysum=None):
        # Qt delivers widget-local logical coordinates. VTK picks against the
        # render window's pixel dimensions, which can differ from Qt's current
        # device pixel ratio during resizing or display-scale changes.
        render_window = getattr(self, "ren_win", None)
        if render_window is None:
            return super()._setEventInformation(x, y, ctrl, shift, key, repeat, keysum)
        width, height = render_window.GetSize()
        if not width or not height or not self.width() or not self.height():
            return super()._setEventInformation(x, y, ctrl, shift, key, repeat, keysum)
        scale_x = width / self.width()
        scale_y = height / self.height()
        self._Iren.SetEventInformation(
            int(round(x * scale_x)),
            int(round((self.height() - y - 1) * scale_y)),
            ctrl,
            shift,
            key,
            repeat,
            keysum,
        )
