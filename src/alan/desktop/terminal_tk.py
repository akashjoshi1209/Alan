"""Terminal-style widget for Alan Desktop (tkinter)."""
import tkinter as tk
from tkinter import scrolledtext


class TerminalWidget(tk.Frame):
    """Terminal-like interface mirroring alan chat."""
    def __init__(self, parent=None, command_callback=None):
        super().__init__(parent)
        self.command_callback = command_callback
        self.configure(bg="#0d1117")
        
        # Output area
        self.output = scrolledtext.ScrolledText(
            self,
            wrap=tk.WORD,
            bg="#0d1117",
            fg="#c9d1d9",
            insertbackground="#c9d1d9",
            selectbackground="#264f78",
            selectforeground="#ffffff",
            font=("Cascadia Mono", 10),
            relief="flat",
            borderwidth=0,
            state="disabled",
            padx=16,
            pady=12
        )
        self.output.pack(fill="both", expand=True, padx=0, pady=0)
        
        # Configure text tags for styling
        self.output.tag_configure("you", foreground="#7ee787", font=("Cascadia Mono", 10, "bold"))
        self.output.tag_configure("alan", foreground="#58a6ff", font=("Cascadia Mono", 10, "bold"))
        self.output.tag_configure("system", foreground="#8b949e", font=("Cascadia Mono", 9, "italic"))
        self.output.tag_configure("error", foreground="#f85149", font=("Cascadia Mono", 10))
        self.output.tag_configure("dim", foreground="#6e7681", font=("Cascadia Mono", 9))
        self.output.tag_configure("code", foreground="#e6edf3", background="#161b22", font=("Cascadia Mono", 9))
        
        # Input area container
        input_container = tk.Frame(self, bg="#161b22", height=48)
        input_container.pack(fill="x", side="bottom")
        input_container.pack_propagate(False)
        
        # Prompt
        self.prompt_label = tk.Label(
            input_container,
            text="you >",
            bg="#161b22",
            fg="#7ee787",
            font=("Cascadia Mono", 10, "bold")
        )
        self.prompt_label.pack(side="left", padx=(16, 8), pady=12)
        
        # Input field
        self.input = tk.Entry(
            input_container,
            bg="#161b22",
            fg="#e6edf3",
            insertbackground="#e6edf3",
            selectbackground="#264f78",
            selectforeground="#ffffff",
            font=("Cascadia Mono", 10),
            relief="flat",
            borderwidth=0
        )
        self.input.pack(side="left", fill="both", expand=True, pady=12)
        self.input.bind("<Return>", self._on_enter)
        self.input.bind("<Up>", self._history_up)
        self.input.bind("<Down>", self._history_down)
        self.input.focus_set()
        
        # History
        self.history = []
        self.history_index = -1
        self.current_input = ""
    
    def _history_up(self, event):
        if not self.history:
            return "break"
        if self.history_index == -1:
            self.current_input = self.input.get()
            self.history_index = len(self.history) - 1
        elif self.history_index > 0:
            self.history_index -= 1
        self.input.delete(0, tk.END)
        self.input.insert(0, self.history[self.history_index])
        return "break"
    
    def _history_down(self, event):
        if self.history_index == -1:
            return "break"
        if self.history_index < len(self.history) - 1:
            self.history_index += 1
            self.input.delete(0, tk.END)
            self.input.insert(0, self.history[self.history_index])
        else:
            self.history_index = -1
            self.input.delete(0, tk.END)
            self.input.insert(0, self.current_input)
        return "break"
    
    def _on_enter(self, event):
        text = self.input.get()
        if text.strip():
            if not self.history or self.history[-1] != text:
                self.history.append(text)
            self.history_index = -1
            self.current_input = ""
            self.append_text(f"you > {text}\n", "you")
            self.input.delete(0, tk.END)
            if self.command_callback:
                self.command_callback(text)
        else:
            self.input.delete(0, tk.END)
        return "break"
    
    def append_text(self, text: str, tag=None):
        self.output.config(state="normal")
        if tag:
            self.output.insert(tk.END, text, tag)
        else:
            self.output.insert(tk.END, text)
        self.output.see(tk.END)
        self.output.config(state="disabled")
    
    def append_line(self, text: str, tag=None, newline=True):
        self.append_text(text + ("\n" if newline else ""), tag)
    
    def clear(self):
        self.output.config(state="normal")
        self.output.delete("1.0", tk.END)
        self.output.config(state="disabled")
    
    def set_enabled(self, enabled: bool):
        if enabled:
            self.input.config(state="normal")
            self.input.focus_set()
        else:
            self.input.config(state="disabled")
    
    def focus_input(self):
        self.input.focus_set()
