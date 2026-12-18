"""UI Controller and Qt Application integration for EidosBot."""

import copy
import logging
import os
import queue
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import QApplication

from eidos.core.loop import AgentLoop
from eidos.core.task_run import current_run
from eidos.safety.allowlist import AllowlistManager
from eidos.safety.kill_switch import KillSwitch
from eidos.safety.risk_classifier import RiskLevel
from eidos.gateway.files import attachment_prompt
from eidos.ui.allowlist_dialog import AllowlistManagerDialog
from eidos.ui.attachments import (
    is_image_record,
    resolve_attachment_turn,
    save_chat_attachments,
)
from eidos.ui.conversations_dialog import ConversationsDialog
from eidos.ui.dialogs import ConfirmationDialog
from eidos.ui.hud import HUDOverlay
from eidos.ui.pill import StatusPill
from eidos.ui.profile_onboarding_dialog import maybe_show_profile_onboarding
from eidos.ui.settings_dialog import SettingsDialog

logger = logging.getLogger(__name__)


class UIController(QObject):
    """
    Coordinates PyQt6 widgets (HUD overlay, floating pill, dialogs)
    with the asynchronous / background agent execution loop.
    """

    # Thread-safe signal to request a modal confirmation dialog from worker threads
    signal_prompt_confirmation = pyqtSignal(str, dict, int, str)
    signal_prompt_gateway_confirmation = pyqtSignal(str, str, dict, int, str)
    signal_dismiss_gateway_confirmation = pyqtSignal(str)
    signal_update_mic_state = pyqtSignal(bool)
    signal_voice_transcribed = pyqtSignal(str)

    # Thread-safe chat signals
    signal_chat_user_message = pyqtSignal(str)
    signal_chat_assistant_message = pyqtSignal(str)
    signal_chat_thought = pyqtSignal(str)
    signal_chat_tool_start = pyqtSignal(str, dict)
    signal_chat_tool_end = pyqtSignal(str, dict)
    signal_chat_error = pyqtSignal(str)
    signal_task_running = pyqtSignal(bool)
    signal_sync_conversation = pyqtSignal(str, str, list)
    signal_remote_model_changed = pyqtSignal(str)
    signal_job_focus_changed = pyqtSignal(object, object)
    signal_file_shared = pyqtSignal(dict)
    signal_chat_intercom_message = pyqtSignal(str, str, str)  # (role, text, message_id)

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        kill_switch: Optional[KillSwitch] = None,
        allowlist: Optional[AllowlistManager] = None,
        config_path: str = "config.yaml",
    ):
        super().__init__()
        self.config = config or {}
        self.config_path = config_path
        self.kill_switch = kill_switch or KillSwitch()
        self.allowlist = allowlist or AllowlistManager()

        # Thread synchronization for modal confirmation
        self._confirm_result_queue: queue.Queue = queue.Queue()
        self._active_gateway_confirmation_id: Optional[str] = None
        self._open_confirmation_dialog: Optional[ConfirmationDialog] = None
        self._gateway_resolved_externally: bool = False

        # UI Components
        self.hud = HUDOverlay()
        self.pill = StatusPill()
        self.allowlist_dialog: Optional[AllowlistManagerDialog] = None
        self.settings_dialog: Optional[SettingsDialog] = None
        self.conversations_dialog: Optional[ConversationsDialog] = None

        self._agent_threads: Dict[str, threading.Thread] = {}
        self._agent_loop: Optional[AgentLoop] = None
        self._telegram_gw = None
        self._remote_gw = None
        self._local_files = None
        self._active_task_prompt: Optional[str] = None
        self._intercom_session = None

        self._connect_signals()
        self._register_kill_switch_callbacks()
        self.pill.set_auto_speak(
            bool(self.config.get("voice", {}).get("auto_speak_responses", True))
        )

        # Prevent Qt from quitting when modal dialogs (Settings, Allowlist, Confirmations) close
        app = QApplication.instance()
        if app is not None:
            from eidos.ui.styles import apply_global_styles

            app.setQuitOnLastWindowClosed(False)
            icon_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "assets", "eidos_icon.png"))
            if os.path.exists(icon_path):
                from PyQt6.QtGui import QIcon
                app.setWindowIcon(QIcon(icon_path))
            apply_global_styles(app)

    def _connect_signals(self):
        # Confirmation signal handling on main Qt thread
        self.signal_prompt_confirmation.connect(self._show_confirmation_dialog)
        self.signal_prompt_gateway_confirmation.connect(self._show_gateway_confirmation_dialog)
        self.signal_dismiss_gateway_confirmation.connect(self._dismiss_gateway_confirmation_dialog)

        # Pill interactions
        self.pill.signal_emergency_kill.connect(self.trigger_emergency_kill)
        self.pill.signal_reset_kill.connect(self.reset_emergency_kill)
        self.pill.signal_open_allowlist.connect(self.open_allowlist_manager)
        self.pill.signal_open_settings.connect(self.open_settings_dialog)
        self.pill.signal_open_conversations.connect(self.open_conversations_dialog)
        self.pill.signal_open_workspace.connect(self.open_workspace_folder)
        self.pill.signal_open_skills.connect(self.open_skills_folder)
        self.pill.signal_new_chat.connect(self.start_new_conversation)
        self.pill.signal_quit_app.connect(self.quit_application)
        self.pill.signal_submit_task.connect(self.start_task_in_background)
        self.pill.signal_submit_intercom.connect(self.submit_intercom_message)
        self.pill.signal_promote_intercom.connect(self.promote_intercom_message)
        self.pill.signal_toggle_mic.connect(self._toggle_voice_mic)
        self.pill.signal_toggle_auto_speak.connect(self._on_toggle_auto_speak)
        self.pill.signal_playback_toggle.connect(self._on_playback_toggle)
        self.pill.signal_playback_stop.connect(self._stop_speaking)
        self.pill.signal_playback_seek.connect(self._on_playback_seek)
        self._playback_timer = QTimer(self)
        self._playback_timer.setInterval(200)
        self._playback_timer.timeout.connect(self._sync_playback_bar)
        self._playback_timer.start()
        self.signal_update_mic_state.connect(self.pill.set_mic_recording)
        self.signal_voice_transcribed.connect(self._on_voice_transcribed)

        # Chat integration signals
        self.signal_chat_user_message.connect(self.pill.add_user_message)
        self.signal_chat_assistant_message.connect(self.pill.add_assistant_message)
        self.signal_chat_intercom_message.connect(self._on_chat_intercom_message)
        self.signal_chat_thought.connect(self.pill.add_thought_message)
        self.signal_chat_tool_start.connect(self.pill.add_tool_start_message)
        self.signal_chat_tool_end.connect(self.pill.add_tool_end_message)
        self.signal_chat_error.connect(self.pill.add_error_message)
        self.pill.signal_clear_chat.connect(self.clear_chat_history)
        self.pill.signal_stop_task.connect(self.stop_active_task)
        self.pill.signal_replay_tts.connect(self.replay_tts)
        self.pill.signal_edit_submitted.connect(self._on_message_edited)
        self.signal_task_running.connect(self.pill.set_task_running)
        self.signal_sync_conversation.connect(self._apply_conversation_sync)
        self.signal_remote_model_changed.connect(self._on_remote_model_changed)
        self.signal_job_focus_changed.connect(self.pill.update_job_scope)
        self.signal_file_shared.connect(self._handle_file_shared)

        try:
            self._shared_files().add_listener(self._on_file_shared_event)
        except Exception as exc:
            logger.debug("Could not attach shared files listener on UIController init: %s", exc)

    def _on_file_shared_event(self, record: Dict[str, Any]):
        """Thread-safe callback from SharedFileRegistry to forward shared file event."""
        try:
            self.signal_file_shared.emit(dict(record))
        except Exception as exc:
            logger.debug("Failed emitting signal_file_shared: %s", exc)

    @pyqtSlot(dict)
    def _handle_file_shared(self, record: dict):
        """Handle newly shared file record on Qt main thread and route to pill."""
        conv_id = str(record.get("conversation_id") or "")
        active_id = self._conversation_id()
        if not conv_id or not active_id or conv_id == active_id:
            self.pill.add_shared_file(record)

    @pyqtSlot(str, str, list)
    def _apply_conversation_sync(self, conv_id: str, title: str, messages: list):
        """Update desktop chat view when active conversation changes remotely."""
        try:
            files = self._shared_files().list_records(conv_id) if conv_id else []
        except Exception:
            files = []
        self.pill.load_conversation_messages(conv_id, title, messages, files=files)
        self.pill.set_task_running(self.is_task_running())
        if self.is_task_running():
            self.pill.set_status("thinking", f"Conversation: {title}")
        else:
            self.pill.set_status("idle", f"Conversation: {title}")

    @pyqtSlot()
    def clear_chat_history(self):
        """Clear conversational history in the active agent loop."""
        if self._agent_loop is not None:
            self._agent_loop.clear_history()
        self.pill.clear_shared_files()
        self.pill.set_status("idle", "Chat history cleared")

    def _register_kill_switch_callbacks(self):
        """Notify UI whenever kill switch is activated."""
        def on_kill():
            self.hud.signal_show_alert.emit("kill", 2000)
            self.pill.signal_set_status.emit("killed", "Emergency stop tripped (Ctrl+Alt+Esc)")
            self._unblock_confirmation(wait=False)
            if self._agent_loop is not None and hasattr(self._agent_loop, "voice") and self._agent_loop.voice:
                try:
                    self._agent_loop.voice.stop_speaking()
                except Exception:
                    pass
            if self._agent_loop is not None:
                cancel_all = getattr(self._agent_loop, "cancel_all_tasks", None)
                cancel_one = getattr(self._agent_loop, "cancel_task", None)
                try:
                    if callable(cancel_all):
                        cancel_all()
                    elif callable(cancel_one):
                        cancel_one()
                except Exception:
                    pass
            self.pill.set_task_running(False)

        self.kill_switch.register_callback(on_kill)

    def _drain_confirm_queue(self):
        """Discard stale confirmation responses before prompting again."""
        while True:
            try:
                self._confirm_result_queue.get_nowait()
            except queue.Empty:
                break

    def _unblock_confirmation(self, wait: bool = True):
        """Inject a denial into the confirmation queue to unblock worker threads."""
        try:
            self._confirm_result_queue.put_nowait((False, False))
        except queue.Full:
            if wait:
                self._drain_confirm_queue()
                self._confirm_result_queue.put((False, False))

    def show(self):
        """Display the HUD overlay and Floating Status Pill on screen."""
        self.hud.show()
        self.pill.show()

    def maybe_show_profile_onboarding(self):
        """First-run user profile wizard (local ~/.eidos only)."""
        if self._agent_loop is None or not getattr(self._agent_loop, "memory_enabled", False):
            return
        store = getattr(self._agent_loop, "user_store", None)
        if store is None:
            return
        maybe_show_profile_onboarding(store, parent=self.pill)

    def hide(self):
        """Hide HUD overlay and Floating Status Pill."""
        self.hud.hide()
        self.pill.hide()

    @pyqtSlot()
    def trigger_emergency_kill(self):
        """Trigger emergency stop from GUI."""
        self.kill_switch.trigger()
        self.hud.show_alert("kill", 2000)
        self.pill.set_status("killed", "Emergency stop triggered from GUI")
        self._unblock_confirmation(wait=False)

    @pyqtSlot()
    def reset_emergency_kill(self):
        """Reset emergency stop state."""
        self.kill_switch.reset()
        self.pill.set_status("idle", "Ready")

    @pyqtSlot()
    def open_allowlist_manager(self):
        """Open the Allowlist Manager window."""
        if self.allowlist_dialog is None:
            self.allowlist_dialog = AllowlistManagerDialog(allowlist=self.allowlist)
        else:
            self.allowlist_dialog.refresh_table()
        self.allowlist_dialog.show()
        self.allowlist_dialog.raise_()
        self.allowlist_dialog.activateWindow()

    @pyqtSlot()
    def open_settings_dialog(self):
        """Open the Settings dialog."""
        user_store = None
        if self._agent_loop is not None:
            user_store = getattr(self._agent_loop, "user_store", None)
        if self.settings_dialog is None:
            self.settings_dialog = SettingsDialog(
                config=self.config,
                config_path=self.config_path,
                user_store=user_store,
            )
            self.settings_dialog.signal_settings_applied.connect(self.on_settings_applied)
            self.settings_dialog.signal_open_allowlist.connect(self.open_allowlist_manager)
        else:
            self.settings_dialog.config = self.config
            if user_store is not None:
                self.settings_dialog.user_store = user_store
            self.settings_dialog.load_from_config()

        self.settings_dialog.show()
        self.settings_dialog.raise_()
        self.settings_dialog.activateWindow()

    @pyqtSlot()
    def open_conversations_dialog(self):
        """Open the Past Conversations manager window."""
        if self._agent_loop is None or not getattr(self._agent_loop, "conversation_store", None):
            self.pill.set_status("idle", "Conversation persistence is disabled.")
            return

        store = self._agent_loop.conversation_store
        active_id = getattr(self._agent_loop, "active_conversation_id", None)

        if self.conversations_dialog is None:
            self.conversations_dialog = ConversationsDialog(
                conversation_store=store,
                active_conversation_id=active_id,
            )
            self.conversations_dialog.signal_conversation_selected.connect(self.switch_conversation)
            self.conversations_dialog.signal_new_conversation.connect(self.start_new_conversation)
            self.conversations_dialog.signal_conversation_deleted.connect(self._on_conversation_deleted)
        else:
            self.conversations_dialog.store = store
            self.conversations_dialog.active_conversation_id = active_id
            self.conversations_dialog.refresh_table()

        self.conversations_dialog.show()
        self.conversations_dialog.raise_()
        self.conversations_dialog.activateWindow()

    @pyqtSlot()
    def open_workspace_folder(self):
        """Open ~/EidosWorkspace in native desktop file manager (Nemo/xdg-open)."""
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        workspace_dir = os.path.abspath(os.path.expanduser(
            self.config.get("sandbox", {}).get("default_workspace", "~/EidosWorkspace")
        ))
        os.makedirs(workspace_dir, exist_ok=True)
        for sub in ("downloads", "documents", "jobs", "skills"):
            os.makedirs(os.path.join(workspace_dir, sub), exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(workspace_dir))
        self.pill.set_status("idle", "Opened Eidos Workspace")

    @pyqtSlot()
    def open_skills_folder(self):
        """Open skills directory in native desktop file manager."""
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        skills_dir = os.path.abspath(os.path.expanduser(
            self.config.get("skills", {}).get("directory", "~/EidosWorkspace/skills")
        ))
        os.makedirs(skills_dir, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(skills_dir))
        self.pill.set_status("idle", "Opened Skills folder")

    @pyqtSlot()
    def start_new_conversation(self):
        """Start a fresh conversation thread and update chat UI."""
        if self._agent_loop is None:
            self.pill.chat_history.clear_messages()
            self.pill.clear_attachments()
            self.pill.clear_shared_files()
            self.pill.set_conversation_title("New Chat")
            self.pill.set_status("idle", "New chat started")
            return

        new_id = self._agent_loop.start_new_conversation(title="New Chat")
        self.pill.clear_attachments()
        self.pill.clear_shared_files()
        self.pill.load_conversation_messages(new_id, "New Chat", [], files=[])
        self.pill.set_status("idle", "Started new conversation")

    @pyqtSlot(str)
    def switch_conversation(self, conv_id: str):
        """Switch active conversation and load its messages into the chat UI."""
        if self._agent_loop is None or not getattr(self._agent_loop, "conversation_store", None):
            return

        store = self._agent_loop.conversation_store
        success = self._agent_loop.switch_conversation(conv_id)
        if success:
            conv = store.get_conversation(conv_id)
            title = conv.get("title", "New Chat") if conv else "New Chat"
            messages = store.get_messages(conv_id, thread="all")
            try:
                files = self._shared_files().list_records(conv_id)
            except Exception:
                files = []
            self.pill.clear_attachments()
            self.pill.load_conversation_messages(conv_id, title, messages, files=files)
            if not self.pill.is_expanded:
                self.pill.expand_chat()
            self.pill.set_status("idle", f"Loaded: {title}")

    @pyqtSlot(str)
    def _on_conversation_deleted(self, conv_id: str):
        """Handle conversation deletion from the dialog."""
        if self._agent_loop is None:
            return
        if getattr(self._agent_loop, "active_conversation_id", None) == conv_id:
            new_id = self._agent_loop.start_new_conversation(title="New Chat")
            self.pill.clear_attachments()
            self.pill.clear_shared_files()
            self.pill.load_conversation_messages(new_id, "New Chat", [], files=[])
            self.pill.set_status("idle", "Conversation deleted")

    @pyqtSlot(dict)
    def on_settings_applied(self, new_config: dict):
        """Handle dynamic live update of system settings."""
        self.config = new_config
        self.pill.set_auto_speak(
            bool(new_config.get("voice", {}).get("auto_speak_responses", True))
        )

        # Update running AgentLoop
        if self._agent_loop is not None:
            self._agent_loop.update_config(new_config)

        # Dynamically manage Telegram Gateway
        gw_cfg = new_config.get("gateway", {})
        tg_cfg = gw_cfg.get("telegram", {})
        tg_enabled = bool(tg_cfg.get("enabled", False))
        bot_token = str(tg_cfg.get("bot_token", "")).strip()

        if tg_enabled and bot_token:
            raw_uids = tg_cfg.get("allowed_user_ids", [])
            parsed_uids = {int(x) for x in raw_uids if str(x).lstrip("-").isdigit()}
            if self._telegram_gw is None:
                try:
                    from eidos.gateway import TelegramGateway
                    self._telegram_gw = TelegramGateway(
                        agent_loop=self._agent_loop,
                        token=bot_token,
                        allowed_user_ids=list(parsed_uids),
                        token_env_var=tg_cfg.get("bot_token_env", "EIDOS_TELEGRAM_BOT_TOKEN"),
                        token_file=tg_cfg.get("token_file", "~/.eidos/telegram.token"),
                        notifications_config=tg_cfg.get("notifications"),
                        remote_kill_switch_enabled=tg_cfg.get("remote_kill_switch_enabled", True),
                    )
                    self._telegram_gw.start()
                    logger.info("TelegramGateway dynamically started from GUI settings.")
                except Exception as e:
                    logger.error("Failed to start TelegramGateway from GUI: %s", e)
            else:
                self._telegram_gw.token = bot_token
                self._telegram_gw.allowed_user_ids = parsed_uids
                self._telegram_gw.notifications_config = tg_cfg.get("notifications") or {}
                self._telegram_gw.remote_kill_switch_enabled = tg_cfg.get("remote_kill_switch_enabled", True)
                if not self._telegram_gw.is_running():
                    try:
                        self._telegram_gw.start()
                        logger.info("TelegramGateway started from updated GUI settings.")
                    except Exception as e:
                        logger.error("Failed to start TelegramGateway: %s", e)
        else:
            if self._telegram_gw and self._telegram_gw.is_running():
                try:
                    self._telegram_gw.stop()
                    logger.info("TelegramGateway stopped (disabled in GUI settings).")
                except Exception as e:
                    logger.error("Error stopping TelegramGateway: %s", e)

        self._rebind_confirmation_callbacks()

        pref = new_config.get("models", {}).get("provider_preference", "local")
        self.pill.set_status("idle", f"Settings updated (Mode: {pref})")

    def notify_remote_model_change(self, summary: str) -> None:
        """Queue a phone-side model change onto the desktop UI thread."""
        self.signal_remote_model_changed.emit(summary or "Model updated")

    @pyqtSlot(str)
    def _on_remote_model_changed(self, summary: str):
        """Refresh an open settings window and show which model the phone selected."""
        if self.settings_dialog is not None:
            self.settings_dialog.config = copy.deepcopy(self.config)
            self.settings_dialog.load_from_config()
        state = getattr(self.pill, "_current_state", "idle") or "idle"
        self.pill.set_status(state, summary)

    def set_telegram_gateway(self, telegram_gw):
        """Set the Telegram Gateway instance."""
        self._telegram_gw = telegram_gw
        self._rebind_confirmation_callbacks()

    def set_remote_gateway(self, gateway):
        """Set the Remote Gateway Server instance."""
        self._remote_gw = gateway
        if gateway is not None:
            gw_files = getattr(gateway, "files", None)
            if gw_files is not None and hasattr(gw_files, "add_listener"):
                gw_files.add_listener(self._on_file_shared_event)
                if self._agent_loop is not None:
                    self._agent_loop.file_share = gw_files
                cid = self._conversation_id()
                if cid:
                    try:
                        self.pill.set_shared_files(gw_files.list_records(cid))
                    except Exception:
                        pass
        self._rebind_confirmation_callbacks()

    def _rebind_confirmation_callbacks(self):
        """Rebind multi-channel confirmation callback across Desktop modal, Web Gateway, and Telegram."""
        if self._agent_loop is None:
            return

        ui_cb = self.get_confirmation_callback()
        gw_running = (
            self._remote_gw
            and hasattr(self._remote_gw, "is_running")
            and self._remote_gw.is_running()
        )
        tg_running = (
            self._telegram_gw
            and hasattr(self._telegram_gw, "is_running")
            and self._telegram_gw.is_running()
            and bool(self._telegram_gw.allowed_user_ids)
        )

        if gw_running:
            self._remote_gw.set_confirmation_peers(
                desktop_ui=self,
                telegram_gw=self._telegram_gw if tg_running else None,
            )
            self._agent_loop.gatekeeper.custom_prompt_callback = (
                self._remote_gw.create_unified_confirmation_callback()
            )
            return

        tg_cb = (
            self._telegram_gw.create_confirmation_callback()
            if tg_running
            else None
        )
        if tg_cb:
            from eidos.gateway import TelegramGateway
            self._agent_loop.gatekeeper.custom_prompt_callback = TelegramGateway.combine_callbacks(
                ui_cb, tg_cb
            )
        else:
            self._agent_loop.gatekeeper.custom_prompt_callback = ui_cb

    @pyqtSlot()
    def quit_application(self):
        """Cleanly exit EidosBot."""
        logger.info("Exiting EidosBot from GUI menu...")
        if self._telegram_gw:
            try:
                self._telegram_gw.stop()
            except Exception as e:
                logger.warning("Error stopping Telegram Gateway: %s", e)
        if self._remote_gw:
            try:
                self._remote_gw.stop()
            except Exception as e:
                logger.warning("Error stopping Remote Gateway: %s", e)
        self.kill_switch.stop()
        app = QApplication.instance()
        if app:
            app.quit()

    def get_confirmation_callback(self):
        """
        Returns a thread-safe callback function matching Gatekeeper's signature:
        callback(action_type, details, risk_level, reason) -> Tuple[bool, bool]
        """
        def callback(action_type: str, details: Dict[str, Any], risk_level: RiskLevel, reason: str) -> Tuple[bool, bool]:
            # Emit signal to main GUI thread and block until user clicks Approve/Reject
            self._drain_confirm_queue()
            self.pill.signal_set_status.emit("confirming", f"Confirm: {action_type}")
            self.signal_prompt_confirmation.emit(action_type, details, int(risk_level), reason)

            while True:
                if self.kill_switch.is_triggered():
                    logger.warning("Confirmation denied: kill switch active")
                    return False, False
                agent = self._agent_loop
                if agent is not None and getattr(agent, "is_stop_requested", lambda: False)():
                    logger.info("Confirmation ended because the task was stopped")
                    return False, False

                try:
                    approved, remember = self._confirm_result_queue.get(timeout=0.5)
                    return approved, remember
                except queue.Empty:
                    continue

        return callback

    def request_gateway_confirmation(
        self,
        confirmation_id: str,
        action_type: str,
        details: Dict[str, Any],
        risk_level_int: int,
        reason: str,
    ) -> None:
        """Show desktop confirmation tied to the gateway's shared confirmation id."""
        self.pill.signal_set_status.emit("confirming", f"Confirm: {action_type}")
        self.signal_prompt_gateway_confirmation.emit(
            confirmation_id, action_type, details, risk_level_int, reason
        )

    def dismiss_gateway_confirmation(self, confirmation_id: str) -> None:
        """Close desktop confirmation when web or Telegram resolves first."""
        self.signal_dismiss_gateway_confirmation.emit(confirmation_id)

    @pyqtSlot(str, str, dict, int, str)
    def _show_gateway_confirmation_dialog(
        self,
        confirmation_id: str,
        action_type: str,
        details: dict,
        risk_level_int: int,
        reason: str,
    ):
        """Executed on Qt GUI main thread — shares id with web/Telegram gateway."""
        risk_level = RiskLevel(risk_level_int)
        self._gateway_resolved_externally = False
        self._active_gateway_confirmation_id = confirmation_id
        dialog = ConfirmationDialog(action_type, details, risk_level, reason)
        self._open_confirmation_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

        result = dialog.exec()
        approved = result == ConfirmationDialog.DialogCode.Accepted
        remember = dialog.remember_checked

        self._open_confirmation_dialog = None
        self._active_gateway_confirmation_id = None

        if self._gateway_resolved_externally:
            return

        if self._remote_gw:
            self._remote_gw.resolve_confirmation(confirmation_id, approved, remember)

    @pyqtSlot(str)
    def _dismiss_gateway_confirmation_dialog(self, confirmation_id: str):
        if self._active_gateway_confirmation_id != confirmation_id:
            return
        self._gateway_resolved_externally = True
        if self._open_confirmation_dialog is not None:
            self._open_confirmation_dialog.reject()

    @pyqtSlot(str, dict, int, str)
    def _show_confirmation_dialog(self, action_type: str, details: dict, risk_level_int: int, reason: str):
        """Executed on Qt GUI main thread."""
        risk_level = RiskLevel(risk_level_int)
        dialog = ConfirmationDialog(action_type, details, risk_level, reason)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

        result = dialog.exec()
        approved = (result == ConfirmationDialog.DialogCode.Accepted)
        remember = dialog.remember_checked

        try:
            self._confirm_result_queue.put_nowait((approved, remember))
        except queue.Full:
            self._drain_confirm_queue()
            self._confirm_result_queue.put((approved, remember))

    def set_agent_loop(self, agent_loop: AgentLoop):
        """Attach agent loop and hook UI visual feedback to perception and actions."""
        self._agent_loop = agent_loop

        # Initialize Intercom Session
        try:
            from eidos.voice.intercom import IntercomSession
            self._intercom_session = IntercomSession(
                model_client=agent_loop.model,
                conversation_store=agent_loop.conversation_store,
                telemetry=getattr(agent_loop, "telemetry", None),
                steering_callback=agent_loop.steer_task,
            )
        except Exception as exc:
            logger.warning("Could not initialize IntercomSession: %s", exc)

        # Wire file sharing registry between agent loop and desktop UI
        registry = self._shared_files()
        if getattr(agent_loop, "file_share", None) is None:
            agent_loop.file_share = registry
        elif hasattr(agent_loop.file_share, "add_listener"):
            agent_loop.file_share.add_listener(self._on_file_shared_event)

        # Hook gatekeeper's confirmation prompt to UI modal (and remote callbacks if present)
        self._rebind_confirmation_callbacks()

        # Wrap agent inputs to render HUD reticles before clicks
        original_click = agent_loop.inputs.click

        def visual_click(x: int, y: int, button: str = "left", clicks: int = 1):
            self.hud.signal_show_click.emit(x, y, "#ff5555", 350)
            self.pill.signal_set_status.emit("executing", f"Click at ({x}, {y})")
            return original_click(x=x, y=y, button=button, clicks=clicks)

        agent_loop.inputs.click = visual_click

        # Register voice state callbacks with VoiceManager
        if hasattr(agent_loop, "voice") and agent_loop.voice:
            agent_loop.voice.register_on_state_change(
                lambda is_rec: self.signal_update_mic_state.emit(is_rec)
            )
            agent_loop.voice.register_on_transcribed(
                lambda text: self.signal_voice_transcribed.emit(text)
            )

        # Register execution and chat callbacks with AgentLoop.
        # A cloud task in another conversation must not write into the open chat.
        def _on_thought(text: str):
            if self._chat_event_visible():
                self.signal_chat_thought.emit(text)

        def _on_tool_start(name: str, arguments: Any):
            if self._chat_event_visible():
                self.signal_chat_tool_start.emit(name, arguments)

        def _on_tool_end(name: str, result: Any):
            if self._chat_event_visible():
                self.signal_chat_tool_end.emit(name, result)

        def _on_response(text: str):
            if self._chat_event_visible():
                self.signal_chat_assistant_message.emit(text)

        agent_loop.register_callback("on_thought", _on_thought)
        agent_loop.register_callback("on_tool_start", _on_tool_start)
        agent_loop.register_callback("on_tool_end", _on_tool_end)
        agent_loop.register_callback("on_response", _on_response)
        agent_loop.register_callback(
            "on_conversation_title_changed",
            lambda t: self.pill.signal_set_conversation_title.emit(t),
        )

        # Remote conversation change synchronization (e.g. switched from Mobile Gateway)
        def _on_remote_conv_changed(cid, title):
            msgs = []
            if getattr(agent_loop, "conversation_store", None) and cid:
                try:
                    msgs = agent_loop.conversation_store.get_messages(cid, thread="all")
                except Exception:
                    pass
            self.signal_sync_conversation.emit(cid or "", title or "New Chat", msgs)

        agent_loop.register_callback("on_conversation_changed", _on_remote_conv_changed)

        # Remote task start synchronization (e.g. prompt sent from mobile gateway)
        def _on_remote_task_start(goal: str):
            if not self._chat_event_visible():
                return
            self.signal_task_running.emit(True)
            if not self.is_task_running() or self._active_task_prompt != goal:
                self.signal_chat_user_message.emit(goal)
                self.pill.signal_set_status.emit("thinking", f"Task: {goal}")

        def _on_task_finished(*_args):
            self.signal_task_running.emit(self.is_task_running())

        agent_loop.register_callback("on_task_start", _on_remote_task_start)
        agent_loop.register_callback("on_task_finish", _on_task_finished)
        agent_loop.register_callback(
            "on_background_activity",
            lambda active, task, details: self.pill.signal_set_background_activity.emit(active, task, details),
        )

        # Project Job Focus synchronization (PROJECT_JOBS.md Phase 13.6 & Phase 14)
        def _sync_job_focus():
            primary = None
            if getattr(agent_loop, "active_job", None) and isinstance(agent_loop.active_job, dict):
                primary = {
                    "name": agent_loop.active_job.get("name") or agent_loop.active_job.get("job_name", "Job"),
                    "job_id": agent_loop.active_job.get("job_id", ""),
                    "path": agent_loop.active_job.get("directories", {}).get("job_dir"),
                }
                if agent_loop.active_job.get("parent_job_id"):
                    primary["parent_job_id"] = agent_loop.active_job.get("parent_job_id")
                    primary["parent_name"] = (
                        agent_loop.active_job.get("parent_job_name")
                        or agent_loop.active_job.get("parent_job_id")
                    )
                mcp_cfg = getattr(agent_loop, "mcp_config", None)
                ints = mcp_cfg.resolve_job_integrations(agent_loop.active_job) if mcp_cfg else []
                if ints:
                    primary["integration"] = ints[0]
            elif getattr(agent_loop, "active_integration_focus", None):
                primary = {
                    "integration_focus": agent_loop.active_integration_focus,
                }
            running = []
            if getattr(agent_loop, "jobs", None):
                w_id = agent_loop.jobs.get_active_worker_job_id()
                if w_id:
                    w_man = agent_loop.jobs.load_manifest(w_id)
                    w_name = (w_man.get("name") or w_man.get("job_name") or w_id) if w_man else w_id
                    w_prog = (w_man.get("progress") if w_man else None) or {}
                    running.append({
                        "name": w_name,
                        "completed_items": int(w_prog.get("completed_items", 0)),
                        "total_items": int(w_prog.get("total_items", 0)),
                    })
            self.signal_job_focus_changed.emit(primary, running)

        agent_loop.register_callback("on_job_focus", _sync_job_focus)
        _sync_job_focus()

        # Restore persistent conversation into chat UI on startup
        if getattr(agent_loop, "conversation_store", None) and getattr(agent_loop, "active_conversation_id", None):
            conv = agent_loop.conversation_store.get_conversation(agent_loop.active_conversation_id)
            title = conv.get("title", "New Chat") if conv else "New Chat"
            msgs = agent_loop.conversation_store.get_messages(agent_loop.active_conversation_id, thread="all")
            try:
                files = self._shared_files().list_records(agent_loop.active_conversation_id)
            except Exception:
                files = []
            self.pill.load_conversation_messages(agent_loop.active_conversation_id, title, msgs, files=files)

    @pyqtSlot(str)
    def _on_voice_transcribed(self, text: str):
        """Route transcribed speech to Intercom or Worker task based on mode and activity."""
        cleaned = (text or "").strip()
        if not cleaned:
            return

        voice_cfg = self.config.get("voice", {})
        if not voice_cfg.get("enabled", True):
            self.pill.set_prompt_text(cleaned)
            return
        if not voice_cfg.get("auto_submit_transcription", True):
            self.pill.set_prompt_text(cleaned)
            return

        # 1. If Intercom mode is active on the pill OR if worker is currently running a task:
        if getattr(self.pill, "_intercom_mode", False) or self.is_task_running():
            logger.info("Auto-submitting transcribed speech to Intercom: '%s'", cleaned)
            self.pill.clear_prompt()
            self.submit_intercom_message(cleaned)
            return

        # 2. Check for explicit slash commands
        if cleaned.startswith("/intercom ") or cleaned.startswith("/chat ") or cleaned.startswith("/steer "):
            self.pill.clear_prompt()
            self.submit_intercom_message(cleaned)
            return

        # 3. Otherwise submit as normal worker task turn
        logger.info("Auto-submitting transcribed speech as worker task turn: '%s'", cleaned)
        self.pill.set_prompt_text(cleaned)
        self.start_task_in_background(cleaned, self.pill.attachment_payload())

    @pyqtSlot(bool)
    def _on_toggle_auto_speak(self, enabled: bool):
        """Persist the web-style Auto-Read toggle and silence playback when it turns off."""
        enabled = bool(enabled)
        voice_cfg = self.config.setdefault("voice", {})
        voice_cfg["auto_speak_responses"] = enabled

        if self._agent_loop is not None:
            loop_cfg = getattr(self._agent_loop, "config", None)
            if isinstance(loop_cfg, dict) and loop_cfg is not self.config:
                loop_cfg.setdefault("voice", {})["auto_speak_responses"] = enabled

        self._persist_auto_speak(enabled)

        if self.settings_dialog is not None and hasattr(self.settings_dialog, "chk_auto_speak"):
            self.settings_dialog.chk_auto_speak.setChecked(enabled)

        if not enabled:
            self._stop_speaking()

    def _persist_auto_speak(self, enabled: bool) -> None:
        """Update voice.auto_speak_responses in config.yaml without rewriting the rest of the file."""
        path = self.config_path
        if not path or not os.path.isfile(path):
            return
        value = "true" if enabled else "false"
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError as exc:
            logger.warning("Could not read config to save Auto-Read: %s", exc)
            return

        pattern = re.compile(r"^([ \t]*auto_speak_responses:[ \t]*)\S+", re.MULTILINE)
        if pattern.search(text):
            updated = pattern.sub(rf"\g<1>{value}", text, count=1)
        else:
            voice_header = re.compile(r"^(voice:[ \t]*(?:#.*)?\n)", re.MULTILINE)
            match = voice_header.search(text)
            line = f"  auto_speak_responses: {value}\n"
            if match:
                updated = text[: match.end()] + line + text[match.end() :]
            else:
                suffix = "" if text.endswith("\n") or not text else "\n"
                updated = f"{text}{suffix}\nvoice:\n{line}"

        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(updated)
        except OSError as exc:
            logger.warning("Could not save Auto-Read setting: %s", exc)

    def _voice(self):
        loop = self._agent_loop
        if loop is None:
            return None
        voice = getattr(loop, "voice", None)
        if voice is None or not hasattr(voice, "playback_snapshot"):
            return None
        return voice

    def _sync_playback_bar(self) -> None:
        voice = self._voice()
        if voice is None:
            self.pill.set_playback({"active": False})
            return
        try:
            if hasattr(voice, "pump_playback"):
                voice.pump_playback()
            self.pill.set_playback(voice.playback_snapshot())
        except Exception:
            logger.debug("Speech bar update failed", exc_info=True)

    def _on_playback_toggle(self) -> None:
        voice = self._voice()
        if voice is None:
            return
        try:
            snap = voice.playback_snapshot()
            if snap.get("playing"):
                voice.pause_playback()
            else:
                voice.resume_playback()
                if hasattr(voice, "pump_playback"):
                    voice.pump_playback()
        except Exception:
            logger.debug("Speech bar play/pause failed", exc_info=True)

    def _on_playback_seek(self, seconds: int) -> None:
        voice = self._voice()
        if voice is None:
            return
        try:
            voice.seek_playback(int(seconds))
        except Exception:
            logger.debug("Speech bar seek failed", exc_info=True)

    def _stop_speaking(self) -> None:
        """Halt any TTS that is already playing."""
        if self._agent_loop is None or not hasattr(self._agent_loop, "voice") or not self._agent_loop.voice:
            return
        try:
            self._agent_loop.voice.stop_speaking()
        except Exception:
            logger.debug("stop_speaking failed while turning Auto-Read off", exc_info=True)

    @pyqtSlot()
    def _toggle_voice_mic(self):
        """Toggle push-to-talk microphone recording."""
        if self._agent_loop is None or not hasattr(self._agent_loop, "voice") or not self._agent_loop.voice:
            self.pill.set_status("error", "Voice subsystem not available.")
            return

        voice = self._agent_loop.voice
        if voice.is_recording():
            pending_fn = getattr(voice, "pending_stt_count", None)
            already_busy = bool(callable(pending_fn) and pending_fn() > 0)
            self.pill.signal_set_status.emit(
                "thinking",
                "STT queued — waiting for active transcription..."
                if already_busy
                else "Transcribing speech...",
            )

            def _stop():
                text = voice.stop_listening()
                still_busy = voice.is_recording() or (callable(pending_fn) and pending_fn() > 0)
                if text:
                    if not still_busy:
                        self.pill.signal_set_status.emit("idle", f"Heard: '{text}'")
                elif not still_busy:
                    self.pill.signal_set_status.emit("idle", "No speech detected.")

            threading.Thread(target=_stop, daemon=True).start()
        else:
            free = getattr(self._agent_loop, "local_machine_is_free", None)
            if callable(free) and not free():
                self.pill.set_status("idle", "Dictation waits until the local model is free.")
                return
            voice.start_listening()
            self.pill.signal_set_status.emit("perceiving", "Listening to mic...")

    def _parallel_actions(self) -> bool:
        loop = self._agent_loop
        allowed = getattr(loop, "parallel_actions_allowed", None) if loop is not None else None
        if not callable(allowed):
            return False
        try:
            return bool(allowed())
        except Exception:
            return False

    def _reap_task_threads(self) -> None:
        finished = [key for key, thread in self._agent_threads.items() if not thread.is_alive()]
        for key in finished:
            self._agent_threads.pop(key, None)

    def _chat_event_visible(self) -> bool:
        """True when the worker's task belongs to the conversation open on the desktop."""
        run = current_run.get()
        if run is None or not run.conversation_id:
            return True
        active = getattr(self._agent_loop, "active_conversation_id", None)
        return run.conversation_id == (active or "")

    def is_task_running(self) -> bool:
        """True when the open chat has a task, or any task when the provider is local."""
        self._reap_task_threads()
        loop = self._agent_loop
        if loop is None:
            return bool(self._agent_threads)
        if not self._parallel_actions():
            if getattr(loop, "has_running_task", lambda: False)():
                return True
            return bool(self._agent_threads)
        cid = self._conversation_id()
        running_fn = getattr(loop, "conversation_is_running", None)
        if cid and callable(running_fn):
            # A stopped-then-detached run is finished in the loop even though
            # its thread is still exiting; do not resurrect the Stop button.
            return bool(running_fn(cid))
        thread = self._agent_threads.get(cid or "desktop")
        return thread is not None and thread.is_alive()

    def _shared_files(self):
        """Inbox registry shared with the web app when the gateway is running."""
        gateway = self._remote_gw
        registry = getattr(gateway, "files", None) if gateway is not None else None
        if registry is not None:
            return registry
        if self._agent_loop is not None and getattr(self._agent_loop, "file_share", None) is not None:
            return self._agent_loop.file_share
        if self._local_files is None:
            from eidos.gateway.files import SharedFileRegistry

            self._local_files = SharedFileRegistry()
        return self._local_files

    def _conversation_id(self) -> str:
        raw = getattr(self._agent_loop, "active_conversation_id", None)
        return str(raw) if raw else ""

    def start_task_in_background(self, task_prompt: str, attachments: Any = None):
        """Run an agent task in a dedicated worker thread so GUI remains responsive."""
        pending = list(attachments or [])
        if self._agent_loop is None:
            logger.error("No AgentLoop registered with UIController.")
            self.signal_chat_error.emit("Error: AgentLoop is not registered with UIController.")
            return

        user_text = (task_prompt or "").strip()

        if self.is_task_running():
            # If user submitted a text prompt while task is running and no attachments are staged,
            # seamlessly route to Intercom instead of blocking!
            if user_text and not pending:
                logger.info("Worker is busy; routing prompt to Intercom.")
                self.submit_intercom_message(user_text)
                return

            logger.info("Prompt waiting: this chat or the local model is already working.")
            active = self._active_task_prompt or "the current prompt"
            stopping = bool(
                self._agent_loop is not None
                and hasattr(self._agent_loop, "is_stop_requested")
                and self._agent_loop.is_stop_requested()
            )
            if stopping:
                self.pill.set_status("executing", "Stopping the current task...")
                self.signal_chat_error.emit("Stopping the current task. You can send a new one in a moment.")
            elif self._parallel_actions():
                self.pill.set_status("executing", "This conversation is already working...")
                self.signal_chat_error.emit(
                    "This conversation is already working on a prompt. "
                    "Stop it, or open another conversation to run a second one."
                )
            else:
                self.pill.set_status("executing", "Local model is working...")
                self.signal_chat_error.emit(
                    f"The local model is still working on: \"{active}\". "
                    "Wait for it, stop it, or switch the provider to a cloud API "
                    "to run another conversation at the same time."
                )
            return

        if self.kill_switch.is_triggered():
            self.signal_chat_error.emit(
                "Kill switch is active. Reset it from the pill menu before starting a new task."
            )
            self.pill.set_status("killed", "Reset kill switch to continue")
            return

        user_text = (task_prompt or "").strip()
        records: List[Dict[str, Any]] = []
        if pending:
            try:
                records = save_chat_attachments(
                    self._shared_files(),
                    pending,
                    self._conversation_id(),
                )
            except Exception as exc:
                logger.warning("Desktop attachment save failed: %s", exc)
                self.pill.set_attach_notice(str(exc))
                self.signal_chat_error.emit(f"Could not attach files: {exc}")
                return

        if records:
            base_prompt = attachment_prompt(user_text, records)
            if any(not is_image_record(rec) for rec in records):
                base_prompt += "\n\nRead the attached files from the paths above before you answer."
        else:
            base_prompt = user_text
        if not base_prompt:
            return

        image_records = [rec for rec in records if is_image_record(rec)]
        status_line = user_text or "Attached files"
        self.pill.clear_prompt()
        self.pill.clear_attachments(delete_staged=False)
        self.pill.set_attach_notice("")
        if image_records:
            self.pill.set_status("perceiving", "Looking at attached photos...")
        else:
            self.pill.set_status("thinking", f"Task: {status_line[:120]}")
            self.signal_chat_user_message.emit(base_prompt)
        self.signal_task_running.emit(True)
        self._active_task_prompt = status_line

        def worker():
            prompt = base_prompt
            image_parts: List[Dict[str, Any]] = []
            try:
                if image_records:
                    try:
                        # Native multimodal when the router sends chat straight
                        # to Meta/Chutes; otherwise this falls back to a
                        # vision-notes description appended to the prompt.
                        prompt, image_parts = resolve_attachment_turn(
                            getattr(self._agent_loop, "router", None),
                            records,
                            user_text,
                        )
                    except Exception as exc:
                        logger.warning("Attached image viewing failed: %s", exc)
                        notes = f"Vision notes: could not view the attached photos ({exc})."
                        prompt = attachment_prompt(user_text, records, notes)
                        if any(not is_image_record(rec) for rec in records):
                            prompt += "\n\nRead the attached files from the paths above before you answer."
                    self.signal_chat_user_message.emit(prompt)
                    self.pill.signal_set_status.emit("thinking", f"Task: {status_line[:120]}")
                res = self._agent_loop.run_task(
                    prompt,
                    conversation_id=conversation_id or None,
                    image_parts=image_parts or None,
                )
                summary = res.get("summary", "")
                if res.get("busy"):
                    self.pill.signal_set_status.emit("idle", summary)
                    self.signal_chat_error.emit(summary or "That prompt did not start.")
                    return
                if res.get("stopped"):
                    self.pill.signal_set_status.emit("idle", "Task stopped by user")
                elif res.get("success"):
                    self.pill.signal_set_status.emit("idle", f"Done: {summary}")
                    if summary:
                        self.signal_chat_assistant_message.emit(summary)
                else:
                    # Leave the reasoning and action bubbles already on screen.
                    # The long attempt record stays in conversation memory for the next turn.
                    self.pill.signal_set_status.emit("error", f"Ended: {summary}")
                    self.signal_chat_error.emit(summary or "Task ended unsuccessfully.")
            except Exception as e:
                logger.error("Task execution error: %s", e)
                self.pill.signal_set_status.emit("error", str(e))
                self.signal_chat_error.emit(f"Execution Error: {e}")
            finally:
                if self._active_task_prompt == status_line:
                    self._active_task_prompt = None
                self._agent_threads.pop(thread_key, None)
                self._unblock_confirmation(wait=False)
                self.signal_task_running.emit(self.is_task_running())

        conversation_id = self._conversation_id()
        thread_key = conversation_id or "desktop"
        self._agent_threads[thread_key] = threading.Thread(
            target=worker,
            daemon=True,
            name=f"EidosTask-{thread_key[:8]}",
        )
        self._agent_threads[thread_key].start()

    @pyqtSlot()
    def stop_active_task(self):
        """Stop the open conversation's task. Cloud mode leaves speech playing."""
        logger.info("Stopping active agent task requested by user.")
        if (
            not self._parallel_actions()
            and self._agent_loop is not None
            and hasattr(self._agent_loop, "voice")
            and self._agent_loop.voice
        ):
            try:
                self._agent_loop.voice.stop_speaking()
            except Exception:
                pass

        self._unblock_confirmation(wait=False)

        if self._agent_loop is not None and hasattr(self._agent_loop, "cancel_task"):
            # Local mode has one task. Stop that task even if the open chat changed.
            target = self._conversation_id() or None if self._parallel_actions() else None
            self._agent_loop.cancel_task(target)

        # Free the pill immediately: the worker may still be unwinding (or
        # detached if its call cannot be interrupted), but Stop must not
        # leave the button active until the thread happens to exit.
        self.pill.set_task_running(False)
        self.pill.set_status("idle", "Task stopped.")
        self.signal_chat_assistant_message.emit("⏹ *Task stopped by user.*")

    @pyqtSlot(str)
    def replay_tts(self, text: str):
        """Replay speech (TTS) for a chat message, interrupting any active playback."""
        clean_text = (text or "").strip()
        if not clean_text:
            return
        if self._agent_loop is None or not hasattr(self._agent_loop, "voice") or not self._agent_loop.voice:
            self.pill.set_status("error", "Voice subsystem not available.")
            return
        free = getattr(self._agent_loop, "local_machine_is_free", None)
        if callable(free) and not free():
            self.pill.set_status("idle", "Speech waits until the local model is free.")
            return

        voice = self._agent_loop.voice

        tts_provider = getattr(voice, "tts_provider", None) or getattr(voice, "tts", None)
        if not tts_provider or getattr(tts_provider, "is_available", True) is False:
            self.pill.set_status("error", "TTS provider is not available.")
            return

        self.pill.set_status("executing", "Speaking response...")
        try:
            success = False
            if hasattr(voice, "speak_response"):
                success = voice.speak_response(clean_text, interrupt=False)
            else:
                success = voice.speak(clean_text, blocking=False, interrupt=False)
            if not success:
                logger.warning("Voice replay produced no speech clips.")
                self.pill.set_status("idle", "No speech to replay")
        except Exception as e:
            logger.error("Failed to replay TTS: %s", e)
            self.pill.set_status("error", f"TTS error: {e}")

    @pyqtSlot(str, str)
    def _on_message_edited(self, message_id: str, new_text: str):
        """Handle persistence update when a past message is edited."""
        if not message_id or not self._agent_loop:
            return
        store = getattr(self._agent_loop, "conversation_store", None)
        if store:
            try:
                store.update_message(message_id, new_text)
                active_id = getattr(self._agent_loop, "active_conversation_id", None)
                if active_id:
                    store.delete_messages_after(active_id, message_id, inclusive=False)
            except Exception as e:
                logger.warning("Failed to update edited message in store: %s", e)

    @pyqtSlot(str, str, str)
    def _on_chat_intercom_message(self, role: str, text: str, message_id: str):
        """Append an intercom message onto the main UI thread."""
        self.pill.add_intercom_message(role, text, message_id=message_id or None)

    def submit_intercom_message(self, prompt: str):
        """Send an out-of-band message to Intercom on a background worker thread."""
        cleaned = (prompt or "").strip()
        if not cleaned:
            return

        if not self._intercom_session and self._agent_loop:
            from eidos.voice.intercom import IntercomSession
            self._intercom_session = IntercomSession(
                model_client=self._agent_loop.model,
                conversation_store=self._agent_loop.conversation_store,
                telemetry=getattr(self._agent_loop, "telemetry", None),
                steering_callback=self._agent_loop.steer_task,
            )

        if not self._intercom_session:
            self.signal_chat_error.emit("Intercom is not available.")
            return

        cid = self._conversation_id()
        # Immediately show user message in Intercom drawer
        self.pill.add_intercom_message("user", cleaned)
        if self._remote_gw and hasattr(self._remote_gw, "broadcast_event"):
            try:
                import time as _time
                import uuid as _uuid
                self._remote_gw.broadcast_event(
                    "intercom_message",
                    {
                        "conversation_id": cid,
                        "message": {
                            "id": f"desktop-ic-user-{_uuid.uuid4().hex[:8]}",
                            "role": "user",
                            "content": cleaned,
                            "thread": "intercom",
                            "conversation_id": cid,
                            "timestamp": int(_time.time() * 1000),
                        },
                    },
                )
            except Exception:
                pass

        def worker():
            try:
                reply = self._intercom_session.send_message(cleaned, conversation_id=cid)
                if reply:
                    self.signal_chat_intercom_message.emit("assistant", reply, "")
                    if self._remote_gw and hasattr(self._remote_gw, "broadcast_event"):
                        try:
                            import time as _time
                            import uuid as _uuid
                            self._remote_gw.broadcast_event(
                                "intercom_message",
                                {
                                    "conversation_id": cid,
                                    "message": {
                                        "id": f"desktop-ic-asst-{_uuid.uuid4().hex[:8]}",
                                        "role": "assistant",
                                        "content": reply,
                                        "thread": "intercom",
                                        "conversation_id": cid,
                                        "timestamp": int(_time.time() * 1000),
                                    },
                                },
                            )
                        except Exception:
                            pass
                    # Speak aloud via SpeechStreamer (queues behind active TTS/STT automatically)
                    if (
                        self._agent_loop
                        and hasattr(self._agent_loop, "voice")
                        and self._agent_loop.voice
                        and self.pill._auto_speak
                    ):
                        try:
                            self._agent_loop.voice.speak_response(reply)
                        except Exception:
                            pass
            except Exception as exc:
                logger.error("Intercom dialogue error: %s", exc)
                self.signal_chat_error.emit(f"Intercom error: {exc}")

        threading.Thread(target=worker, name="eidos-intercom-turn", daemon=True).start()

    def promote_intercom_message(self, message_id: str):
        """Promote an Intercom discussion item into the main task workflow."""
        if not self._agent_loop or not self._agent_loop.conversation_store:
            return
        cid = self._conversation_id()
        success = self._agent_loop.conversation_store.promote_intercom_message(message_id, cid)
        if success:
            logger.info("Promoted intercom message %s to main thread", message_id)
            msgs = self._agent_loop.conversation_store.get_messages(cid, thread="all")
            title = getattr(self.pill, "current_conversation_title", "") or "Chat"
            self.signal_sync_conversation.emit(cid, title, msgs)
