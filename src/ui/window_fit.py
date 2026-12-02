"""Keep every window, title bar included, inside the screen's work area.

Windows places a new window by itself, and on some stations (small or scaled
screen, taskbar at the top, a second monitor) the main window or a dialog
opened with its title bar above the screen, so it could not be dragged back.
`install(app)` adds one application-wide check: right after a window or a
dialog is shown, it is shrunk to the work area if it is larger and moved so
that its whole frame - above all its title bar - is on the screen. Popups,
menus and tooltips are not touched; nor are maximized or full-screen windows.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QRect, Qt, QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QWidget

_FITTED_TYPES = (Qt.WindowType.Window, Qt.WindowType.Dialog)


def fitted_geometry(frame: QRect, client_w: int, client_h: int, avail: QRect,
                    min_w: int = 0, min_h: int = 0) -> tuple[int, int, int, int]:
    """(x, y, client width, client height) that put `frame` inside `avail`.

    `frame` is the window's frame (title bar and borders) and `client_w/h`
    its inner size; the difference is the frame's thickness. The size never
    goes below the window's minimum; if even that does not fit, the title
    bar (top-left corner) is kept on the screen and the rest runs off the
    bottom / right.
    """
    extra_w = max(0, frame.width() - client_w)
    extra_h = max(0, frame.height() - client_h)
    width = max(min_w, min(client_w, avail.width() - extra_w))
    height = max(min_h, min(client_h, avail.height() - extra_h))
    frame_w, frame_h = width + extra_w, height + extra_h
    x = min(frame.left(), avail.left() + avail.width() - frame_w)
    y = min(frame.top(), avail.top() + avail.height() - frame_h)
    return max(x, avail.left()), max(y, avail.top()), width, height


def keep_on_screen(window: QWidget) -> None:
    """Move / shrink `window` so its frame lies in its screen's work area."""
    if window is None or not window.isVisible() or not window.isWindow():
        return
    if window.isMaximized() or window.isFullScreen() or window.isMinimized():
        return
    screen = window.screen() or QGuiApplication.primaryScreen()
    if screen is None:
        return
    avail = screen.availableGeometry()
    frame = window.frameGeometry()
    x, y, width, height = fitted_geometry(
        frame, window.width(), window.height(), avail,
        window.minimumWidth(), window.minimumHeight(),
    )
    if (width, height) != (window.width(), window.height()):
        window.resize(width, height)
    if (x, y) != (frame.left(), frame.top()):
        window.move(x, y)  # for a window, move() places the frame's corner


class _ShowFilter(QObject):
    def eventFilter(self, obj, event):  # noqa: N802 (Qt name)
        if (
            event.type() == QEvent.Type.Show
            and isinstance(obj, QWidget)
            and obj.isWindow()
            and obj.windowType() in _FITTED_TYPES
        ):
            # After the show the frame (title bar) is known.
            QTimer.singleShot(0, lambda w=obj: _safe_fit(w))
        return False


def _safe_fit(window: QWidget) -> None:
    try:
        keep_on_screen(window)
    except RuntimeError:  # the window was deleted meanwhile
        pass


def install(app: QApplication) -> None:
    """Check every window and dialog of `app` when it is shown (once per app)."""
    if app.property("window_fit_installed"):
        return
    filt = _ShowFilter(app)
    app.installEventFilter(filt)
    app.setProperty("window_fit_installed", True)
