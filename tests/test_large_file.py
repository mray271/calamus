"""Tests for large-file rejection in EditorTab and AdwTabManager."""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gio", "2.0")
from gi.repository import Gio

from calamus.tabs import (
    LARGE_FILE_SIZE_BYTES,
    FileTooLargeError,
    GioFileMonitor,
    _disk_signature,
)

# ---------------------------------------------------------------------------
# FileTooLargeError
# ---------------------------------------------------------------------------


def test_file_too_large_error_message():
    err = FileTooLargeError("/tmp/huge.md", 21 * 1024 * 1024, LARGE_FILE_SIZE_BYTES)
    assert "huge.md" in str(err)
    assert "21.0 MB" in str(err)


def test_file_too_large_error_attributes():
    size = 25 * 1024 * 1024
    err = FileTooLargeError("/docs/huge.md", size, LARGE_FILE_SIZE_BYTES)
    assert err.path == "/docs/huge.md"
    assert err.size == size
    assert err.limit == LARGE_FILE_SIZE_BYTES


def test_disk_signature_tracks_content_change(tmp_path):
    path = tmp_path / "document.md"
    path.write_text("before", encoding="utf-8")
    before = _disk_signature(str(path))

    path.write_text("after content", encoding="utf-8")
    after = _disk_signature(str(path))

    assert before is not None
    assert after is not None
    assert after != before


def test_disk_signature_detects_same_size_same_mtime_content_change(tmp_path):
    path = tmp_path / "document.md"
    path.write_text("before", encoding="utf-8")
    before = path.stat()
    before_signature = _disk_signature(str(path))

    path.write_text("change", encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert _disk_signature(str(path)) != before_signature


def test_disk_signature_ignores_metadata_only_change(tmp_path):
    path = tmp_path / "document.md"
    path.write_text("unchanged", encoding="utf-8")
    before = path.stat()
    before_signature = _disk_signature(str(path))

    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))

    assert _disk_signature(str(path)) == before_signature


def test_file_monitor_acknowledges_external_change(tmp_path):
    path = tmp_path / "document.md"
    path.write_text("new content", encoding="utf-8")
    monitor = GioFileMonitor.__new__(GioFileMonitor)
    monitor._path = str(path)
    monitor._disk_signature = (1, 1)
    old_signature = monitor._disk_signature

    monitor.acknowledge()

    assert monitor._disk_signature != old_signature


def test_file_monitor_check_calls_callback_for_new_signature(tmp_path):
    path = tmp_path / "document.md"
    path.write_text("new content", encoding="utf-8")
    owner = MagicMock()
    callback = MagicMock()
    monitor = GioFileMonitor.__new__(GioFileMonitor)
    monitor._path = str(path)
    monitor._disk_signature = (1, 1)
    monitor._callback = callback
    monitor._owner = owner

    assert monitor.check_external_change() is True
    callback.assert_called_once_with(owner)


def test_file_monitor_check_ignores_current_signature(tmp_path):
    path = tmp_path / "document.md"
    path.write_text("current", encoding="utf-8")
    callback = MagicMock()
    monitor = GioFileMonitor.__new__(GioFileMonitor)
    monitor._path = str(path)
    monitor._disk_signature = _disk_signature(str(path))
    monitor._callback = callback
    monitor._owner = MagicMock()

    assert monitor.check_external_change() is False
    callback.assert_not_called()


def test_file_monitor_detects_deleted_file(tmp_path):
    path = tmp_path / "document.md"
    path.write_text("before", encoding="utf-8")
    owner = MagicMock()
    callback = MagicMock()
    monitor = GioFileMonitor.__new__(GioFileMonitor)
    monitor._path = str(path)
    monitor._disk_signature = _disk_signature(str(path))
    monitor._callback = callback
    monitor._owner = owner

    path.unlink()

    assert monitor.check_external_change() is True
    callback.assert_called_once_with(owner)


