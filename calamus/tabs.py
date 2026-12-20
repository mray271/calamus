"""Tab abstractions and Adwaita-backed implementation."""

from __future__ import annotations

import hashlib
import os
from abc import ABC, abstractmethod

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk

from calamus.editor import AbstractEditor, MarkdownEditor
from calamus.preferences import FileConfigProvider
from calamus.preview import AbstractPreview
from calamus.protocols import ExternalChangeCallback
from calamus.webkit_version import detect_webkit_version

# Files larger than this will be refused with an error dialog rather than
# loaded.  Markdown syntax highlighting and live preview rendering become
# unacceptably slow above this threshold; 20 MB matches VS Code's own
# large-file optimisation cutoff.
LARGE_FILE_SIZE_BYTES: int = 20 * 1024 * 1024  # 20 MB


DiskSignature = bytes | tuple[int, int]


def _disk_signature(path: str) -> DiskSignature | None:
    """Return a signature that reflects file contents when practical.

    Editor-sized files use a content digest, avoiding metadata-only false
    positives and same-size/same-mtime false negatives. Files above Calamus'
    load limit use size and modification time so an external change still
    reaches the existing large-file warning without hashing an unbounded file.
    """
    try:
        stat = os.stat(path)
        if stat.st_size <= LARGE_FILE_SIZE_BYTES:
            with open(path, "rb") as handle:
                return hashlib.sha256(handle.read()).digest()
    except OSError:
        return None
    return (
        stat.st_size,
        getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1_000_000_000)),
    )


class AbstractFileMonitor(ABC):
    """Reusable disk-monitor lifecycle and external-change detection."""

    def __init__(
        self,
        path: str | None = None,
        callback: ExternalChangeCallback | None = None,
        enabled: bool = True,
    ) -> None:
        self._path = path
        self._callback = callback
        self._enabled = enabled
        self._disk_signature = _disk_signature(path) if path is not None else None

    @property
    def path(self) -> str | None:
        return self._path

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_callback(self, callback: ExternalChangeCallback | None) -> None:
        self._callback = callback

    def set_path(self, path: str | None) -> None:
        """Replace the monitored path and restart monitoring when enabled."""
        self.stop()
        self._path = path
        self._disk_signature = _disk_signature(path) if path is not None else None
        self.start()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        if enabled:
            self.start()
        else:
            self.stop()

    def start(self) -> None:
        if not self._enabled or self._path is None:
            return
        self._disk_signature = _disk_signature(self._path)
        self._start_monitor()

    def stop(self) -> None:
        self._stop_monitor()

    def acknowledge(self) -> None:
        """Accept the current disk state as the new comparison baseline."""
        if self._path is not None:
            self._disk_signature = _disk_signature(self._path)

    def check_external_change(self) -> bool:
        """Check disk state and notify the callback if it changed."""
        if self._path is None:
            return False
        signature = _disk_signature(self._path)
        if signature == self._disk_signature:
            return False
        if self._callback is not None:
            # Concrete tabs pass themselves as the callback argument.
            owner = getattr(self, "_owner", None)
            if owner is not None:
                self._callback(owner)
        return True

    @abstractmethod
    def _start_monitor(self) -> None:
        """Start the implementation-specific file monitor."""

    @abstractmethod
    def _stop_monitor(self) -> None:
        """Stop the implementation-specific file monitor."""


