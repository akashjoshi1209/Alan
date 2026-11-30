"""Regression tests for Alan's one-shot logon startup and manual launch.

Alan must start once when the user signs in. Closing him leaves him closed
until the next sign-in, a manual Start Menu shortcut, or a fresh spoken
"Alan, wake up" to the independent wake listener.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
WINDOW = ROOT / "src" / "alan" / "desktop" / "window_neon.py"
SETTINGS = ROOT / "config" / "settings.toml"


def test_installer_starts_the_real_launcher_once_at_logon() -> None:
    installer = (SCRIPTS / "install-alan-autostart.ps1").read_text(encoding="utf-8")

    assert "'alan-desktop.ps1'" in installer
    assert "-File \"{0}\"" in installer
    assert "New-ScheduledTaskTrigger -AtLogOn" in installer
    assert "Alan Desktop (Logon)" in installer
    assert "alan-always-on.ps1" not in installer
    assert "ALAN_ALWAYS_ON" not in installer


def test_installer_starts_the_wake_listener_at_logon() -> None:
    installer = (SCRIPTS / "install-alan-autostart.ps1").read_text(encoding="utf-8")

    assert "run_wake_listener.py" in installer
    assert "pythonw.exe" in installer
    assert "Alan Wake Listener (logon).vbs" in installer


def test_installer_has_no_watchdog_restart_loop() -> None:
    installer = (SCRIPTS / "install-alan-autostart.ps1").read_text(encoding="utf-8")

    assert "while ($true)" not in installer
    assert "RestartCount" not in installer
    assert "RestartInterval" not in installer
    assert "door-watch/status" not in installer
    assert "Test-DoorWatchHealth" not in installer


def test_installer_removes_the_legacy_watchdog_startup_entry() -> None:
    installer = (SCRIPTS / "install-alan-autostart.ps1").read_text(encoding="utf-8")

    assert "Alan Always On.vbs" in installer
    assert "Remove-Item -LiteralPath $legacyVbs" in installer
    assert "Alan Desktop (logon).vbs" in installer


def test_installer_creates_a_manual_start_menu_shortcut() -> None:
    installer = (SCRIPTS / "install-alan-autostart.ps1").read_text(encoding="utf-8")

    assert "Alan Desktop.lnk" in installer
    assert "CreateShortcut" in installer
    assert "GetFolderPath('Programs')" in installer


def test_installer_does_not_install_two_logon_launchers() -> None:
    installer = (SCRIPTS / "install-alan-autostart.ps1").read_text(encoding="utf-8")

    # The Startup VBS is a fallback only when task registration lacks elevation.
    assert "Remove-Item -LiteralPath $logonVbs" in installer
    assert installer.index("catch {") < installer.index("Set-Content -LiteralPath $logonVbs")


def test_watchdog_script_is_gone() -> None:
    assert not (SCRIPTS / "alan-always-on.ps1").exists()


def test_window_still_supports_an_explicit_always_on_override() -> None:
    window = WINDOW.read_text(encoding="utf-8")

    assert "ALAN_ALWAYS_ON" in window
    assert "self.hide()" in window
    assert "quit_act.triggered.connect(self.quit_from_tray)" in window
    assert "def quit_from_tray" in window
    assert "self._quit_from_tray = True" in window


def test_default_door_watch_settings_remain_enabled() -> None:
    settings = SETTINGS.read_text(encoding="utf-8")

    assert "[door_watch]" in settings
    assert "enabled = true" in settings
    assert "vlm_retries = 1" in settings
    assert "buffer_seconds = 5.0" in settings
    assert "direction_cooldown_seconds = 2.0" in settings
