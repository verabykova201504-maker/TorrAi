"""Headless UI smoke test: QT_QPA_PLATFORM=offscreen python tests/smoke_ui.py"""
from __future__ import annotations

import os
import sys
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QDialogButtonBox

from torr_ai.app.service import ApplicationService
from torr_ai.ui.chat_view import ChatView
from torr_ai.ui.dialogs import IncompleteModelsDialog, PublicCatalogDialog, WelcomeDialog
from torr_ai.ui.main_window import MainWindow
from torr_ai.ui.orchestrator_view import NumericItem


def main() -> int:
    app = QApplication(sys.argv)
    service = ApplicationService(data_dir=tempfile.mkdtemp(prefix="torrai-ui-"))
    welcome = WelcomeDialog(service)
    ok_button = welcome.buttons.button(QDialogButtonBox.StandardButton.Ok)
    assert not ok_button.isEnabled(), "onboarding must require explicit consent"
    assert not welcome.agreed
    assert welcome.quota_spin.value() >= 1
    welcome.consent.setChecked(True)
    assert ok_button.isEnabled()
    welcome.close()
    assert NumericItem("2 мс", 2.0) < NumericItem("10 мс", 10.0)
    service.start()
    window = MainWindow(service)
    window.show()
    # Signed synthetic manifests for table/selection tests (no demo bootstrap).
    from torr_ai.core.models import FileInfo, Manifest
    from torr_ai.storage.cache import build_synthetic_layer_map
    from torr_ai.trust.signing import sign_manifest

    def _smoke_manifest(release_id, name):
        size = 4 * 1024 * 1024
        return sign_manifest(
            Manifest(
                release_id=release_id,
                name=name,
                total_size=size,
                piece_size=1024 * 1024,
                files=[FileInfo("model.gguf", size)],
                layers=build_synthetic_layer_map(size, 1024 * 1024, 4),
            ),
            service.signer,
        )

    service.add_torrent(
        _smoke_manifest("local/smoke-first", "Smoke first"), defer_verify=True
    )
    service.add_torrent(
        _smoke_manifest("local/smoke-second", "Smoke second"), defer_verify=True
    )
    # UI-01: смена языка главного окна и кнопок чата без перезапуска.
    from torr_ai.ui import i18n as _i18n

    assert window.tabs.tabText(0) == "Торренты"
    _i18n.set_language("en")
    app.processEvents()
    assert window.tabs.tabText(0) == "Torrents", window.tabs.tabText(0)
    assert window.chat.btn_send.text().startswith("Send"), window.chat.btn_send.text()
    assert window.chat.lbl_mode_hint.text().startswith("Mode:"), window.chat.lbl_mode_hint.text()
    assert window.torrents.details.btn_open_folder.text() == "Open folder"
    assert hasattr(window.torrents.details, "set_entry")
    assert window._act_about.text() == "About"
    assert window.torrents.details.tabs.tabText(0) == "General"
    assert window.stats.table.horizontalHeaderItem(0).text() == "Release"
    assert window.orchestrator.tabs.tabText(0) == "Layer clones"
    assert window.chat.btn_new.text().startswith("+"), window.chat.btn_new.text()
    assert window.settings.btn_save.text() == "Save settings", window.settings.btn_save.text()
    # UI-10: тема применяется ко всему приложению и переключается живьём.
    from torr_ai.ui import theme as _theme

    _theme.apply_theme("light")
    app.processEvents()
    assert "#eef0f3" in app.styleSheet(), app.styleSheet()[:80]
    _theme.apply_theme("dark")
    app.processEvents()
    assert "#1e1f22" in app.styleSheet(), app.styleSheet()[:80]
    # UI-09: масштаб шрифта и доступные имена таблиц следуют языку.
    _theme.apply_theme("dark", 1.25)
    app.processEvents()
    assert "font-size: 15px" in app.styleSheet()
    _theme.apply_theme("dark")
    app.processEvents()
    assert window.torrents.table.accessibleName() == "Release table", window.torrents.table.accessibleName()
    # TEST-12: переключение режимов вживую — адаптер, подсказка, доступность.
    from torr_ai.inference.adapters import DistributedAdapter, OpenAICompatAdapter

    def _switch_mode(mode):
        service.settings.inference_mode = mode
        service.gateway.set_mode(mode)
        window.chat._update_availability()
        app.processEvents()

    _switch_mode("openai")
    assert isinstance(service.gateway.adapter, OpenAICompatAdapter)
    assert window.chat.lbl_mode_hint.text() == _i18n.t("chat.mode_openai")
    _switch_mode("llama-server")
    assert isinstance(service.gateway.adapter, OpenAICompatAdapter)
    assert window.chat.lbl_mode_hint.text() == _i18n.t("chat.mode_llama")
    assert not window.chat.input.isEnabled()  # путь к бинарю не задан
    _switch_mode("distributed")
    assert isinstance(service.gateway.adapter, DistributedAdapter)
    _is_real, _why = service.gateway.real_forward_probe(window.chat.current_entry())
    _expected_hint = (
        _i18n.t("chat.mode_real")
        if _is_real
        else _i18n.t("chat.mode_unavailable", why=_why)
    )
    assert window.chat.lbl_mode_hint.text() == _expected_hint
    assert not window.chat.input.isEnabled()  # без готовой модели чат закрыт
    # UI-06: поиск по настройкам прячет неподходящие строки.
    window.settings.chk_auto.setChecked(False)
    app.processEvents()
    window.settings.search_edit.setText("zzz-no-such-setting")
    app.processEvents()
    assert window.settings.listen.isHidden(), "unmatched settings row should hide"
    window.settings.search_edit.clear()
    app.processEvents()
    assert not window.settings.listen.isHidden()
    # UI-11: тост ошибки + бейдж + центр ошибок.
    window.notify_error("SmokeTitle", "SmokeText")
    app.processEvents()
    assert window._toasts.toast_count >= 1
    assert "(1)" in window.btn_errors.text(), window.btn_errors.text()
    error_dialog = window._show_error_center(modal=False)
    app.processEvents()
    assert error_dialog.error_list.count() >= 1
    assert "SmokeText" in error_dialog.copy_text()
    error_dialog.close()
    # UI-03: поиск и фильтр по статусу в таблице торрентов.
    window.torrents.search_edit.setText("zzz-no-match")
    app.processEvents()
    assert window.torrents.proxy.rowCount() == 0, window.torrents.proxy.rowCount()
    window.torrents.search_edit.clear()
    app.processEvents()
    assert window.torrents.proxy.rowCount() >= 1, window.torrents.proxy.rowCount()
    ready_index = window.torrents.status_combo.findData("READY")
    assert ready_index >= 0
    window.torrents.status_combo.setCurrentIndex(ready_index)
    app.processEvents()
    assert window.torrents.status_combo.currentData() == "READY"
    window.torrents.status_combo.setCurrentIndex(0)
    app.processEvents()
    # ERR-11/TEST-14: стресс переключения моделей при живом таймере окна.
    window.torrents.refresh()
    app.processEvents()
    assert window.torrents.proxy.rowCount() >= 2, window.torrents.proxy.rowCount()
    _details_tabs = window.torrents.details.tabs
    _peers_tab = _details_tabs.indexOf(window.torrents.details.peers)
    for _cycle in range(12):
        window.torrents.table.selectRow(_cycle % 2)
        app.processEvents()
        assert window.torrents._selected is not None
        _details_tabs.setCurrentIndex(_peers_tab)
        app.processEvents()
    window.torrents.table.selectRow(0)
    app.processEvents()
    # TEST-15: настоящие клики мыши по строкам и вкладке «Пиры» (путь пользователя).
    from PySide6.QtCore import Qt as _QtClick
    from PySide6.QtTest import QTest as _QTest

    for _cycle in range(6):
        _row = _cycle % 2
        _idx = window.torrents.table.model().index(_row, 0)
        _rect = window.torrents.table.visualRect(_idx)
        assert _rect.isValid() and not _rect.isEmpty(), (_row, _rect)
        _QTest.mouseClick(
            window.torrents.table.viewport(),
            _QtClick.MouseButton.LeftButton,
            pos=_rect.center(),
        )
        app.processEvents()
        assert window.torrents._selected is not None
        _bar = _details_tabs.tabBar()
        _trect = _bar.tabRect(_peers_tab)
        assert _trect.isValid() and not _trect.isEmpty(), _trect
        _QTest.mouseClick(_bar, _QtClick.MouseButton.LeftButton, pos=_trect.center())
        app.processEvents()
    # UI-07: фильтр оркестратора прячет строки таблиц.
    window.orchestrator.filter_edit.setText("zzz-no-match")
    app.processEvents()
    orch_rows = window.orchestrator.layers.rowCount()
    assert orch_rows == 0 or all(
        window.orchestrator.layers.isRowHidden(r) for r in range(orch_rows)
    )
    window.orchestrator.filter_edit.clear()
    app.processEvents()
    assert hasattr(window.orchestrator, "lbl_route_explain")
    _i18n.set_language("ru")
    app.processEvents()
    assert window.tabs.tabText(0) == "Торренты"
    incomplete = IncompleteModelsDialog(service, window)
    incomplete.refresh()
    incomplete.close()
    # PUB-01: диалог публичного каталога DHT отображает найденные релизы.
    catalog_dialog = PublicCatalogDialog(service, window)
    assert catalog_dialog.table.columnCount() == 6
    catalog_dialog._on_results([])
    assert catalog_dialog.table.rowCount() == 0
    catalog_dialog._on_results(
        [
            {
                "release_id": "remote/model",
                "name": "Remote Model",
                "size": 1024,
                "layers": 4,
                "license": "Apache-2.0",
                "signer": "ab" * 32,
                "local": False,
            }
        ]
    )
    assert catalog_dialog.table.rowCount() == 1
    assert catalog_dialog.table.item(0, 0).text() == "Remote Model"
    assert catalog_dialog.btn_add.isEnabled()
    catalog_dialog.close()
    sessions_before = len(service.gateway.sessions())
    second_chat = ChatView(service)
    assert len(service.gateway.sessions()) == sessions_before, "startup created extra chat session"
    second_chat.close()
    app.processEvents()
    # CHAT-01: удаление последнего чата не создаёт новый.
    from PySide6.QtWidgets import QMessageBox as _QMessageBox

    assert service.gateway.sessions() == []
    chat = ChatView(service)
    assert chat.session.id == ""
    chat.new_chat()
    assert len(service.gateway.sessions()) == 1
    _sid = chat.session.id
    _orig_question = _QMessageBox.question
    _QMessageBox.question = staticmethod(
        lambda *args, **kwargs: _QMessageBox.StandardButton.Yes
    )
    try:
        chat._delete_session(_sid)
    finally:
        _QMessageBox.question = _orig_question
    assert service.gateway.sessions() == [], service.gateway.sessions()
    assert chat.session.id == ""
    chat.close()
    app.processEvents()
    # UI-05: drag&drop файл становится вложением.
    # Для отправки нужен доступный рантайм: OpenAI-совместимый режим не
    # требует локальных весов и честно покажет ошибку недоступного сервера.
    _switch_mode("openai")
    assert window.chat.input.isEnabled()
    from pathlib import Path as _Path

    from PySide6.QtCore import QMimeData, QPoint, Qt as _Qt, QUrl as _QUrl
    from PySide6.QtGui import QDropEvent

    drop_path = _Path(tempfile.mkdtemp(prefix="torrai-drop-")) / "note.txt"
    drop_path.write_text("drop me", encoding="utf-8")
    mime = QMimeData()
    mime.setUrls([_QUrl.fromLocalFile(str(drop_path))])
    window.chat.dropEvent(
        QDropEvent(QPoint(10, 10), _Qt.DropAction.CopyAction, mime, _Qt.MouseButton.LeftButton, _Qt.KeyboardModifier.NoModifier)
    )
    app.processEvents()
    assert len(window.chat._attachments) == 1, window.chat._attachments
    window.chat._attachments.clear()
    window.chat._render_attachments()
    window.chat.input.setPlainText("Привет, TorrAi! Как ты работаешь?")
    window.chat.send()
    QTimer.singleShot(2500, app.quit)
    result = app.exec()
    # UI-05: у пользовательских сообщений есть кнопка «Изменить».
    from PySide6.QtWidgets import QPushButton as _QPushButton

    assert any(b.text() == "Изменить" for b in window.chat.findChildren(_QPushButton))
    print("UI smoke ok, tabs:", window.tabs.count(), "messages:", len(window.chat.session.messages))
    service.shutdown()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