class GioFileMonitor(AbstractFileMonitor):
    """GIO-backed implementation of AbstractFileMonitor."""

    def __init__(
        self,
        path: str | None = None,
        callback: ExternalChangeCallback | None = None,
        enabled: bool = True,
        owner: AbstractTab | None = None,
    ) -> None:
        super().__init__(path, callback, enabled)
        self._owner = owner
        self._file_monitor: Gio.FileMonitor | None = None
        self._change_timer_id: int | None = None
        self._restart_after_change = False
        self.start()

    def set_owner(self, owner: AbstractTab) -> None:
        self._owner = owner

    def _start_monitor(self) -> None:
        if self._file_monitor is not None:
            return
        gfile = Gio.File.new_for_path(self._path or "")
        try:
            monitor = gfile.monitor_file(Gio.FileMonitorFlags.NONE, None)
        except GLib.Error:
            return
        monitor.connect("changed", self._on_file_changed)
        self._file_monitor = monitor

    def _stop_monitor(self) -> None:
        if self._change_timer_id is not None:
            GLib.source_remove(self._change_timer_id)
            self._change_timer_id = None
        if self._file_monitor is not None:
            self._file_monitor.cancel()
            self._file_monitor = None

    def _on_file_changed(
        self,
        _monitor: Gio.FileMonitor,
        _file: Gio.File,
        _other_file: Gio.File | None,
        event_type: Gio.FileMonitorEvent,
    ) -> None:
        """Debounce replacement-related events and schedule a content check."""
        if event_type not in (
            Gio.FileMonitorEvent.CHANGED,
            Gio.FileMonitorEvent.CHANGES_DONE_HINT,
            Gio.FileMonitorEvent.CREATED,
            Gio.FileMonitorEvent.DELETED,
            Gio.FileMonitorEvent.RENAMED,
            Gio.FileMonitorEvent.MOVED,
            Gio.FileMonitorEvent.MOVED_IN,
            Gio.FileMonitorEvent.MOVED_OUT,
        ):
            return
        if event_type in (
            Gio.FileMonitorEvent.DELETED,
            Gio.FileMonitorEvent.RENAMED,
            Gio.FileMonitorEvent.MOVED,
            Gio.FileMonitorEvent.MOVED_IN,
            Gio.FileMonitorEvent.MOVED_OUT,
        ):
            self._restart_after_change = True
        if self._change_timer_id is not None:
            GLib.source_remove(self._change_timer_id)
        self._change_timer_id = GLib.timeout_add(150, self._on_change_debounce)

    def _on_change_debounce(self) -> bool:
        """Check after event bursts settle, restarting invalidated monitors."""
        self._change_timer_id = None
        self.check_external_change()
        if self._restart_after_change:
            self._restart_after_change = False
            self._stop_monitor()
            if self._enabled and self._path is not None:
                self._start_monitor()
        return GLib.SOURCE_REMOVE


class FileTooLargeError(Exception):
    """Raised when a file exceeds LARGE_FILE_SIZE_BYTES."""

    def __init__(self, path: str, size: int, limit: int) -> None:
        self.path = path
        self.size = size
        self.limit = limit
        size_mb = size / (1024 * 1024)
        limit_mb = limit / (1024 * 1024)
        super().__init__(
            f"{os.path.basename(path)!r} is {size_mb:.1f} MB "
            f"(limit is {limit_mb:.0f} MB)"
        )


class AbstractTab(ABC):
    """Defines a tab interface."""

    @property
    @abstractmethod
    def title(self) -> str:
        """Return the tab title."""

    @property
    @abstractmethod
    def file_path(self) -> str | None:
        """Return the active file path."""

    @property
    @abstractmethod
    def modified(self) -> bool:
        """Return whether the tab has unsaved changes."""

    @abstractmethod
    def get_editor(self) -> AbstractEditor:
        """Return the tab's editor."""

    @abstractmethod
    def get_preview(self) -> AbstractPreview:
        """Return the tab's preview."""

    @abstractmethod
    def get_widget(self) -> Gtk.Widget:
        """Return the underlying GTK widget for embedding in the tab view."""

    @abstractmethod
    def load_content(self, text: str, preview_base_path: str | None = None) -> None:
        """Load text directly into the editor without marking the tab modified."""

    @abstractmethod
    def set_editor_visible(self, visible: bool) -> None:
        """Show or hide the editor pane."""

    @abstractmethod
    def set_preview_visible(self, visible: bool) -> None:
        """Show or hide the preview pane."""

    @abstractmethod
    def save(self) -> bool:
        """Save the tab contents."""

    @abstractmethod
    def mark_saved(self) -> None:
        """Mark the tab as unmodified without writing to disk."""

    @abstractmethod
    def reload(self) -> None:
        """Reload the tab contents from disk."""

    @abstractmethod
    def load_file(self, path: str) -> None:
        """Load file contents into the tab."""

    @abstractmethod
    def set_external_change_callback(
        self, callback: ExternalChangeCallback | None
    ) -> None:
        """Set the callback invoked when the on-disk file changes externally."""

    @abstractmethod
    def set_external_monitoring_enabled(self, enabled: bool) -> None:
        """Enable or disable external-change monitoring."""

    @abstractmethod
    def acknowledge_external_change(self) -> None:
        """Record the current disk state after a user chooses to ignore it."""

    @abstractmethod
    def stop_file_monitor(self) -> None:
        """Stop external-change monitoring."""


