"""Application entry point."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import ctypes


from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

_SRC = Path(__file__).resolve().parent
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from logic.file_lock import AlreadyRunningError, SingleInstanceLock
from paths import ensure_user_data_seeded, resource_path, user_data_path, user_tmp_path
from version import SYSTEM_NAME

# NOT imported here: anything that reaches `config`, which validates `.env` at
# import time and raises on a bad value (e.g. HARDWARE_BACKEND=simulatorr). At
# module scope that exception escapes before QApplication exists, so a windowed
# EXE would die silently with no message and no console to print to. `main()`
# imports these after the app object exists and shows the error in a dialog.


def _sweep_tmp() -> None:
    """Delete leftover temp files from a previous crash before the next session."""
    import shutil
    tmp = user_tmp_path()
    if tmp.is_dir():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)


def _install_error_log() -> None:
    """Write unhandled exceptions to data/logs/errors.log.

    The EXE has no console (`console=False`), so an exception in a Qt slot or a
    timer was simply lost: the operator saw nothing and there was no trace to
    find later. This keeps a plain-text record next to the encrypted logs.
    """
    import traceback
    from datetime import datetime

    previous = sys.excepthook

    def hook(exc_type, exc, tb) -> None:
        try:
            path = user_data_path("logs", "errors.log")
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S}\n")
                handle.write("".join(traceback.format_exception(exc_type, exc, tb)))
        except Exception:
            pass
        try:
            previous(exc_type, exc, tb)
        except Exception:
            pass

    sys.excepthook = hook


def main() -> int:
    _install_error_log()
    try:
        myappid = 'powersupply.ate.v1'
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(myappid)
    except Exception as e:
        print(f"Note: Could not set AppUserModelID: {e}")

    app = QApplication.instance() or QApplication(sys.argv)
    from ui import window_fit

    # Every window and dialog is pulled into the screen's work area when it
    # is shown, so its title bar can never open above the screen.
    window_fit.install(app)

    # The single-instance check comes before any cleanup: a second launch used
    # to sweep tmp\ (deleting the running instance's active script) before it
    # discovered it was the second one.
    lock_path = user_data_path("app.lock")
    lock = SingleInstanceLock(lock_path)
    try:
        lock.acquire()
    except AlreadyRunningError as exc:
        QMessageBox.critical(None, SYSTEM_NAME, str(exc))
        return 1
    try:
        return _run(app)
    finally:
        lock.release()


def _run(app: QApplication) -> int:
    ensure_user_data_seeded()
    _sweep_tmp()

    # Deferred so a configuration error can be shown rather than killing a
    # windowless EXE in silence. `config` validates `.env` on import.
    try:
        from config import LOG_ENCRYPTION_PASSWORD
        from logic.secure_logger import migrate_legacy_logs

        # Before anything is logged: logs written with the earlier key are
        # re-encrypted once (backup kept). A failure never blocks the start;
        # the log readers still open old-key lines.
        try:
            migrate_legacy_logs(user_data_path("logs"), LOG_ENCRYPTION_PASSWORD)
        except Exception as exc:
            print(f"Log key migration skipped: {exc}")

        from logic.report_templates import ensure_templates_seeded
        from ui.views.login_dialog import LoginDialog
        from ui.views.main_window import MainWindow

        ensure_templates_seeded()
        from logic.catalog_seed import seed_catalog_if_empty

        seed_catalog_if_empty()  # fresh install: the product test is ready to run
        from logic import xml_transfer

        # The XML transfer service runs on its own (Task Scheduler at logon);
        # this is the backup that starts it if it is not running, before the
        # login screen, so pending reports move even while no one is logged in.
        xml_transfer.ensure_dirs()
        xml_transfer.start_service()
    except Exception as exc:
        QMessageBox.critical(
            None,
            f"{SYSTEM_NAME} - configuration error",
            f"The application cannot start:\n\n{exc}",
        )
        return 1

    icon_path = resource_path("ui", "assets", "icons", "AppIcon.png")
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))
    else:
        print(f"Warning: Icon not found at {icon_path}")

    while True:
        login = LoginDialog()
        if login.exec() != LoginDialog.DialogCode.Accepted:
            break

        user_info = login.get_user_info()
        window = MainWindow(user_info)
        app.setProperty("logout_requested", False)
        window.show()
        app.exec()
        if bool(app.property("logout_requested")):
            continue
        break
    return 0


def _exit_now(code: int) -> None:
    """Terminate the process, even if a non-daemon thread is still blocked.

    `sys.exit` only unwinds the main thread; the interpreter then waits for
    every non-daemon thread before the process actually dies. A runner thread
    stuck on an operator prompt therefore kept the whole application alive and
    invisible after the window closed — still holding the single-instance lock
    (so the app would not start again) and, in a hardware run, the
    instrument's one TCP slot.

    The blocking waits are fixed at the source in `test_engine`, so this is a
    backstop rather than the cure. It runs only after the normal shutdown has
    completed — `MainWindow.closeEvent` has already stopped the threads,
    released the load and flushed the reports — so nothing is cut short here
    that was not already finished or already hung.
    """
    # Best-effort only, and it must never be what stops the exit. In a windowed
    # PyInstaller build (`console=False`) there is no console attached, so
    # `sys.stdout`/`sys.stderr` are None and calling .flush() on them raised
    # AttributeError *after* the window had closed -- the user saw an "Unhandled
    # exception in script" box on every clean exit. Dev runs have real streams,
    # so this only ever failed in the packaged app.
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None:
                stream.flush()
        except Exception:
            pass
    # os._exit skips interpreter teardown, which is exactly the point: teardown
    # is what blocks on the stuck thread.
    os._exit(code)


if __name__ == "__main__":
    _exit_now(main())
