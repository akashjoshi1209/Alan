"""Main window for Alan Desktop."""
from __future__ import annotations

import subprocess
from pathlib import Path
import os

from PySide6.QtCore import QThread, Signal, Slot
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QMainWindow

from alan.assistant import Alan
from alan.config import HOME, load_settings
from alan.speech_output import SpeechOutput
from alan.audio_engine import AudioEngine, PLAYBACK_SAMPLE_RATE, SessionMode
from alan.audio_coordinator import AudioCoordinator
from alan.tools.music import MusicTools
from .bridge import AlanBridge
from .confirmer import ThreadSafeConfirmer
from .credentials import configure_provider_from_message, provider_setup_requested
from alan.interfaces.types import MemoryItem, MemoryLevel, MemoryType
from .terminal import TerminalWidget
import alan.voice as voice_mod


class VoiceCaptureWorker(QThread):
    """Worker thread for single-utterance voice capture.

    Runs ``voice.listen_via_engine()`` off the Qt UI thread so microphone
    capture never blocks the desktop.  Emits the transcript on completion
    (or empty string on failure/cancellation).
    """

    transcript_ready = Signal(str)
    error_occurred = Signal(str)

    def __init__(self, settings, engine) -> None:
        super().__init__()
        self._settings = settings
        self._engine = engine
        self._cancelled = False

    def run(self) -> None:
        try:
            transcript = voice_mod.listen_via_engine(
                self._settings, self._engine,
            )
            if self._cancelled:
                return
            self.transcript_ready.emit(transcript or "")
        except Exception as exc:  # noqa: BLE001
            self.error_occurred.emit(str(exc))

    def cancel(self) -> None:
        self._cancelled = True


class AlanDesktopWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Alan")
        self.setMinimumSize(960, 640)
        self.resize(1648, 928)

        # Set icon
        icon_path = Path(__file__).parent / "resources" / "alan.ico"
        if not icon_path.exists():
            icon_path = Path(__file__).parent / "resources" / "alan.png"
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        # Terminal widget
        self.terminal = TerminalWidget()
        self.setCentralWidget(self.terminal)
        self.terminal.command_entered.connect(self.handle_command)
        self.terminal.new_chat_requested.connect(self.start_new_chat)
        self.terminal.provider_keys_saved.connect(self.reload_provider)
        # Voice capture: mic button and transcript delivery.
        self.terminal.composer.mic_requested.connect(self._on_mic_requested)
        self.terminal.composer.mic_cancelled.connect(self._on_mic_cancelled)
        self.terminal.composer.transcript_received.connect(self._on_transcript_received)
        # Make Memory button show conversations/sessions
        try:
            if hasattr(self.terminal, 'nav_buttons'):
                if 'Memory' in self.terminal.nav_buttons:
                    btn = self.terminal.nav_buttons['Memory']
                    try:
                        btn.clicked.disconnect()
                    except Exception:
                        pass
                    btn.clicked.connect(lambda _c=False: self.show_all_conversations())
                if 'VibeCoder' in self.terminal.nav_buttons:
                    btn = self.terminal.nav_buttons['VibeCoder']
                    try:
                        btn.clicked.disconnect()
                    except Exception:
                        pass
                    btn.clicked.connect(lambda _c=False: self.show_vibecoder())
        except Exception:
            pass

        # Initialize Alan
        self.alan = None
        self.bridge = None
        self.voice_on = False
        self.voice_settings = None
        self._active_bubble = None
        # Voice capture worker (single-utterance push-to-talk).
        self._voice_worker = None
        self._voice_cancelled = False
        # Audio sidecar lifecycle (owned by this window).
        self._audio_proc = None
        self._audio_job = None
        self._audio_log = None
        self._audio_engine = None
        self._audio_coordinator = None
        # Project tracking
        self.current_project = None
        self.current_project_path = None

        # Speech output for spoken responses (wired to audio engine + coordinator).
        self.speech_output = SpeechOutput(
            load_settings().voice,
            coordinator=self._audio_coordinator,
            engine=self._audio_engine,
        )
        self._tts_proc = None

        self.init_alan()
        if self.alan:
            self.terminal.alan = self.alan
            self.terminal.model_panel.refresh()
            # Initialize audio engine + coordinator for voice capture / TTS playback.
            try:
                self._audio_coordinator = AudioCoordinator()
                self._audio_engine = AudioEngine(
                    coordinator=self._audio_coordinator,
                    playback_sample_rate=PLAYBACK_SAMPLE_RATE,
                )
                self._audio_engine.start(SessionMode.EXCLUSIVE)
            except Exception as exc:
                print(f"[audio] engine init failed: {exc}")
                self._audio_engine = None
                self._audio_coordinator = None
            # Wire the engine/coordinator into SpeechOutput (created earlier with None).
            self.speech_output._engine = self._audio_engine
            self.speech_output._coordinator = self._audio_coordinator
            # Enable mic button only when voice input is configured and reachable.
            ok, _note = self._voice_ready()
            self.terminal.composer.set_mic_available(ok)
        self._start_tts_sidecar()
        self._start_audio_sidecar()

        # Start scheduler and telegram like in chat
        if self.alan:
            try:
                self.alan.start_scheduler()
            except:
                pass
            try:
                self.alan.start_telegram()
            except:
                pass

    def init_alan(self):
        try:
            # Chat runs in an AlanWorker QThread, so the confirmer marshals the
            # permission dialog to this Qt main thread (see ThreadSafeConfirmer).
            confirm_proxy = ThreadSafeConfirmer(self)
            self.alan = Alan(confirmer=confirm_proxy.confirm)
            self.bridge = AlanBridge(self.alan)
            self.print_welcome()
        except Exception as e:
            self.terminal.append_text(f"[ERROR] Failed to initialize Alan: {e}\n")
            self.terminal.append_text("Make sure you have a configured provider.\n")

    def print_welcome(self):
        self.terminal.focus_input()

    def _start_tts_sidecar(self):
        """Start the TTS sidecar so Alan can speak his replies aloud."""
        script = HOME / "scripts" / "tts-serve.ps1"
        if not script.is_file():
            print("[TTS] sidecar script not found:", script)
            return
        exe = HOME / "env" / "tts" / "python" / "python.exe"
        if not exe.is_file():
            print("[TTS] python interpreter not found:", exe)
            return
        try:
            self._tts_proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", str(script)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            print(f"[TTS] sidecar started (pid={self._tts_proc.pid})")
        except Exception as exc:
            print(f"[TTS] failed to start sidecar: {exc}")
            self._tts_proc = None

    def _stop_tts_sidecar(self):
        """Stop the TTS sidecar started by _start_tts_sidecar."""
        proc = self._tts_proc
        if proc is None:
            return
        try:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except Exception:
                proc.kill()
        except Exception:
            pass
        self._tts_proc = None
        print("[TTS] sidecar stopped")

    def _start_audio_sidecar(self) -> bool:
        """Start the dedicated Audio I/O sidecar so Alan can own physical audio devices.

        The sidecar runs under env\\audio\\python and owns the microphone and
        speaker via PyAudio.  It serves a loopback WebSocket on port 8183 for
        control and PCM transport from the main process.  Mirrors
        _start_tts_sidecar.  Returns True when the sidecar was started (or is
        already up).
        """
        script = HOME / "scripts" / "audio-serve.ps1"
        if not script.is_file():
            print("[audio] sidecar script not found:", script)
            return False
        exe = HOME / "env" / "audio" / "python" / "python.exe"
        if not exe.is_file():
            print("[audio] python interpreter not found:", exe)
            return False

        if self._audio_proc is not None:
            print("[audio] sidecar already running (pid=%s)" % self._audio_proc.pid)
            return True

        import ctypes
        import struct
        from datetime import datetime

        job = None
        try:
            kernel32 = ctypes.windll.kernel32
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

            job = kernel32.CreateJobObjectW(None, None)
            if job:
                buf = ctypes.create_string_buffer(48)
                ctypes.memmove(
                    ctypes.addressof(buf) + 16,
                    struct.pack("<I", JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE),
                    4,
                )
                kernel32.SetInformationJobObject(job, 6, buf, ctypes.sizeof(buf))

            creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)

            log_path = HOME / "data" / "logs" / "audio-sidecar.log"
            log_handle = None
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_handle = open(log_path, "a", encoding="utf-8", buffering=1)
                stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                log_handle.write(f"{stamp} sidecar start\n")
                log_handle.flush()
            except Exception:
                if log_handle is not None:
                    try:
                        log_handle.close()
                    except Exception:
                        pass
                log_handle = None
            self._audio_log = log_handle
            log_target = log_handle if log_handle is not None else subprocess.DEVNULL

            self._audio_proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", str(script)],
                stdout=log_target,
                stderr=log_target,
                stdin=subprocess.DEVNULL,
                creationflags=creation_flags,
            )
            if job:
                kernel32.AssignProcessToJobObject(job, self._audio_proc.pid)
                self._audio_job = job

            print(
                "[audio] sidecar started (pid=%s, job=%s)"
                % (self._audio_proc.pid, bool(job)),
            )
            return True
        except Exception as exc:
            print("[audio] failed to start sidecar: %s" % exc)
            self._audio_proc = None
            self._audio_job = None
            if self._audio_log is not None:
                try:
                    self._audio_log.close()
                except Exception:
                    pass
                self._audio_log = None
            if job is not None:
                try:
                    ctypes.windll.kernel32.CloseHandle(job)
                except Exception:
                    pass
            return False

    def _stop_audio_sidecar(self):
        """Stop the audio sidecar started by _start_audio_sidecar. Idempotent."""
        job = getattr(self, "_audio_job", None)

        if job is not None:
            try:
                import ctypes

                ctypes.windll.kernel32.CloseHandle(job)
            except Exception:
                pass
            self._audio_job = None

        proc = self._audio_proc
        if proc is None:
            return

        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    proc.kill()
        except Exception:
            pass
        self._audio_proc = None
        if self._audio_log is not None:
            try:
                self._audio_log.close()
            except Exception:
                pass
            self._audio_log = None
        print("[audio] sidecar stopped")

    # -- voice capture -------------------------------------------------------

    def _voice_ready(self) -> tuple[bool, str]:
        """Check whether voice input is configured and the Whisper sidecar is reachable."""
        settings = load_settings().voice
        self.voice_settings = settings
        if not settings.enabled:
            return False, "voice input is disabled (set [voice] enabled = true in settings.toml)"
        ok, note = voice_mod.ready(settings)
        if not ok:
            return False, f"Whisper sidecar not ready: {note}"
        return True, note

    def _on_mic_requested(self) -> None:
        """User clicked the mic button: start single-utterance capture."""
        if self._voice_worker is not None and self._voice_worker.isRunning():
            # Already capturing; ignore repeated clicks.
            return
        ok, note = self._voice_ready()
        if not ok:
            self.terminal.composer.set_mic_error()
            self.terminal.append_text(f"[red]Voice unavailable: {note}[/red]\n")
            return
        self._voice_cancelled = False
        self._voice_worker = VoiceCaptureWorker(self.voice_settings, self._audio_engine)
        self._voice_worker.transcript_ready.connect(self._on_transcript_received)
        self._voice_worker.error_occurred.connect(self._on_voice_error)
        self._voice_worker.finished.connect(self._on_voice_worker_finished)
        self._voice_worker.start()

    def _on_mic_cancelled(self) -> None:
        """User clicked the mic button while listening: cancel capture."""
        self._voice_cancelled = True
        if self._voice_worker is not None:
            self._voice_worker.cancel()
        self.terminal.composer._set_mic_state("idle")
        self.terminal.append_text("[dim]voice capture cancelled[/dim]\n")

    def _on_transcript_received(self, transcript: str) -> None:
        """Whisper returned a transcript: deliver it to the composer input."""
        self.terminal.composer.set_transcript(transcript)
        if transcript.strip():
            self.terminal.append_text(f"[dim]heard: {transcript}[/dim]\n")
        else:
            self.terminal.append_text("[dim]heard nothing[/dim]\n")

    def _on_voice_error(self, error: str) -> None:
        """Voice capture failed: report and reset UI."""
        self.terminal.composer.set_mic_error()
        self.terminal.append_text(f"[red]voice capture failed: {error}[/red]\n")

    def _on_voice_worker_finished(self) -> None:
        """Capture worker thread finished: clear reference."""
        self._voice_worker = None

    # -- /voicemode command --------------------------------------------------

    def handle_command(self, user_input: str):
        user = user_input.strip()
        credential_result = configure_provider_from_message(user)
        if credential_result is not None:
            self.terminal.append_message("[Credential withheld]", user=True)
            self.terminal.append_message(
                credential_result["reply"],
                user=False,
            )
            if credential_result.get("configured"):
                self.reload_provider()
            self.terminal.set_enabled(True)
            return
        if provider_setup_requested(user):
            self.terminal.append_message(user, user=True)
            self.terminal.append_message(
                "Send the supported provider name and API key together in one message. Alan will save it locally without sending it to the model.",
                user=False,
            )
            self.terminal.set_enabled(True)
            return

        if not self.alan:
            self.terminal.append_text("[ERROR] Alan not initialized\n")
            self.terminal.set_enabled(True)
            return
        if not user:
            self.terminal.set_enabled(True)
            return

        if user in ("/exit", "/quit", ":q"):
            self.close()
            return
        if user == "/help":
            self.print_help()
            self.terminal.set_enabled(True)
            return
        if user in ("/reset", "/new"):
            self.start_new_chat()
            self.terminal.set_enabled(True)
            return
        if user == "/provider":
            self.terminal.append_text(f"{self.alan.provider.describe()}\n\n")
            self.terminal.set_enabled(True)
            return
        if user == "/sessions":
            self.show_all_conversations()
            self.terminal.set_enabled(True)
            return
        if user == "/save":
            try:
                if self.alan:
                    path = self.alan.save_session()
                    self.terminal.append_text(f"[green]Session saved:[/green] {path}\n")
                else:
                    self.terminal.append_text("[ERROR] Alan not initialized\n")
            except Exception as e:
                self.terminal.append_text(f"[red]Failed to save session: {e}[/red]\n")
            self.terminal.set_enabled(True)
            return
        if user.startswith("/load "):
            name = user[len("/load "):].strip()
            try:
                if self.alan:
                    self.alan.load_session(name)
                    self.terminal.append_text(f"[green]Loaded session:[/green] {name}\n")
                    self.terminal.clear()
                    # Replay history if possible
                else:
                    self.terminal.append_text("[ERROR] Alan not initialized\n")
            except Exception as e:
                self.terminal.append_text(f"[red]Failed to load session: {e}[/red]\n")
            self.terminal.set_enabled(True)
            return

        # Memory commands
        if user == "/memory":
            self.show_all_conversations()
            self.terminal.set_enabled(True)
            return
        if user.startswith("/remember "):
            text = user[len("/remember "):].strip()
            self.handle_remember_command(text)
            self.terminal.set_enabled(True)
            return
        if user.startswith("/recall "):
            text = user[len("/recall "):].strip()
            self.handle_recall_command(text)
            self.terminal.set_enabled(True)
            return
        if user == "/forget":
            self.handle_forget_command()
            self.terminal.set_enabled(True)
            return

        # Music commands
        if user == "/music" or user.startswith("/music "):
            self.handle_music_command(user)
            self.terminal.set_enabled(True)
            return

        # Config commands
        if user == "/config" or user == "/config show" or user == "/config edit" or user == "/config env":
            self.handle_config_command(user)
            self.terminal.set_enabled(True)
            return

        # VibeCoder / project commands
        if user.startswith("/vibe"):
            self.handle_vibe_command(user)
            self.terminal.set_enabled(True)
            return
        if user.startswith("/project"):
            self.handle_project_command(user)
            self.terminal.set_enabled(True)
            return

        # Voice mode
        if user == "/voicemode":
            self._on_mic_requested()
            self.terminal.set_enabled(True)
            return

        # Activity/schedule
        if user == "/activity" or user == "/schedule":
            try:
                self.alan.start_scheduler()
                self.terminal.append_text(self.alan.activity() + "\n\n")
            except Exception as e:
                self.terminal.append_text(f"[ERROR] {e}\n\n")
            self.terminal.set_enabled(True)
            return

        # For now, handle as regular chat
        self.process_chat(user)

    def handle_music_command(self, user: str) -> None:
        """Handle /music and /music <subcommand> commands."""
        music = getattr(getattr(self.alan, "runtime", None), "orchestrator", None)
        music = getattr(music, "music_tools", None) if music is not None else None
        if music is None:
            self.terminal.append_text("[yellow]music is disabled in config/settings.toml[/yellow]\n")
            return

        rest = user[len("/music"):].strip() if user.startswith("/music") else user[len("/music "):].strip()

        if not rest:
            try:
                status = music._do_status()
                self.terminal.append_text(status + "\n")
            except Exception as exc:
                self.terminal.append_text(f"[red]music status failed: {exc}[/red]\n")
            self.terminal.set_enabled(True)
            return

        if rest == "status":
            try:
                status = music._do_status()
                self.terminal.append_text(status + "\n")
            except Exception as exc:
                self.terminal.append_text(f"[red]music status failed: {exc}[/red]\n")
            self.terminal.set_enabled(True)
            return

        if rest.startswith("taste"):
            arg = rest[len("taste"):].strip()
            try:
                if arg:
                    self.terminal.append_text(music._do_taste(answer=arg) + "\n")
                else:
                    self.terminal.append_text(music._do_taste() + "\n")
            except Exception as exc:
                self.terminal.append_text(f"[red]music taste failed: {exc}[/red]\n")
            self.terminal.set_enabled(True)
            return

        if rest.startswith("discover"):
            query = rest[len("discover"):].strip()
            try:
                self.terminal.append_text(music._do_discover(query=query) + "\n")
            except Exception as exc:
                self.terminal.append_text(f"[red]music discover failed: {exc}[/red]\n")
            self.terminal.set_enabled(True)
            return

        if rest.startswith("rate "):
            parts = rest[len("rate "):].strip().rsplit(" ", 1)
            if len(parts) != 2:
                self.terminal.append_text("[yellow]usage: /music rate ITEM N[/yellow]\n")
            else:
                item, rating = parts
                try:
                    self.terminal.append_text(music._do_rate(item=item, rating=int(rating)) + "\n")
                except Exception as exc:
                    self.terminal.append_text(f"[red]music rate failed: {exc}[/red]\n")
            self.terminal.set_enabled(True)
            return

        if rest.startswith("feedback "):
            text = rest[len("feedback "):].strip()
            try:
                self.terminal.append_text(music._do_feedback(feedback=text) + "\n")
            except Exception as exc:
                self.terminal.append_text(f"[red]music feedback failed: {exc}[/red]\n")
            self.terminal.set_enabled(True)
            return

        if rest.startswith("play"):
            query = rest[len("play"):].strip()
            try:
                result = music._do_play(query=query)
                # Format result for display
                if isinstance(result, dict):
                    track = result.get("track", "")
                    service = result.get("service", "")
                    url = result.get("url", "")
                    playing = result.get("playing", False)
                    launch = result.get("launch", {})
                    follow_up = result.get("follow_up", "")
                    parts = [f"Playing on {service}"] if playing else []
                    if track:
                        parts.append(f"Track: {track}")
                    if url:
                        parts.append(f"URL: {url}")
                    if follow_up:
                        parts.append(follow_up)
                    self.terminal.append_text("[green]" + " | ".join(parts) + "[/green]\n")
                else:
                    self.terminal.append_text("[green]" + str(result) + "[/green]\n")
            except Exception as exc:
                self.terminal.append_text(f"[red]music play failed: {exc}[/red]\n")
            self.terminal.set_enabled(True)
            return

        self.terminal.append_text(f"[yellow]unknown music subcommand: {rest}[/yellow]\n")
        self.terminal.set_enabled(True)

    def handle_config_command(self, user: str) -> None:
        """Handle /config and its subcommands."""
        rest = user[len("/config"):].strip()
        from alan.config import SETTINGS_FILE, ENV_FILE

        if not rest:
            self.terminal.append_text(f"[dim]settings: {SETTINGS_FILE}[/dim]\n")
            self.terminal.append_text(f"[dim]env:     {ENV_FILE}[/dim]\n")
            try:
                settings = load_settings()
                self.terminal.append_text(f"[dim]backend: {settings.llm.backend}[/dim]\n")
                self.terminal.append_text(f"[dim]memory:  {settings.memory.backend}[/dim]\n")
            except Exception as exc:
                self.terminal.append_text(f"[red]config load failed: {exc}[/red]\n")
            self.terminal.append_text("[dim]/config show | /config edit | /config env[/dim]\n")
            return

        if rest == "show":
            try:
                self.terminal.append_text(SETTINGS_FILE.read_text(encoding="utf-8"))
            except Exception as exc:
                self.terminal.append_text(f"[red]could not read settings: {exc}[/red]\n")
            return

        if rest == "env":
            try:
                self.terminal.append_text(ENV_FILE.read_text(encoding="utf-8"))
            except Exception as exc:
                self.terminal.append_text(f"[red]could not read env: {exc}[/red]\n")
            return

        if rest == "edit":
            editor = os.environ.get("EDITOR") or os.environ.get("VISUAL")
            if editor:
                try:
                    import subprocess
                    subprocess.run([editor, str(SETTINGS_FILE)], check=False)
                except Exception as exc:
                    self.terminal.append_text(f"[red]editor failed: {exc}[/red]\n")
            else:
                self.terminal.append_text(f"[dim]no $EDITOR set; edit manually: {SETTINGS_FILE}[/dim]\n")
            return

        self.terminal.append_text(f"[yellow]unknown config subcommand: {rest}[/yellow]\n")

    def reload_provider(self):
        if self.alan:
            try:
                self.alan.close()
            except Exception as exc:
                self.terminal.append_text(f"[ERROR] Could not close Alan before reload: {exc}\n")
        self.alan = None
        self.bridge = None
        self.init_alan()
        if not self.alan:
            return
        for start_service in (self.alan.start_scheduler, self.alan.start_telegram):
            try:
                start_service()
            except Exception as exc:
                self.terminal.append_text(f"[ERROR] Could not restart Alan services: {exc}\n")
        self.terminal.append_message("Provider settings applied.", user=False)

    def show_all_conversations(self) -> None:
        """Show all conversations/sessions from memory and saved sessions."""
        if not self.alan:
            self.terminal.append_text("[ERROR] Alan not initialized\n")
            self.terminal.set_enabled(True)
            return
        try:
            # Update page label
            if hasattr(self.terminal, '_select_page'):
                self.terminal._select_page("Memory")
            self.terminal.append_text("[bold]All Memories & Conversations[/bold]\n\n")
            # Show saved conversation sessions from data/sessions
            try:
                from alan import config
                session_dir = getattr(config, 'SESSION_DIR', None)
                if session_dir and session_dir.exists():
                    sessions = sorted(session_dir.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)
                    if sessions:
                        self.terminal.append_text("[cyan]Saved Sessions:[/cyan]\n")
                        for s in sessions[:15]:
                            self.terminal.append_text(f"  • {s.stem}\n")
                        self.terminal.append_text("\n")
            except Exception:
                pass
            # Show memory sessions with actual memories
            try:
                stats = self.alan.memory.stats()
                self.terminal.append_text(f"[cyan]Memory Store:[/cyan] {stats.get('total', 0)} items across {stats.get('sessions', 0)} session(s)\n\n")
                # Get all items
                try:
                    all_items = list(self.alan.memory.items()) if hasattr(self.alan.memory, 'items') else []
                except Exception:
                    all_items = []
                if not all_items:
                    session_data = self.alan.memory.recent(limit=300)
                    all_items = list(session_data)
                if all_items:
                    sessions_map: dict[str, list] = {}
                    for item in all_items:
                        sid = getattr(item, 'session_id', None) or "(current)"
                        sessions_map.setdefault(sid, []).append(item)
                    for sid, items in sessions_map.items():
                        self.terminal.append_text(f"  [bold]{sid}[/bold] ({len(items)} memories)\n")
                        for it in items[:10]:
                            content = str(getattr(it, 'content', ''))
                            preview = content[:120].replace('\n', ' ')
                            level = getattr(it, 'level', '')
                            self.terminal.append_text(f"    • [{level}] {preview}{'...' if len(content) > 120 else ''}\n")
                        if len(items) > 10:
                            self.terminal.append_text(f"    ... and {len(items)-10} more memories\n")
                        self.terminal.append_text("\n")
                else:
                    self.terminal.append_text("  [dim]No memories stored yet. Just chat - I'll remember preferences automatically.[/dim]\n")
            except Exception as e:
                self.terminal.append_text(f"  [dim]Memory: {e}[/dim]\n")
            self.terminal.append_text("\n[dim]/remember TEXT | /recall QUERY | /forget | /memory[/dim]\n")
        except Exception as e:
            self.terminal.append_text(f"[ERROR] Failed to load conversations: {e}\n")
        self.terminal.set_enabled(True)

    def show_vibecoder(self) -> None:
        """Show VibeCoder status and project options."""
        try:
            if hasattr(self.terminal, '_select_page'):
                self.terminal._select_page("VibeCoder")
            self.terminal.append_text("[bold]VibeCoder[/bold]\n\n")
            try:
                from alan.runtime import build_runtime
                from alan.config import load_settings
                settings = load_settings()
                rt = build_runtime(settings=settings)
                self.terminal.append_text(f"Launcher: {rt.vibecoder_note or settings.vibecoder.launcher or 'not found'}\n")
                if self.current_project:
                    self.terminal.append_text(f"Current Project: {self.current_project} ({self.current_project_path})\n")
                else:
                    self.terminal.append_text("Current Project: (none) - use /vibe new or /vibe use\n")
            except Exception as e:
                self.terminal.append_text(f"Status: {e}\n")
            self.terminal.append_text("\n[cyan]Quick Commands:[/cyan]\n")
            self.terminal.append_text("  /vibe new <name>      Create & switch to project\n")
            self.terminal.append_text("  /vibe use <path>      Switch to existing project\n")
            self.terminal.append_text("  /vibe delegate <task> Delegate coding task to VibeCoder\n")
            self.terminal.append_text("  /vibe inspect <file>  Inspect/read code\n")
            self.terminal.append_text("\n[dim]Conversations are scoped per project for easier recall.[/dim]\n")
        except Exception as e:
            self.terminal.append_text(f"[ERROR] {e}\n")
        self.terminal.set_enabled(True)

    def handle_memory_status(self) -> None:
        """Show memory status including active sessions."""
        if not self.alan:
            self.terminal.append_text("[ERROR] Alan not initialized\n")
            self.terminal.set_enabled(True)
            return
        try:
            from alan.interfaces.types import MemoryLevel
            stats = self.alan.memory.stats()
            self.terminal.append_text("[bold]Memory Status[/bold]\n")
            self.terminal.append_text(f"  Sessions: {stats.get('sessions', 0)}\n")
            self.terminal.append_text(f"  Total items: {stats.get('total', 0)}\n")
            self.terminal.append_text(f"  Embeddings: {'enabled' if stats.get('vectors') else 'disabled'}\n")
            self.terminal.append_text("\n")
            self.terminal.append_text("  Active sessions:\n")
            # List items per session
            from alan.memory.providers.local_store import LocalMemory
            # Get session info from the memory store
            session_data = self.alan.memory.recent(limit=100)
            sessions: dict[str, list] = {}
            for item in session_data:
                sid = item.session_id or "(current)"
                sessions.setdefault(sid, []).append(item)
            for sid, items in sessions.items():
                self.terminal.append_text(f"    {sid}: {len(items)} items\n")
            self.terminal.append_text("\n")
            self.terminal.append_text("  Use /remember to store, /recall to search, /forget to clear.\n")
        except Exception as e:
            self.terminal.append_text(f"[ERROR] Failed to load memory status: {e}\n")
        self.terminal.set_enabled(True)

    def handle_remember_command(self, text: str) -> None:
        """Store a memory item from a /remember command."""
        if not text:
            self.terminal.append_text("Usage: /remember TEXT\n")
            self.terminal.set_enabled(True)
            return
        if not self.alan:
            self.terminal.append_text("[ERROR] Alan not initialized\n")
            self.terminal.set_enabled(True)
            return
        try:
            item = self.alan.memory.remember(MemoryItem(
                content=text,
                level=MemoryLevel.L2_SESSION,
                type=MemoryType.EPISODE,
                source="user",
            ))
            self.terminal.append_text(
                f"[green]Memory stored:[/green] {text}\n"
                f"[dim]Session: {item.session_id}[/dim]\n"
            )
        except Exception as e:
            self.terminal.append_text(f"[red]Failed to store memory: {e}[/red]\n")
        self.terminal.set_enabled(True)

    def handle_recall_command(self, text: str) -> None:
        """Search and recall memory items."""
        if not text:
            self.terminal.append_text("Usage: /recall QUERY\n")
            self.terminal.set_enabled(True)
            return
        if not self.alan:
            self.terminal.append_text("[ERROR] Alan not initialized\n")
            self.terminal.set_enabled(True)
            return
        try:
            hits = self.alan.memory.search(text, top_k=10)
            if not hits:
                self.terminal.append_text("[dim]No memories found matching that query.[/dim]\n")
            else:
                self.terminal.append_text(f"[bold]Found {len(hits)} memories:[/bold]\n")
                for hit in hits[:10]:
                    label = f"{hit.level} - {hit.source}"
                    if hit.session_id:
                        label += f" [{hit.session_id}]"
                    self.terminal.append_text(f"  {hit.content[:100]}{'...' if len(hit.content) > 100 else ''} [/{label}]\n")
        except Exception as e:
            self.terminal.append_text(f"[red]Failed to search memory: {e}[/red]\n")
        self.terminal.set_enabled(True)

    def handle_forget_command(self) -> None:
        """Clear the current session's memory."""
        if not self.alan:
            self.terminal.append_text("[ERROR] Alan not initialized\n")
            self.terminal.set_enabled(True)
            return
        try:
            count = self.alan.memory.forget_session(self.alan.session_id or "current")
            self.terminal.append_text(
                f"[green]Cleared {count} items from current session.[/green]\n"
            )
        except Exception as e:
            self.terminal.append_text(f"[red]Failed to clear memory: {e}[/red]\n")
        self.terminal.set_enabled(True)

    def handle_project_command(self, user: str) -> None:
        """Handle /project commands for project-scoped conversations."""
        parts = user.strip().split(maxsplit=2)
        if len(parts) == 1 or parts[1] == "list":
            self.terminal.append_text("[bold]Projects[/bold]\n")
            if self.current_project:
                self.terminal.append_text(f"  Current: {self.current_project} ({self.current_project_path})\n")
            else:
                self.terminal.append_text("  Current: (none)\n")
            self.terminal.append_text("\n[dim]/project new <name> | /project use <path> | /project clear[/dim]\n")
            return
        if parts[1] == "new" and len(parts) == 3:
            name = parts[2].strip()
            try:
                from alan import config
                base = Path(getattr(config, 'DATA_DIR', Path('.'))) / 'projects' / name
                base.mkdir(parents=True, exist_ok=True)
                self.current_project = name
                self.current_project_path = str(base)
                # Create a new session for this project
                if self.alan:
                    try:
                        self.alan.session_id = f"project:{name}:{id(self.alan)}"
                    except Exception:
                        pass
                self.terminal.append_text(f"[green]Created and switched to project:[/green] {name}\n")
                self.terminal.append_text(f"[dim]Path: {base}\n")
                self.terminal.append_text(f"[dim]Conversations will be scoped to this project.[/dim]\n")
            except Exception as e:
                self.terminal.append_text(f"[red]Failed to create project: {e}[/red]\n")
            return
        if parts[1] == "use" and len(parts) == 3:
            path = parts[2].strip()
            try:
                p = Path(path).expanduser().resolve()
                p.mkdir(parents=True, exist_ok=True)
                self.current_project = p.name
                self.current_project_path = str(p)
                if self.alan:
                    try:
                        self.alan.session_id = f"project:{self.current_project}:{id(self.alan)}"
                    except Exception:
                        pass
                self.terminal.append_text(f"[green]Switched to project:[/green] {self.current_project}\n")
                self.terminal.append_text(f"[dim]Path: {p}\n")
            except Exception as e:
                self.terminal.append_text(f"[red]Failed to switch project: {e}[/red]\n")
            return
        if parts[1] == "clear":
            self.current_project = None
            self.current_project_path = None
            self.terminal.append_text("[green]Cleared project scope.[/green]\n")
            return
        self.terminal.append_text("[yellow]Usage: /project [list|new <name>|use <path>|clear][/yellow]\n")

    def handle_vibe_command(self, user: str) -> None:
        """Handle /vibe commands for VibeCoder integration."""
        parts = user.strip().split(maxsplit=2)
        if len(parts) == 1 or parts[1] == "status":
            self.show_vibecoder()
            return
        if parts[1] == "new" and len(parts) == 3:
            name = parts[2].strip()
            try:
                from alan import config
                base = Path(getattr(config, 'DATA_DIR', Path('.'))) / 'projects' / name
                base.mkdir(parents=True, exist_ok=True)
                self.current_project = name
                self.current_project_path = str(base)
                if self.alan:
                    try:
                        self.alan.session_id = f"project:{name}:{id(self.alan)}"
                    except Exception:
                        pass
                self.terminal.append_text(f"[green]Created project:[/green] {name}\n")
                self.terminal.append_text(f"[dim]Path: {base}\n")
                self.terminal.append_text(f"[dim]Ready for VibeCoder tasks.[/dim]\n")
            except Exception as e:
                self.terminal.append_text(f"[red]Failed: {e}[/red]\n")
            return
        if parts[1] == "use" and len(parts) == 3:
            path = parts[2].strip()
            try:
                p = Path(path).expanduser().resolve()
                p.mkdir(parents=True, exist_ok=True)
                self.current_project = p.name
                self.current_project_path = str(p)
                if self.alan:
                    try:
                        self.alan.session_id = f"project:{self.current_project}:{id(self.alan)}"
                    except Exception:
                        pass
                self.terminal.append_text(f"[green]Using project:[/green] {self.current_project} at {p}\n")
            except Exception as e:
                self.terminal.append_text(f"[red]Failed: {e}[/red]\n")
            return
        if parts[1] == "delegate" and len(parts) == 3:
            task = parts[2].strip()
            if not self.alan:
                self.terminal.append_text("[ERROR] Alan not initialized\n")
                return
            try:
                cwd = self.current_project_path or str(Path.cwd())
                self.terminal.append_text(f"[cyan]Delegating to VibeCoder in {cwd}[/cyan]\n")
                self.terminal.append_text("[dim]VibeCoder working in background - I'll notify when done. Returning to chat.[/dim]\n\n")
                self.terminal.set_enabled(True)
                self.terminal.focus_input()
                try:
                    import threading
                    def _run_vibe():
                        try:
                            result = self.alan.runtime.registry.invoke(
                                "vibecoder.delegate",
                                {"task": task, "cwd": cwd},
                                session_id=self.alan.session_id,
                            )
                            try:
                                if result.ok and result.output:
                                    out = result.output
                                    if isinstance(out, dict):
                                        report = out.get('report', str(out))
                                    else:
                                        report = str(out)
                                    self.terminal.append_text(f"\n[bold green][VIBECODER DONE][/bold green]\n{report}\n\n")
                                elif result.error:
                                    self.terminal.append_text(f"\n[bold red][VIBECODER ERROR][/bold red]\n{result.error}\n\n")
                                else:
                                    self.terminal.append_text(f"\n[bold green][VIBECODER DONE][/bold green]\n{result}\n\n")
                            except Exception as e:
                                self.terminal.append_text(f"\n[bold red][VIBECODER ERROR][/bold red]\n{e}\n\n")
                            try:
                                self.terminal.set_enabled(True)
                                self.terminal.focus_input()
                            except Exception:
                                pass
                        except Exception as e:
                            try:
                                self.terminal.append_text(f"\n[bold red][VIBECODER ERROR][/bold red]\n{e}\n\n")
                                self.terminal.set_enabled(True)
                                self.terminal.focus_input()
                            except Exception:
                                pass
                    threading.Thread(target=_run_vibe, daemon=True).start()
                    return
                except Exception as e:
                    self.terminal.append_text(f"[yellow]Falling back to chat: {e}[/yellow]")
                    self.process_chat(f"Using VibeCoder in {cwd}, please: {task}")
                    return
            except Exception as e:
                self.terminal.append_text(f"[red]Error: {e}[/red]\n")
            return
        if parts[1] == "inspect" and len(parts) == 3:
            target = parts[2].strip()
            if not self.alan:
                self.terminal.append_text("[ERROR] Alan not initialized\n")
                return
            try:
                cwd = self.current_project_path or str(Path.cwd())
                result = self.alan.runtime.registry.invoke(
                    "vibecoder.inspect",
                    {"target": target, "cwd": cwd},
                    session_id=self.alan.session_id,
                )
                if result.ok:
                    self.terminal.append_text(f"{result.output}\n")
                else:
                    self.terminal.append_text(f"[red]{result.error}\n[/red]\n")
            except Exception as e:
                self.terminal.append_text(f"[red]Error: {e}\n[/red]\n")
            return
        self.terminal.append_text("[yellow]Usage: /vibe [status|new <name>|use <path>|delegate <task>|inspect <path>][/yellow]\n")

    def reload_provider(self):
        if self.alan:
            try:
                self.alan.close()
            except Exception as exc:
                self.terminal.append_text(f"[ERROR] Could not close Alan before reload: {exc}\n")
        self.alan = None
        self.bridge = None
        self.init_alan()
        if not self.alan:
            return
        for start_service in (self.alan.start_scheduler, self.alan.start_telegram):
            try:
                start_service()
            except Exception as exc:
                self.terminal.append_text(f"[ERROR] Could not restart Alan services: {exc}\n")
        self.terminal.append_message("Provider settings applied.", user=False)

    @Slot()
    def start_new_chat(self):
        if self.alan:
            self.alan.reset()
        self.terminal.clear()
        self.terminal._select_page("Chat")
        self.terminal.set_enabled(True)
        self.terminal.focus_input()

    def print_help(self):
        help_text = """conversation
/help                show this screen
/reset, /new         clear the conversation
/save                write this session to data\\sessions
/sessions            list saved sessions
/load NAME           load a saved session
/provider            show the backend in use
/voicemode           speak your question, hear the answer
/exit                quit

projects & coding
/project             manage projects (scoped conversations)
/project new NAME    create new project
/project use PATH    switch to project directory
/vibe               VibeCoder status & commands
/vibe new NAME      create project for coding
/vibe delegate TASK delegate coding task to VibeCoder
/vibe inspect PATH  inspect code with VibeCoder

music
/music               show music status
/music status        show detailed music profile
/music taste         start or continue taste test
/music discover [q]  discover new music matching your taste
/music rate ITEM N   rate an item 1-5
/music feedback TEXT save feedback after music playback

always-on
/activity            tasks, approvals, recent runs
/approve ID          decide a pending approval
/reject ID           decide a pending approval
/telegram            phone bridge state
/phone status        phone autonomy state
/phone pause         pause new phone actions
/phone kill          stop active task until resume
/phone resume        clear pause/kill
/schedule            list scheduled tasks
/schedule add TEXT   schedule a task
/schedule cancel ID  cancel task
/schedule pause ID   pause task
/schedule resume ID  resume task
/schedule run ID     run task now

memory
/remember TEXT       store a memory
/recall QUERY        search memory
/memory              show all conversations
/forget              clear this session's memory

"""
        self.terminal.append_text(help_text + "\n")

    def process_chat(self, user):
        self.terminal.set_enabled(False)
        self.terminal.append_message(user, user=True)
        self._active_bubble = self.terminal.append_message("Thinking…")

        worker = self.bridge.stream(user)
        if not worker:
            self.terminal.append_text("[ERROR] Already busy\n\n")
            self._active_bubble = None
            self.terminal.set_enabled(True)
            return

        worker.token_received.connect(self.on_token)
        worker.finished.connect(self.on_finished)
        worker.error.connect(self.on_error)
        worker.start()

    @Slot(str)
    def on_token(self, token):
        if self._active_bubble is not None:
            if self._active_bubble.text() == "Thinking…":
                self._active_bubble.set_text(token)
            else:
                self._active_bubble.append(token)

    @Slot(str)
    def on_finished(self, reply):
        if self._active_bubble is not None:
            self._active_bubble.set_text(reply)
        self._active_bubble = None
        self.terminal.set_enabled(True)
        self.terminal.focus_input()
        # Update ModelPanel with actual responder metadata from this response.
        if self.alan is not None:
            meta = getattr(self.alan, "_last_response_meta", {})
            if meta:
                self.terminal.model_panel.set_actual_responder(
                    provider=meta.get("provider"),
                    model=meta.get("model_name"),
                    local=meta.get("local"),
                    fallback=meta.get("fallback", False),
                )
        # Speak the reply if non-empty; swallow speech failures gracefully
        if reply and self.speech_output:
            try:
                self.speech_output.speak(reply)
            except Exception:
                pass

    @Slot(str)
    def on_error(self, error):
        self._active_bubble = None
        self.terminal.append_text(f"[ERROR] {error}")
        self.terminal.set_enabled(True)
        self.terminal.focus_input()

    def closeEvent(self, event):
        self._stop_tts_sidecar()
        self._stop_audio_sidecar()
        if self.alan:
            try:
                self.alan.stop_scheduler()
                self.alan.stop_telegram()
            except:
                pass
        event.accept()