def test_file_monitor_detects_atomic_replace(tmp_path):
    path = tmp_path / "document.md"
    replacement = tmp_path / "document.md.tmp"
    path.write_text("before", encoding="utf-8")
    replacement.write_text("replacement", encoding="utf-8")
    owner = MagicMock()
    callback = MagicMock()
    monitor = GioFileMonitor.__new__(GioFileMonitor)
    monitor._path = str(path)
    monitor._disk_signature = _disk_signature(str(path))
    monitor._callback = callback
    monitor._owner = owner

    os.replace(replacement, path)

    assert monitor.check_external_change() is True
    callback.assert_called_once_with(owner)


@pytest.mark.parametrize(
    "event_type",
    [
        Gio.FileMonitorEvent.DELETED,
        Gio.FileMonitorEvent.RENAMED,
        Gio.FileMonitorEvent.MOVED,
        Gio.FileMonitorEvent.MOVED_IN,
        Gio.FileMonitorEvent.MOVED_OUT,
    ],
)
def test_file_monitor_accepts_replacement_events(event_type):
    monitor = GioFileMonitor.__new__(GioFileMonitor)
    monitor._change_timer_id = None
    monitor._restart_after_change = False

    with patch("calamus.tabs.GLib.timeout_add", return_value=7) as timeout_add:
        monitor._on_file_changed(MagicMock(), MagicMock(), MagicMock(), event_type)

    timeout_add.assert_called_once_with(150, monitor._on_change_debounce)
    assert monitor._change_timer_id == 7
    assert monitor._restart_after_change is True


class TestAdwTabManagerExternalChange:
    def _make_mock_manager(self, tab):
        from calamus.tabs import AdwTabManager

        mgr = object.__new__(AdwTabManager)
        mgr._window = MagicMock()
        mgr._tab_view = MagicMock()
        mgr._pages = {MagicMock(): tab}
        mgr._pending_external_change_tabs = {tab}
        mgr._notify_title_changed = MagicMock()
        mgr._show_file_too_large_dialog = MagicMock()
        return mgr

    def test_cancel_acknowledges_and_does_not_reload(self, tmp_path):
        from calamus.tabs import AdwTabManager

        path = tmp_path / "document.md"
        path.write_text("external", encoding="utf-8")
        tab = MagicMock()
        tab.file_path = str(path)
        tab.modified = True
        tab.acknowledge_external_change = MagicMock()
        tab.reload = MagicMock()
        mgr = self._make_mock_manager(tab)

        AdwTabManager._on_external_change_response(mgr, tab, "cancel")

        tab.acknowledge_external_change.assert_called_once_with()
        tab.reload.assert_not_called()
        assert tab not in mgr._pending_external_change_tabs

    def test_reload_reloads_and_refreshes_title(self, tmp_path):
        from calamus.tabs import AdwTabManager

        path = tmp_path / "document.md"
        path.write_text("external", encoding="utf-8")
        tab = MagicMock()
        tab.file_path = str(path)
        tab.title = "document.md"
        tab.reload = MagicMock()
        tab.acknowledge_external_change = MagicMock()
        mgr = self._make_mock_manager(tab)
        page = next(iter(mgr._pages))

        AdwTabManager._on_external_change_response(mgr, tab, "reload")

        tab.reload.assert_called_once_with()
        page.set_title.assert_called_once_with(tab.title)
        mgr._notify_title_changed.assert_called_once_with()

    def test_preview_editability_does_not_disable_external_monitoring(self):
        from calamus.tabs import AdwTabManager

        tab = MagicMock()
        manager = object.__new__(AdwTabManager)
        manager._pages = {MagicMock(): tab}

        AdwTabManager.set_all_editors_editable(manager, False)

        tab.get_editor.return_value.set_editable.assert_called_once_with(False)
        tab.set_external_monitoring_enabled.assert_not_called()


# ---------------------------------------------------------------------------
# EditorTab.load_file — size gate (no GTK required, mocked)
# ---------------------------------------------------------------------------


