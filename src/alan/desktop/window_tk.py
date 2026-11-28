"""Main window for Alan Desktop (tkinter)."""
import sys
import threading
from pathlib import Path
import tkinter as tk
from tkinter import messagebox

from alan.assistant import Alan
from alan.interfaces.types import MemoryItem, MemoryLevel, MemoryType
from .confirmer_tk import MarshalConfirmer
from .terminal_tk import TerminalWidget


class AlanDesktopWindow:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Alan")
        self.root.geometry("1000x700")
        self.root.minsize(800, 600)
        self.root.configure(bg="#0d1117")
        
        # Set icon
        icon_path = Path(__file__).parent / "resources" / "alan.png"
        if icon_path.exists():
            try:
                icon = tk.PhotoImage(file=str(icon_path))
                self.root.iconphoto(True, icon)
            except:
                pass
        
        # Main container
        self.main_container = tk.Frame(self.root, bg="#0d1117")
        self.main_container.pack(fill="both", expand=True)
        
        # Header bar
        self.header = tk.Frame(self.main_container, bg="#161b22", height=56)
        self.header.pack(fill="x")
        self.header.pack_propagate(False)
        
        # Header left - logo and title
        header_left = tk.Frame(self.header, bg="#161b22")
        header_left.pack(side="left", padx=16, pady=8)
        
        self.title_label = tk.Label(
            header_left,
            text="Alan",
            bg="#161b22",
            fg="#e6edf3",
            font=("Segoe UI", 16, "bold")
        )
        self.title_label.pack(side="left")
        
        self.subtitle_label = tk.Label(
            header_left,
            text="  Personal Assistant",
            bg="#161b22",
            fg="#8b949e",
            font=("Segoe UI", 10)
        )
        self.subtitle_label.pack(side="left")
        
        # Header right - status
        header_right = tk.Frame(self.header, bg="#161b22")
        header_right.pack(side="right", padx=16, pady=8)
        
        self.status_label = tk.Label(
            header_right,
            text="● Connected",
            bg="#161b22",
            fg="#3fb950",
            font=("Segoe UI", 10)
        )
        self.status_label.pack(side="right")
        
        # Content area
        self.content = tk.Frame(self.main_container, bg="#0d1117")
        self.content.pack(fill="both", expand=True)
        
        # Sidebar
        self.sidebar = tk.Frame(self.content, bg="#161b22", width=200)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        
        # Sidebar title
        sidebar_title = tk.Label(
            self.sidebar,
            text="Quick Actions",
            bg="#161b22",
            fg="#8b949e",
            font=("Segoe UI", 9, "bold")
        )
        sidebar_title.pack(anchor="w", padx=12, pady=(16, 8))
        
        # Sidebar buttons
        sidebar_buttons = [
            ("New Chat", "reset"),
            ("History", "sessions"),
            ("Memory", "memory"),
            ("Activity", "activity"),
            ("Help", "help"),
            ("Settings", "settings"),
        ]
        
        for label, action in sidebar_buttons:
            btn = tk.Button(
                self.sidebar,
                text=label,
                bg="#161b22",
                fg="#c9d1d9",
                activebackground="#21262d",
                activeforeground="#e6edf3",
                relief="flat",
                borderwidth=0,
                font=("Segoe UI", 10),
                anchor="w",
                padx=16,
                pady=8,
                cursor="hand2",
                command=lambda a=action: self.handle_sidebar_action(a)
            )
            btn.pack(fill="x", padx=8, pady=2)
        
        # Separator
        sep = tk.Frame(self.sidebar, bg="#30363d", height=1)
        sep.pack(fill="x", padx=16, pady=16)
        
        # Footer in sidebar
        footer_label = tk.Label(
            self.sidebar,
            text="Alan v0.1.0",
            bg="#161b22",
            fg="#6e7681",
            font=("Segoe UI", 8)
        )
        footer_label.pack(side="bottom", anchor="w", padx=12, pady=12)
        
        # Terminal area
        terminal_container = tk.Frame(self.content, bg="#0d1117")
        terminal_container.pack(side="left", fill="both", expand=True)
        
        self.terminal = TerminalWidget(terminal_container, command_callback=self.handle_command)
        self.terminal.pack(fill="both", expand=True)
        
        # Initialize Alan
        self.alan = None
        self.voice_on = False
        
        self.init_alan()
        
        # Start scheduler and telegram
        if self.alan:
            try:
                self.alan.start_scheduler()
            except:
                pass
            try:
                self.alan.start_telegram()
            except:
                pass
        
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
    
    def init_alan(self):
        try:
            # Chat runs in a plain threading.Thread, so the Tk confirmer is
            # marshalled onto the root loop's thread (see MarshalConfirmer).
            confirmer = MarshalConfirmer(self.root)
            self.alan = Alan(confirmer=confirmer.confirm)
            self.status_label.config(text="● Connected", fg="#3fb950")
            self.print_welcome()
        except Exception as e:
            self.status_label.config(text="● Error", fg="#f85149")
            self.terminal.append_text(f"[ERROR] Failed to initialize Alan: {e}\n", "error")
            self.terminal.append_text("Make sure you have a configured provider.\n\n", "system")
    
    def print_welcome(self):
        self.terminal.append_text("Welcome to Alan!\n", "alan")
        self.terminal.append_text("Your personal assistant is ready.\n", "system")
        self.terminal.append_text("Type /help for commands, or just start chatting.\n\n", "system")
        self.terminal.focus_input()
    
    def handle_sidebar_action(self, action):
        if action == "reset":
            self.handle_command("/reset")
        elif action == "sessions":
            self.handle_command("/sessions")
        elif action == "memory":
            self.handle_command("/memory")
        elif action == "activity":
            self.handle_command("/activity")
        elif action == "help":
            self.handle_command("/help")
        elif action == "settings":
            self.handle_command("/provider")
    
    def handle_command(self, user_input: str):
        if not self.alan:
            self.terminal.append_text("[ERROR] Alan not initialized\n\n", "error")
            self.terminal.set_enabled(True)
            return
        
        user = user_input.strip()
        if not user:
            self.terminal.set_enabled(True)
            return
        
        if user in ("/exit", "/quit", ":q"):
            self.on_close()
            return
        if user == "/help":
            self.print_help()
            self.terminal.set_enabled(True)
            return
        if user in ("/reset", "/new"):
            try:
                self.alan.reset()
                self.terminal.append_text("Conversation cleared.\n\n", "system")
            except Exception as e:
                self.terminal.append_text(f"[ERROR] {e}\n\n", "error")
            self.terminal.set_enabled(True)
            return
        if user == "/provider":
            try:
                self.terminal.append_text(f"{self.alan.provider.describe()}\n\n", "system")
            except Exception as e:
                self.terminal.append_text(f"[ERROR] {e}\n\n", "error")
            self.terminal.set_enabled(True)
            return
        
        if user == "/memory" or user.startswith("/memory ") or user in ("/remember", "/recall", "/forget"):
            self.handle_memory_command(user)
            self.terminal.set_enabled(True)
            return
        if user.startswith("/remember "):
            self.handle_memory_command(user)
            self.terminal.set_enabled(True)
            return
        if user.startswith("/recall "):
            self.handle_memory_command(user)
            self.terminal.set_enabled(True)
            return
        
        # Activity/schedule
        if user == "/activity" or user == "/schedule":
            try:
                self.alan.start_scheduler()
                self.terminal.append_text(self.alan.activity() + "\n\n", "system")
            except Exception as e:
                self.terminal.append_text(f"[ERROR] {e}\n\n", "error")
            self.terminal.set_enabled(True)
            return
        
        # Regular chat
        self.process_chat(user)
    
    def handle_memory_command(self, user: str) -> None:
        """Handle /memory, /remember, /recall and /forget natively in the GUI.

        The CLI's _memory_slash prints to a Rich console, which is invisible
        inside a tkinter window, so these commands are handled here instead.
        """
        cmd, _, rest = user.partition(" ")
        rest = rest.strip()

        def _show(text: str, style: str = "system") -> None:
            self.terminal.append_text(text + "\n", style)
            self.terminal.set_enabled(True)

        if not self.alan:
            _show("[ERROR] Alan not initialized", "error")
            return
        try:
            if cmd == "/memory":
                try:
                    stats = self.alan.memory.stats()
                    _show(f"{stats}")
                except Exception as e:
                    _show(f"[ERROR] memory unavailable: {e}", "error")
                return
            if not self.alan.memory:
                _show("[yellow]memory is disabled in config/settings.toml[/yellow]")
                return
            if cmd == "/remember":
                if not rest:
                    _show("Usage: /remember TEXT")
                    return
                self.alan.memory.remember(MemoryItem(
                    content=rest,
                    level=MemoryLevel.L4_USER,
                    source="user",
                ))
                _show("[green]Memory stored:[/green] " + rest)
                return
            if cmd == "/recall":
                if not rest:
                    _show("Usage: /recall QUERY")
                    return
                hits = self.alan.memory.search(rest, top_k=10)
                if not hits:
                    _show("No memories found matching that query.")
                    return
                _show(f"[bold]Found {len(hits)} memories:[/bold]")
                for hit in hits:
                    label = f"{hit.level} - {hit.source}"
                    if getattr(hit, "session_id", None):
                        label += f" [{hit.session_id}]"
                    snippet = hit.content[:100] + ("..." if len(hit.content) > 100 else "")
                    self.terminal.append_text(f"  {snippet}  [{label}]\n", "system")
                return
            if cmd == "/forget":
                count = self.alan.memory.forget_session(self.alan.session_id or "current")
                _show(f"[green]Cleared {count} items from current session.[/green]")
                return
        except Exception as e:
            _show(f"[ERROR] {e}", "error")

    def print_help(self):
        help_text = """Alan Commands
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  Conversation
  /help                Show this help screen
  /reset, /new         Clear the conversation
  /save                Write session to data\\sessions
  /sessions            List saved sessions
  /load NAME           Load a saved session
  /provider            Show the backend in use
  /voicemode           Speak your question, hear the answer
  /exit                Quit

  Memory
  /remember TEXT       Store a memory
  /recall QUERY        Search memory
  /memory              Memory status
  /forget              Clear this session's memory

  Always-on
  /activity            Tasks, approvals, recent runs
  /approve ID          Decide a pending approval
  /reject ID           Decide a pending approval
  /telegram            Phone bridge state
  /schedule            List scheduled tasks
  /schedule add TEXT   Schedule a task
  /schedule cancel ID  Cancel task

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
        self.terminal.append_text(help_text + "\n", "system")
    
    def process_chat(self, user):
        self.terminal.set_enabled(False)
        self.terminal.append_text("thinking...\n", "dim")
        
        def run_chat():
            gen = None
            try:
                gen = self.alan.stream(user)
                reply = ""
                for chunk in gen:
                    reply += chunk
                self.root.after(0, lambda r=reply: self.on_chat_done(r))
            except Exception as e:
                self.root.after(0, lambda err=e: self.on_chat_error(err))
            finally:
                if gen is not None:
                    # Capability replies are plain iterators with no close().
                    closer = getattr(gen, "close", None)
                    if callable(closer):
                        closer()
        
        thread = threading.Thread(target=run_chat, daemon=True)
        thread.start()
    
    def on_chat_done(self, reply):
        # Remove thinking line
        self.terminal.append_text("\r" + " " * 20 + "\r")
        self.terminal.append_text(f"{reply}\n\n", "alan")
        self.terminal.set_enabled(True)
        self.terminal.focus_input()
    
    def on_chat_error(self, error):
        self.terminal.append_text(f"\n[ERROR] {error}\n\n", "error")
        self.terminal.set_enabled(True)
        self.terminal.focus_input()
    
    def on_close(self):
        if self.alan:
            try:
                self.alan.stop_scheduler()
                self.alan.stop_telegram()
            except:
                pass
        self.root.destroy()
        sys.exit(0)
    
    def run(self):
        self.root.mainloop()


def main():
    app = AlanDesktopWindow()
    app.run()