class EditorTab(AbstractTab):
    """Concrete editor tab implementation."""

    def __init__(
        self,
        file_path: str | None = None,
        on_open_path=None,
        on_external_change: ExternalChangeCallback | None = None,
    ) -> None:
        super().__init__()
        config = FileConfigProvider().load()

        self._box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._file_path = file_path
        self._modified = False
        self._file_monitor = GioFileMonitor(
            file_path,
            callback=on_external_change,
            owner=self,
        )
        self.search_bar = Gtk.SearchBar()
        self.search_entry = Gtk.SearchEntry()
        self.editor: MarkdownEditor = MarkdownEditor()

        # WebKit version detection and instantiation.
        # Pattern allows clean version management and EOL deprecation.
        #
        # To support a new WebKit version (e.g., 7.0):
        #   1. Create calamus/webkit_preview_7x.py (copy 6x, update changed APIs)
        #   2. Update detect_webkit_version() to try 7.0 first
        #   3. Add: elif webkit_version[0] >= 7 branch below
        #   4. Add warning in detect_webkit_version() for deprecated versions
        #
        # To remove support for EOL version (e.g., when 6.0 reaches EOL):
        #   1. Remove from detect_webkit_version() completely
        #   2. Remove the corresponding elif branch below
        #   3. Delete calamus/webkit_preview_6x.py
        #   4. Update CI Dockerfiles to remove WebKit 6.0 packages
        #   5. One atomic commit removes all traces (no scattered cleanup)
        #
        # This ABC pattern ensures each version is self-contained and isolated.
        # See webkit_preview_base.py module docstring for full architecture details.

        webkit_version = detect_webkit_version()
        if webkit_version is None:
            raise RuntimeError(
                "WebKit not available. Install WebKit 6.0+ packages:\n"
                "  - Ubuntu/Debian: sudo apt install gir1.2-webkit2-6.0 libwebkit2gtk-6.0-4\n"
                "  - Fedora: sudo dnf install webkit2gtk6.0\n"
                "  - openSUSE: sudo zypper install typelib-1_0-WebKit2-4_1 libwebkit2gtk3-6_0-4"
            )

        if webkit_version[0] >= 6:
            # Import lazily to avoid requiring WebKit 6.0 at module load time
            from calamus.webkit_preview_6x import WebKitPreview_6x

            self.preview: AbstractPreview = WebKitPreview_6x(on_open_path=on_open_path)
        else:
            # WebKit 4.1 reached end-of-life on Aug 31, 2023
            raise RuntimeError(
                f"WebKit {webkit_version[0]}.{webkit_version[1]} is no longer supported.\n"
                f"WebKit 4.1 reached end-of-life on Aug 31, 2023 and no longer receives "
                f"security updates.\n"
                f"Please upgrade to WebKit 6.0+:\n"
                f"  - Ubuntu/Debian: sudo apt install gir1.2-webkit2-6.0 libwebkit2gtk-6.0-4\n"
                f"  - Fedora: sudo dnf install webkit2gtk6.0\n"
                f"  - openSUSE: sudo zypper install typelib-1_0-WebKit2-4_1 libwebkit2gtk3-6_0-4"
            )

        self._preview_timer_id: int | None = None
        self._loading: bool = False  # suppresses debounce re-render during load
        self._preview_delay_ms: int = config.getint(
            "Preview", "refresh_delay_ms", fallback=500
        )
        self._build_ui()
        self.editor.configure_from_prefs(config)
        if file_path is not None:
            self.load_file(file_path)
        else:
            self.preview.update("")

    @property
    def title(self) -> str:
        name = os.path.basename(self._file_path) if self._file_path else "Untitled"
        return f"{'*' if self._modified else ''}{name}"

    @property
    def file_path(self) -> str | None:
        return self._file_path

    @file_path.setter
    def file_path(self, value: str | None) -> None:
        self._file_path = value
        self.preview.set_file_path(value)
        self._file_monitor.set_path(value)

    @property
    def modified(self) -> bool:
        return self._modified

    def get_editor(self) -> AbstractEditor:
        return self.editor

    def get_preview(self) -> AbstractPreview:
        return self.preview

    def get_widget(self) -> Gtk.Widget:
        return self._box

    def save(self) -> bool:
        if self._file_path is None:
            return False
        try:
            with open(self._file_path, "w", encoding="utf-8") as handle:
                handle.write(self.editor.get_text())
        except OSError:
            return False
        self._modified = False
        self._file_monitor.acknowledge()
        return True

    def mark_saved(self) -> None:
        """Clear the modified flag without writing to disk."""
        self._modified = False

    def reload(self) -> None:
        if self._file_path is not None:
            self.load_file(self._file_path)

    def set_external_change_callback(
        self, callback: ExternalChangeCallback | None
    ) -> None:
        self._file_monitor.set_callback(callback)

    def set_external_monitoring_enabled(self, enabled: bool) -> None:
        self._file_monitor.set_enabled(enabled)

    def acknowledge_external_change(self) -> None:
        self._file_monitor.acknowledge()

    def stop_file_monitor(self) -> None:
        self._file_monitor.stop()

    def load_content(self, text: str, preview_base_path: str | None = None) -> None:
        """Load a string directly into the editor without marking the tab modified."""
        if preview_base_path is not None:
            self.preview.set_base_path(preview_base_path)
        elif self._file_path is not None:
            self.preview.set_file_path(self._file_path)
        self._loading = True
        try:
            self.editor.set_text(text)
        finally:
            self._loading = False
        self.preview.update(text)
        self._modified = False

    def load_file(self, path: str) -> None:
        self._file_path = path
        self.preview.set_file_path(path)
        try:
            file_size = os.path.getsize(path)
            if file_size > LARGE_FILE_SIZE_BYTES:
                raise FileTooLargeError(path, file_size, LARGE_FILE_SIZE_BYTES)
            with open(path, "r", encoding="utf-8") as handle:
                content = handle.read()
        except FileTooLargeError:
            raise
        except OSError as error:
            content = f"Error loading file: {error}"
            self._loading = True
            try:
                self.editor.set_text(content)
            finally:
                self._loading = False
            self.preview.update(content)
            self._modified = False
            self._file_monitor.set_path(path)
            return
        self._loading = True
        try:
            self.editor.set_text(content)
        finally:
            self._loading = False
        self.preview.update(content)
        self._modified = False
        self._file_monitor.set_path(path)

    def set_editor_visible(self, visible: bool) -> None:
        self._scroll_editor.set_visible(visible)

    def set_preview_visible(self, visible: bool) -> None:
        self._scroll_preview.set_visible(visible)

    def _build_ui(self) -> None:
        self.search_bar.set_child(self.search_entry)
        self.search_bar.connect_entry(self.search_entry)
        self._box.append(self.search_bar)

        self._paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self._paned.set_vexpand(True)
        self._paned.set_wide_handle(True)
        self._box.append(self._paned)

        self._scroll_editor = Gtk.ScrolledWindow()
        self._scroll_editor.set_child(self.editor.get_widget())
        self._paned.set_start_child(self._scroll_editor)

        self._scroll_preview = Gtk.ScrolledWindow()
        self._scroll_preview.set_name("preview-scrolled-window")
        # Make scrolled window propagate child's natural size
        self._scroll_preview.set_has_frame(False)
        self._scroll_preview.set_child(self.preview.get_widget())

        # Apply CSS to make scroll window background transparent
        css_provider = Gtk.CssProvider()
        css_provider.load_from_data(b"""
#preview-scrolled-window {
    background-color: transparent;
}
#preview-scrolled-window > * {
    background-color: transparent;
}
        """)
        context = self._scroll_preview.get_style_context()
        context.add_provider(css_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self._paned.set_end_child(self._scroll_preview)

        self.editor.get_buffer().connect("changed", self._on_buffer_changed)

    def _on_buffer_changed(self, _buffer: object) -> None:
        # During a programmatic load, set_text() fires this signal but the
        # preview is already being updated synchronously — skip the debounce
        # and leave _modified for load_file/load_content to reset.
        if self._loading:
            return
        self._modified = True
        # Debounce: cancel any pending preview refresh and restart the timer.
        # The preview only updates after the user pauses for _preview_delay_ms.
        if self._preview_timer_id is not None:
            GLib.source_remove(self._preview_timer_id)
        self._preview_timer_id = GLib.timeout_add(
            self._preview_delay_ms, self._flush_preview
        )

    def _flush_preview(self) -> bool:
        self._preview_timer_id = None
        GLib.idle_add(self._do_preview_update)
        return GLib.SOURCE_REMOVE

    def _do_preview_update(self) -> bool:
        self.preview.update(self.editor.get_text())
        return GLib.SOURCE_REMOVE


class AbstractTabManager(ABC):
    """Defines tab-management behavior."""

    @abstractmethod
    def get_widget(self) -> Gtk.Widget:
        """Return the widget backing the tab manager."""

    @abstractmethod
    def new_tab(self, file_path: str | None = None) -> AbstractTab:
        """Create a new tab."""

    @abstractmethod
    def open_file(self, path: str) -> None:
        """Open a file in a tab."""

    @abstractmethod
    def get_current_tab(self) -> AbstractTab | None:
        """Return the active tab."""

    @abstractmethod
    def get_current_editor(self) -> AbstractEditor | None:
        """Return the active editor."""

    @abstractmethod
    def get_current_preview(self) -> AbstractPreview | None:
        """Return the active preview."""

    @abstractmethod
    def save_current(self) -> None:
        """Save the current tab."""

    @abstractmethod
    def save_as_current(self, parent: Gtk.Window) -> None:
        """Save the current tab under a new name."""

    @abstractmethod
    def reload_current(self) -> None:
        """Reload the current tab from disk."""

    @abstractmethod
    def close_current_tab(self) -> None:
        """Close the current tab."""

    @abstractmethod
    def next_tab(self) -> None:
        """Select the next tab."""

    @abstractmethod
    def prev_tab(self) -> None:
        """Select the previous tab."""

    @abstractmethod
    def get_tab_count(self) -> int:
        """Return the number of open tabs."""

    @abstractmethod
    def get_nth_tab(self, n: int) -> AbstractTab | None:
        """Return the tab at 0-based index *n*, or None if out of range."""

    @abstractmethod
    def get_unsaved_tabs(self) -> list[str]:
        """Return display names of all tabs with unsaved changes."""

    @abstractmethod
    def set_editor_pane_visible(self, visible: bool) -> None:
        """Show or hide the editor pane across all tabs."""

    @abstractmethod
    def set_preview_pane_visible(self, visible: bool) -> None:
        """Show or hide the preview pane across all tabs."""

    @abstractmethod
    def mark_current_saved(self) -> None:
        """Mark the current tab as saved without writing to disk."""

    @abstractmethod
    def set_all_editors_editable(self, editable: bool) -> None:
        """Set the editable state of every open editor."""

    @abstractmethod
    def set_title_change_callback(self, callback: object) -> None:
        """Register a callback invoked when the active tab title changes."""


class AdwTabManager(AbstractTabManager):
    """Adwaita TabView-backed tab manager (composition — AdwTabView is final)."""

    def __init__(self, window: Gtk.Window) -> None:
        self._window = window
        self._tab_view = Adw.TabView()
        self._tab_view.set_vexpand(True)
        self._editor_visible = True
        self._preview_visible = True
        self._on_title_changed: object = None
        self._pages: dict[Adw.TabPage, EditorTab] = {}
        self._pending_external_change_tabs: set[EditorTab] = set()
        self._tab_view.connect(
            "notify::selected-page", lambda *_: self._notify_title_changed()
        )
        self._tab_view.connect("page-detached", self._on_page_detached)
        self.new_tab()

    def get_widget(self) -> Gtk.Widget:
        return self._tab_view

    def get_tab_view(self) -> Adw.TabView:
        return self._tab_view

    def set_title_change_callback(self, callback: object) -> None:
        self._on_title_changed = callback

    def _notify_title_changed(self) -> None:
        callback = getattr(self, "_on_title_changed", None)
        if callback is not None:
            callback()

    def new_tab(self, file_path: str | None = None) -> AbstractTab:
        tab = EditorTab(
            file_path,
            on_open_path=self.open_file,
            on_external_change=self._on_external_change,
        )
        tab.set_editor_visible(self._editor_visible)
        tab.set_preview_visible(self._preview_visible)
        page = self._tab_view.append(tab.get_widget())
        page.set_title(tab.title)
        self._pages[page] = tab

        def _on_buffer_changed(*_args):
            page.set_title(tab.title)
            self._notify_title_changed()

        tab.editor.get_buffer().connect("changed", _on_buffer_changed)
        self._tab_view.set_selected_page(page)
        return tab

    def _on_page_detached(
        self, _tab_view: Adw.TabView, page: Adw.TabPage, _position: int
    ) -> None:
        tab = self._pages.pop(page, None)
        if tab is not None:
            tab.stop_file_monitor()
            self._pending_external_change_tabs.discard(tab)

    def get_tab_count(self) -> int:
        return self._tab_view.get_n_pages()

    def get_nth_tab(self, n: int) -> AbstractTab | None:
        page = self._tab_view.get_nth_page(n)
        return self._pages.get(page) if page is not None else None

    def get_unsaved_tabs(self) -> list[str]:
        """Return display names of all tabs with unsaved changes."""
        return [
            os.path.basename(tab.file_path) if tab.file_path else "Untitled"
            for tab in self._pages.values()
            if tab.modified
        ]

    def set_editor_pane_visible(self, visible: bool) -> None:
        self._editor_visible = visible
        for tab in self._pages.values():
            tab.set_editor_visible(visible)

    def set_preview_pane_visible(self, visible: bool) -> None:
        self._preview_visible = visible
        for tab in self._pages.values():
            tab.set_preview_visible(visible)

    def open_file(self, path: str) -> None:
        try:
            file_size = os.path.getsize(path)
        except OSError:
            file_size = 0
        if file_size > LARGE_FILE_SIZE_BYTES:
            self._show_file_too_large_dialog(path, file_size)
            return
        # Switch to already-open tab if the file is loaded elsewhere.
        for page, tab in self._pages.items():
            if tab.file_path == path:
                self._tab_view.set_selected_page(page)
                return
        # Replace a sole clean Untitled tab rather than opening alongside it.
        if self._tab_view.get_n_pages() == 1:
            page = self._tab_view.get_nth_page(0)
            only = self._pages.get(page)
            if only is not None and only.file_path is None and not only.modified:
                only.load_file(path)
                page.set_title(only.title)
                self._notify_title_changed()
                return
        self.new_tab(path)

    def get_current_tab(self) -> AbstractTab | None:
        page = self._tab_view.get_selected_page()
        if page is None:
            return None
        return self._pages.get(page)

    def get_current_editor(self) -> AbstractEditor | None:
        tab = self.get_current_tab()
        return tab.get_editor() if tab is not None else None

    def get_current_preview(self) -> AbstractPreview | None:
        tab = self.get_current_tab()
        return tab.get_preview() if tab is not None else None

    def save_current(self) -> None:
        tab = self.get_current_tab()
        if tab is None:
            return
        if tab.file_path is None:
            self.save_as_current(self._window)
        else:
            tab.save()
            page = self._tab_view.get_selected_page()
            if page is not None:
                page.set_title(tab.title)
            self._notify_title_changed()

    def mark_current_saved(self) -> None:
        """Mark the current tab as unmodified (used for pipe-mode internal saves)."""
        tab = self.get_current_tab()
        if tab is not None:
            tab.mark_saved()
            page = self._tab_view.get_selected_page()
            if page is not None:
                page.set_title(tab.title)
            self._notify_title_changed()

    def set_all_editors_editable(self, editable: bool) -> None:
        """Set the editable state of every open editor tab."""
        for tab in self._pages.values():
            tab.get_editor().set_editable(editable)

    def save_as_current(self, parent: Gtk.Window) -> None:
        dialog = Gtk.FileDialog.new()
        dialog.save(parent, None, self._on_save_as_response)

    def reload_current(self) -> None:
        tab = self.get_current_tab()
        if tab is None or tab.file_path is None:
            return
        self._reload_tab(tab)

    def _reload_tab(self, tab: AbstractTab) -> bool:
        """Reload a tab after applying size limits and refresh its page title."""
        if tab.file_path is None:
            return False
        try:
            file_size = os.path.getsize(tab.file_path)
        except OSError:
            file_size = 0
        if file_size > LARGE_FILE_SIZE_BYTES:
            self._show_file_too_large_dialog(tab.file_path, file_size)
            return False
        tab.reload()
        pages = getattr(self, "_pages", None)
        if pages is not None:
            for page, mapped_tab in pages.items():
                if mapped_tab is tab:
                    page.set_title(tab.title)
                    break
        else:
            page = self._tab_view.get_selected_page()
            if page is not None:
                page.set_title(tab.title)
        notify = getattr(self, "_notify_title_changed", None)
        if notify is not None:
            notify()
        return True

    def close_current_tab(self) -> None:
        page = self._tab_view.get_selected_page()
        if page is not None and self._tab_view.get_n_pages() > 1:
            self._tab_view.close_page(page)

    def next_tab(self) -> None:
        if self._tab_view.get_selected_page() is not None:
            self._tab_view.select_next_page()

    def prev_tab(self) -> None:
        if self._tab_view.get_selected_page() is not None:
            self._tab_view.select_previous_page()

    def _on_save_as_response(self, dialog: Gtk.FileDialog, result: object) -> None:
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error:
            return
        if gfile is None:
            return
        tab = self.get_current_tab()
        if tab is None:
            return
        tab.file_path = gfile.get_path()
        tab.save()
        page = self._tab_view.get_selected_page()
        if page is not None:
            page.set_title(tab.title)
        self._notify_title_changed()

    def _on_external_change(self, tab: EditorTab) -> None:
        """Present at most one external-change prompt for a given open tab."""
        if tab not in self._pages.values():
            return
        if tab in self._pending_external_change_tabs:
            return
        self._pending_external_change_tabs.add(tab)

        filename = os.path.basename(tab.file_path) if tab.file_path else "Untitled"
        body = f"\u201c{filename}\u201d has been modified by another program. Reload?"
        if tab.modified:
            body += "\n\nReloading will discard unsaved changes in Calamus."

        dialog = Adw.AlertDialog.new("File modified externally", body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("reload", "Reload")
        dialog.set_response_appearance("reload", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect(
            "response",
            lambda _dialog, response: self._on_external_change_response(tab, response),
        )
        dialog.present(self._window)

    def _on_external_change_response(self, tab: EditorTab, response: str) -> None:
        """Reload the tab or acknowledge disk state according to the response."""
        self._pending_external_change_tabs.discard(tab)
        if response != "reload":
            tab.acknowledge_external_change()
            return
        if tab.file_path is None:
            return
        if not self._reload_tab(tab):
            tab.acknowledge_external_change()

    def _show_file_too_large_dialog(self, path: str, size: int) -> None:
        size_mb = size / (1024 * 1024)
        limit_mb = LARGE_FILE_SIZE_BYTES / (1024 * 1024)
        dialog = Adw.AlertDialog.new(
            "File Too Large to Open",
            f"\u201c{os.path.basename(path)}\u201d is {size_mb:.1f}\u202fMB, which "
            f"exceeds the {limit_mb:.0f}\u202fMB limit.\n\n"
            "Large files would cause slow syntax highlighting and unresponsive "
            "live preview rendering.",
        )
        dialog.add_response("ok", "OK")
        dialog.set_default_response("ok")
        dialog.present(self._window)
