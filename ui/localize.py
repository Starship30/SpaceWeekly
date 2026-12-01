"""Qt Chinese localization helper (Chinese-only desktop build)."""
from pathlib import Path
from PySide6.QtCore import QLibraryInfo, QTranslator
from PySide6.QtWidgets import QApplication
from i18n import set_language
from resources import bundled_resource_path


def set_ui_language(_language: str = "zh_CN") -> None:
    set_language("zh_CN")
    app = QApplication.instance()
    if app is None:
        return
    translator = getattr(app, "_spaceweekly_qt_translator", None)
    if translator is not None:
        return
    name = "qtbase_zh_CN.qm"
    paths = (
        bundled_resource_path("qt-translations", name),
        Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)) / name,
    )
    translator = QTranslator(app)
    if any(translator.load(str(path)) for path in paths):
        app.installTranslator(translator)
        app._spaceweekly_qt_translator = translator
    else:
        translator.deleteLater()


def chrome(text: str) -> str:
    return text


def retranslate(_root) -> None:
    return None
