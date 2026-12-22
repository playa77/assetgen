"""Non-modal application settings dialog."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from assetgen.domain.provider_config import DEFAULT_OPENROUTER_BASE_URL
from assetgen.project.secrets import CredentialService
from assetgen.project.settings import AppSettings
from assetgen.ui.controllers import SettingsController
from assetgen.ui.theme import ThemeManager

__all__ = ["SettingsDialog"]


class SettingsDialog(QDialog):
    """Edit provider, API key, default model, theme, and external viewer."""

    settings_applied = Signal()
    provider_settings_changed = Signal()
    credentials_changed = Signal()

    def __init__(
        self,
        settings: AppSettings,
        credentials: CredentialService,
        settings_controller: SettingsController | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.credentials = credentials
        self.settings_controller = (
            settings_controller
            if settings_controller is not None
            else SettingsController(settings)
        )
        self._loading = False
        self._dirty_provider = False
        self._dirty_base_url = False
        self._dirty_model = False
        self._dirty_theme = False
        self._dirty_viewer = False
        self._loaded_provider = settings.provider
        self._loaded_base_url = settings.base_url

        self.setObjectName("settingsDialog")
        self.setWindowTitle("Settings")
        self.setModal(False)
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        layout.addWidget(self._build_provider_group())
        layout.addWidget(self._build_api_key_group())
        layout.addWidget(self._build_default_model_group())
        layout.addWidget(self._build_appearance_group())
        layout.addWidget(self._build_viewer_group())

        self.error_label = QLabel("")
        self.error_label.setObjectName("error_label")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(
            f"color: {ThemeManager.current_tokens()['danger']};"
        )
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.close_button = QPushButton("Close")
        self.close_button.setObjectName("close_button")
        self.close_button.clicked.connect(self.close)
        self.save_button = QPushButton("Save settings")
        self.save_button.setObjectName("save_button")
        self.save_button.setProperty("primary", True)
        self.save_button.clicked.connect(self.save_settings)
        buttons.addWidget(self.close_button)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)

        self._connect_dirty_tracking()
        self.load_values()

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _build_provider_group(self) -> QGroupBox:
        group = QGroupBox("Provider")
        group.setObjectName("providerGroup")
        layout = QVBoxLayout(group)
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)

        self.provider_combo = QComboBox()
        self.provider_combo.setObjectName("provider_combo")
        self.provider_combo.setAccessibleName("Image provider")
        self.provider_combo.addItem("OpenRouter", "openrouter")
        form.addRow("Provider:", self.provider_combo)

        self.base_url_edit = QLineEdit()
        self.base_url_edit.setObjectName("base_url_edit")
        self.base_url_edit.setPlaceholderText(DEFAULT_OPENROUTER_BASE_URL)
        self.base_url_edit.setAccessibleName("Provider base URL")
        form.addRow("Base URL:", self.base_url_edit)
        layout.addLayout(form)

        hint = QLabel(
            "Leave blank to use the default endpoint: "
            f"{DEFAULT_OPENROUTER_BASE_URL}"
        )
        hint.setObjectName("providerBaseUrlHint")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        return group

    def _build_api_key_group(self) -> QGroupBox:
        group = QGroupBox("API key")
        group.setObjectName("apiKeyGroup")
        layout = QVBoxLayout(group)

        info = QLabel(
            "OPENROUTER_API_KEY takes precedence when set, then an OS keyring "
            "entry if remembered, then this hidden session field. The key is "
            "never written into project files or the ordinary settings JSON."
        )
        info.setObjectName("apiKeyInfoLabel")
        info.setWordWrap(True)
        layout.addWidget(info)

        self.api_key_edit = QLineEdit()
        self.api_key_edit.setObjectName("api_key_edit")
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_key_edit.setPlaceholderText("OpenRouter API key")
        self.api_key_edit.setAccessibleName("OpenRouter API key")
        self.api_key_edit.setAccessibleDescription(
            "Hidden password field for the OpenRouter API key"
        )
        self.api_key_edit.returnPressed.connect(self.save_api_key)
        layout.addWidget(self.api_key_edit)

        self.api_key_remember = QCheckBox("Remember in system keyring")
        self.api_key_remember.setObjectName("api_key_remember")
        self.api_key_remember.setChecked(False)
        layout.addWidget(self.api_key_remember)

        key_buttons = QHBoxLayout()
        self.api_key_save_button = QPushButton("Save key")
        self.api_key_save_button.setObjectName("api_key_save_button")
        self.api_key_save_button.setProperty("primary", True)
        self.api_key_save_button.clicked.connect(self.save_api_key)
        self.api_key_clear_button = QPushButton("Clear key")
        self.api_key_clear_button.setObjectName("api_key_clear_button")
        self.api_key_clear_button.clicked.connect(self.clear_api_key)
        key_buttons.addWidget(self.api_key_save_button)
        key_buttons.addWidget(self.api_key_clear_button)
        key_buttons.addStretch(1)
        layout.addLayout(key_buttons)

        self.api_key_status_label = QLabel("")
        self.api_key_status_label.setObjectName("api_key_status_label")
        self.api_key_status_label.setWordWrap(True)
        layout.addWidget(self.api_key_status_label)
        return group

    def _build_default_model_group(self) -> QGroupBox:
        group = QGroupBox("Default model")
        group.setObjectName("defaultModelGroup")
        layout = QVBoxLayout(group)
        row = QHBoxLayout()
        self.default_model_edit = QLineEdit()
        self.default_model_edit.setObjectName("default_model_edit")
        self.default_model_edit.setPlaceholderText("Model ID (blank for provider default)")
        self.default_model_edit.setAccessibleName("Default model ID")
        row.addWidget(self.default_model_edit, 1)
        self.clear_default_model_button = QPushButton("Clear")
        self.clear_default_model_button.setObjectName("clear_default_model_button")
        self.clear_default_model_button.clicked.connect(
            self.default_model_edit.clear
        )
        row.addWidget(self.clear_default_model_button)
        layout.addLayout(row)
        return group

    def _build_appearance_group(self) -> QGroupBox:
        group = QGroupBox("Appearance")
        group.setObjectName("appearanceGroup")
        layout = QFormLayout(group)
        self.theme_combo = QComboBox()
        self.theme_combo.setObjectName("theme_combo")
        self.theme_combo.setAccessibleName("Theme")
        self.theme_combo.addItem("System", "system")
        self.theme_combo.addItem("Light", "light")
        self.theme_combo.addItem("Dark", "dark")
        layout.addRow("Theme:", self.theme_combo)
        return group

    def _build_viewer_group(self) -> QGroupBox:
        group = QGroupBox("External viewer")
        group.setObjectName("viewerGroup")
        layout = QFormLayout(group)
        self.viewer_edit = QLineEdit()
        self.viewer_edit.setObjectName("viewer_edit")
        self.viewer_edit.setPlaceholderText(
            "Viewer command (blank uses the system opener)"
        )
        self.viewer_edit.setAccessibleName("External viewer command")
        layout.addRow("Viewer command:", self.viewer_edit)
        return group

    def _connect_dirty_tracking(self) -> None:
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        self.base_url_edit.textChanged.connect(self._on_base_url_changed)
        self.default_model_edit.textChanged.connect(self._on_model_changed)
        self.theme_combo.currentIndexChanged.connect(self._on_theme_changed)
        self.viewer_edit.textChanged.connect(self._on_viewer_changed)

    # ------------------------------------------------------------------
    # Values and persistence
    # ------------------------------------------------------------------

    def load_values(self) -> None:
        self._loading = True
        widgets = (
            self.provider_combo,
            self.base_url_edit,
            self.default_model_edit,
            self.theme_combo,
            self.viewer_edit,
            self.api_key_edit,
        )
        previous_states: list[tuple[QWidget, bool]] = []
        try:
            for widget in widgets:
                previous_states.append((widget, widget.blockSignals(True)))
            self._select_combo_data(self.provider_combo, self.settings.provider)
            self.base_url_edit.setText(self.settings.base_url or "")
            self.default_model_edit.setText(self.settings.model_id or "")
            self._select_combo_data(self.theme_combo, self.settings.theme)
            self.viewer_edit.setText(self.settings.viewer or "")
            self.api_key_edit.clear()
        finally:
            for widget, previous in previous_states:
                widget.blockSignals(previous)
            self._loading = False
        self._loaded_provider = self.settings.provider
        self._loaded_base_url = self.settings.base_url
        self._clear_dirty()
        self.refresh_api_key_status()
        self._hide_error()

    def save_settings(self) -> bool:
        provider_data = self.provider_combo.currentData()
        theme_data = self.theme_combo.currentData()
        try:
            saved = self.settings_controller.update_application_settings(
                provider=str(provider_data) if provider_data is not None else "",
                base_url=self.base_url_edit.text(),
                model_id=self.default_model_edit.text(),
                theme=str(theme_data) if theme_data is not None else "",
                viewer=self.viewer_edit.text(),
            )
        except Exception as exc:
            self._show_error(str(exc))
            return False
        self._hide_error()
        provider_changed = (
            saved["provider"] != self._loaded_provider
            or saved["base_url"] != self._loaded_base_url
        )
        self._loaded_provider = saved["provider"]
        self._loaded_base_url = saved["base_url"]
        self._clear_dirty()
        if self.api_key_edit.text().strip():
            self.save_api_key()
        if provider_changed:
            self.provider_settings_changed.emit()
        self.settings_applied.emit()
        return True

    def save_api_key(self) -> bool:
        text = self.api_key_edit.text()
        if not text.strip():
            return False
        remember = bool(self.api_key_remember.isChecked())
        self.credentials.set_openrouter_key(text, remember)
        self.api_key_edit.clear()
        self.refresh_api_key_status()
        self.credentials_changed.emit()
        return True

    def clear_api_key(self) -> bool:
        self.credentials.set_openrouter_key(None, remember=False)
        self.api_key_edit.clear()
        self.refresh_api_key_status()
        self.credentials_changed.emit()
        return True

    def refresh_api_key_status(self) -> None:
        self.api_key_status_label.setText(self.api_key_status_text())

    def api_key_status_text(self) -> str:
        source = self.credentials.openrouter_key_source()
        if source == "environment":
            return "Using the OpenRouter API key from the environment."
        if source == "keyring":
            return "Using the OpenRouter API key stored in the OS keyring."
        if source == "session":
            return "Using a session-only OpenRouter API key."
        return "OpenRouter API key not configured."

    def set_credentials(self, credentials: CredentialService) -> None:
        self.credentials = credentials
        self.refresh_api_key_status()

    # ------------------------------------------------------------------
    # External synchronization
    # ------------------------------------------------------------------

    def sync_default_model(self, model_id: str | None) -> None:
        if self._dirty_model:
            return
        self._set_text_silently(self.default_model_edit, model_id or "")

    def sync_viewer(self, viewer: str | None) -> None:
        if self._dirty_viewer:
            return
        self._set_text_silently(self.viewer_edit, viewer or "")

    def sync_theme(self, mode: str) -> None:
        if self._dirty_theme:
            return
        self._loading = True
        self.theme_combo.blockSignals(True)
        try:
            self._select_combo_data(self.theme_combo, mode)
        finally:
            self.theme_combo.blockSignals(False)
            self._loading = False

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _select_combo_data(combo: QComboBox, value: str) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _set_text_silently(self, widget: QLineEdit, value: str) -> None:
        self._loading = True
        widget.blockSignals(True)
        try:
            widget.setText(value)
        finally:
            widget.blockSignals(False)
            self._loading = False

    def _clear_dirty(self) -> None:
        self._dirty_provider = False
        self._dirty_base_url = False
        self._dirty_model = False
        self._dirty_theme = False
        self._dirty_viewer = False

    def _show_error(self, message: str) -> None:
        self.error_label.setText(message or "Settings could not be saved.")
        self.error_label.setVisible(True)

    def _hide_error(self) -> None:
        self.error_label.clear()
        self.error_label.setVisible(False)

    def _on_provider_changed(self, _index: int) -> None:
        if not self._loading:
            self._dirty_provider = True

    def _on_base_url_changed(self, _text: str) -> None:
        if not self._loading:
            self._dirty_base_url = True

    def _on_model_changed(self, _text: str) -> None:
        if not self._loading:
            self._dirty_model = True

    def _on_theme_changed(self, _index: int) -> None:
        if not self._loading:
            self._dirty_theme = True

    def _on_viewer_changed(self, _text: str) -> None:
        if not self._loading:
            self._dirty_viewer = True