class TestEditorTabLargeFileSafetyNet:
    """
    EditorTab.load_file() must raise FileTooLargeError for oversized files
    without ever opening them.
    """

    def _make_mock_tab(self):
        """Return an EditorTab-like object with load_file bound but GTK faked."""
        from calamus.tabs import LARGE_FILE_SIZE_BYTES, EditorTab

        tab = EditorTab.__new__(EditorTab)
        tab._file_path = None
        tab._modified = False
        tab._file_monitor = MagicMock()
        tab.editor = MagicMock()
        tab.preview = MagicMock()
        return tab

    def test_load_file_raises_for_oversized_file(self, tmp_path):
        from calamus.tabs import EditorTab

        tab = self._make_mock_tab()
        large_file = tmp_path / "large.md"
        large_file.write_bytes(b"x" * 100)  # real file; stat will work

        oversized = LARGE_FILE_SIZE_BYTES + 1
        with patch("os.path.getsize", return_value=oversized):
            with pytest.raises(FileTooLargeError) as exc_info:
                EditorTab.load_file(tab, str(large_file))

        assert exc_info.value.size == oversized
        assert exc_info.value.limit == LARGE_FILE_SIZE_BYTES
        # Must not have read the file or set text
        tab.editor.set_text.assert_not_called()

    def test_load_file_succeeds_for_file_at_limit(self, tmp_path):
        from calamus.tabs import EditorTab

        tab = self._make_mock_tab()
        normal_file = tmp_path / "normal.md"
        normal_file.write_text("# Hello\n", encoding="utf-8")

        with patch("os.path.getsize", return_value=LARGE_FILE_SIZE_BYTES):
            EditorTab.load_file(tab, str(normal_file))

        tab.editor.set_text.assert_called_once()

    def test_load_file_succeeds_for_small_file(self, tmp_path):
        from calamus.tabs import EditorTab

        tab = self._make_mock_tab()
        small_file = tmp_path / "small.md"
        small_file.write_text("# Hi\n", encoding="utf-8")

        EditorTab.load_file(tab, str(small_file))

        tab.editor.set_text.assert_called_once_with("# Hi\n")

    def test_load_file_never_opens_oversized_file(self, tmp_path):
        from calamus.tabs import EditorTab

        tab = self._make_mock_tab()
        large_file = tmp_path / "huge.md"
        large_file.write_bytes(b"x" * 50)

        with patch("os.path.getsize", return_value=LARGE_FILE_SIZE_BYTES + 1):
            with patch("builtins.open") as mock_open:
                with pytest.raises(FileTooLargeError):
                    EditorTab.load_file(tab, str(large_file))
        mock_open.assert_not_called()


# ---------------------------------------------------------------------------
# AdwTabManager.open_file — size gate (window and GTK faked)
# ---------------------------------------------------------------------------


class TestAdwTabManagerLargeFileGate:
    """
    AdwTabManager.open_file() must refuse oversized files without creating a tab.
    """

    def _make_mock_manager(self):
        from calamus.tabs import AdwTabManager

        mgr = object.__new__(AdwTabManager)
        mgr._window = MagicMock()
        mgr._tab_view = MagicMock()
        mgr._tab_view.get_n_pages.return_value = 0
        mgr._pages = {}
        return mgr

    def test_open_file_shows_dialog_for_oversized_file(self, tmp_path):
        from calamus.tabs import AdwTabManager

        mgr = self._make_mock_manager()
        path = str(tmp_path / "huge.md")

        oversized = LARGE_FILE_SIZE_BYTES + 1
        with patch("os.path.getsize", return_value=oversized):
            with patch.object(AdwTabManager, "_show_file_too_large_dialog") as mock_dlg:
                with patch.object(AdwTabManager, "new_tab") as mock_new_tab:
                    AdwTabManager.open_file(mgr, path)

        mock_dlg.assert_called_once_with(path, oversized)
        mock_new_tab.assert_not_called()

    def test_open_file_proceeds_for_normal_file(self, tmp_path):
        from calamus.tabs import AdwTabManager

        mgr = self._make_mock_manager()
        path = str(tmp_path / "normal.md")

        with patch("os.path.getsize", return_value=1024):
            with patch.object(AdwTabManager, "_show_file_too_large_dialog") as mock_dlg:
                with patch.object(AdwTabManager, "new_tab") as mock_new_tab:
                    AdwTabManager.open_file(mgr, path)

        mock_dlg.assert_not_called()
        mock_new_tab.assert_called_once_with(path)


