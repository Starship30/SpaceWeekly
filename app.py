from utils.ssl_setup import configure_ssl

configure_ssl()

import ctypes
import logging
import sys


def main() -> None:
    """Start the SpaceWeekly desktop application."""
    from dependency_check import dependency_message, missing_dependencies
    from logging_config import setup_logging

    missing = missing_dependencies()
    if missing:
        _show_dependency_error(dependency_message(missing))
        return

    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication, QDialog

    from resources import resource_path
    from services.workspace import needs_first_run_wizard
    from ui.first_run_wizard import FirstRunWizard

    app = QApplication(sys.argv)
    icon_path = resource_path("assets", "sspo.ico")

    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
    else:
        logging.getLogger(__name__).warning("Icon not found %s", icon_path)

    if len(sys.argv) == 3 and sys.argv[1] == "--smoke-test":
        from tools.smoke_test import run_smoke_test

        run_smoke_test(app, sys.argv[2])
        return

    if needs_first_run_wizard():
        from ui.theme import ThemeManager

        startup_theme = ThemeManager(app)
        startup_theme.apply("system")
        wizard = FirstRunWizard()
        result = wizard.exec()
        startup_theme.deleteLater()
        if result != QDialog.DialogCode.Accepted:
            return

    setup_logging()
    if getattr(sys, "frozen", False):
        from services.workspace_import import prepare_release
        from resources import workspace_path

        prepare_release(workspace_path())

    from ui.main_window import MainWindow

    window = MainWindow()
    window.show()
    sys.exit(app.exec())


def _show_dependency_error(message: str) -> None:
    if sys.platform.startswith("win"):
        ctypes.windll.user32.MessageBoxW(None, message, "SpaceWeekly", 0x10)
        return

    sys.stderr.write(message + "\n")


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    from services.release_startup import early_startup

    if early_startup():
        sys.exit(0)
    try:
        main()
    except Exception:
        if len(sys.argv) == 3 and sys.argv[1] == "--smoke-test":
            from pathlib import Path
            import traceback

            Path(sys.argv[2]).with_suffix(".error").write_text(
                traceback.format_exc(), encoding="utf-8"
            )
            sys.exit(1)
        raise