# ---------------------------------------------------------------------------
# AdwTabManager.reload_current — size gate
# ---------------------------------------------------------------------------


class TestAdwTabManagerReloadLargeFileGate:
    def _make_mock_manager(self, file_path):
        from calamus.tabs import AdwTabManager

        mgr = object.__new__(AdwTabManager)
        mgr._window = MagicMock()
        mgr._tab_view = MagicMock()
        mock_tab = MagicMock()
        mock_tab.file_path = file_path
        mgr.get_current_tab = MagicMock(return_value=mock_tab)
        return mgr, mock_tab

    def test_reload_blocked_for_oversized_file(self, tmp_path):
        from calamus.tabs import AdwTabManager

        path = str(tmp_path / "huge.md")
        mgr, mock_tab = self._make_mock_manager(path)

        with patch("os.path.getsize", return_value=LARGE_FILE_SIZE_BYTES + 1):
            with patch.object(AdwTabManager, "_show_file_too_large_dialog") as mock_dlg:
                AdwTabManager.reload_current(mgr)

        mock_dlg.assert_called_once()
        mock_tab.reload.assert_not_called()

    def test_reload_proceeds_for_normal_file(self, tmp_path):
        from calamus.tabs import AdwTabManager

        path = str(tmp_path / "small.md")
        mgr, mock_tab = self._make_mock_manager(path)

        with patch("os.path.getsize", return_value=512):
            with patch.object(AdwTabManager, "_show_file_too_large_dialog") as mock_dlg:
                AdwTabManager.reload_current(mgr)

        mock_dlg.assert_not_called()
        mock_tab.reload.assert_called_once()


# ---------------------------------------------------------------------------
# AdwTabManager save/current-saved title refresh
# ---------------------------------------------------------------------------


class TestAdwTabManagerSaveTitleRefresh:
    def _make_mock_manager(self):
        from calamus.tabs import AdwTabManager

        mgr = object.__new__(AdwTabManager)
        mgr._window = MagicMock()
        mgr._tab_view = MagicMock()
        mgr._notify_title_changed = MagicMock()
        mgr._pages = {}
        return mgr

    def test_save_current_refreshes_page_title(self):
        from calamus.tabs import AdwTabManager

        mgr = self._make_mock_manager()
        page = MagicMock()
        tab = MagicMock()
        tab.file_path = "/tmp/example.md"
        tab.title = "*example.md"
        mgr._tab_view.get_selected_page.return_value = page
        mgr.get_current_tab = MagicMock(return_value=tab)

        AdwTabManager.save_current(mgr)

        tab.save.assert_called_once()
        page.set_title.assert_called_once_with(tab.title)
        mgr._notify_title_changed.assert_called_once()

    def test_mark_current_saved_refreshes_page_title(self):
        from calamus.tabs import AdwTabManager

        mgr = self._make_mock_manager()
        page = MagicMock()
        tab = MagicMock()
        tab.title = "example.md"
        mgr._tab_view.get_selected_page.return_value = page
        mgr.get_current_tab = MagicMock(return_value=tab)

        AdwTabManager.mark_current_saved(mgr)

        tab.mark_saved.assert_called_once()
        page.set_title.assert_called_once_with(tab.title)
        mgr._notify_title_changed.assert_called_once()


# ---------------------------------------------------------------------------
# LARGE_FILE_SIZE_BYTES constant sanity check
# ---------------------------------------------------------------------------


def test_large_file_limit_is_20mb():
    assert LARGE_FILE_SIZE_BYTES == 20 * 1024 * 1024
