"""Local HTTP server serving the neon UI and a chat API for Alan."""
from __future__ import annotations

import json
import os
import re
import threading

try:
    from dotenv import load_dotenv
    from pathlib import Path
    load_dotenv(Path(__file__).resolve().parents[3] / "config" / ".env", override=False)
except Exception:
    pass

try:
    from alan.interfaces.types import MemoryItem, MemoryLevel
except Exception:
    MemoryItem = None
    MemoryLevel = None

# agent-vision-toolkit
try:
    import sys as _sys
    _sys.path.insert(0, r"C:\work\agent-vision-toolkit")
    from vision_client import describe_image, image_path_to_data_url, load_default_env
    load_default_env()
    VISION_AVAILABLE = True
except Exception as _e:
    VISION_AVAILABLE = False
    describe_image = None
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from .credentials import (
    configure_provider_from_message,
    looks_like_api_key,
    provider_setup_requested,
)
from .. import provider_setup

RESOURCES = Path(__file__).parent / "resources" / "neon"
PORT = 8765
NOTIFY_CALLBACK = None
#: The thread-safe approval bridge installed by AlanNeonWindow. When it is
#: absent (headless use, tests) nothing here confirms anything: the runtime
#: fails closed and the chat shows "confirmation required".
APPROVAL_BRIDGE = None


def _chat_response(text: str, alan) -> dict:
    # A message that carries credentials, or asks to wire up a provider, is
    # answered deterministically: it is parsed, checked against the endpoint,
    # saved and loaded without the key ever entering the model's context.
    try:
        handled = provider_setup.maybe_handle(alan, text)
    except Exception as exc:  # noqa: BLE001 - never lose the message to this
        handled = f"Provider setup failed: {type(exc).__name__}: {exc}"
    if handled is not None:
        return {
            "reply": handled,
            "sensitive": bool(looks_like_api_key(text)),
            "diagram": False,
        }

    configured = configure_provider_from_message(text)
    if configured is not None:
        return configured
    if provider_setup_requested(text):
        return {
            "reply": (
                "Send the provider name and API key together in one message. "
                "Alan is free-models only: NVIDIA (nvapi-...), Groq (gsk_...), "
                "OpenRouter with a model id ending in :free, or local Ollama. "
                "A supported key is saved locally and never sent to the model."
            )
        }
    if alan is None:
        return {"reply": "[Alan not initialized]", "diagram": False}
    try:
        return {"reply": alan.ask(text), "diagram": "architect" in text.lower()}
    except Exception as exc:
        return {"reply": f"[ERROR] {type(exc).__name__}: {exc}", "diagram": False}


def _public_custom_provider(provider: dict) -> dict:
    public = {key: value for key, value in provider.items() if key != "api_key"}
    public["has_key"] = bool(provider.get("api_key"))
    return public


class NeonHandler(BaseHTTPRequestHandler):
    alan = None

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/approvals":
            pending = APPROVAL_BRIDGE.pending() if APPROVAL_BRIDGE is not None else []
            out = json.dumps({"pending": pending}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/status":
            data = {}
            if self.alan is not None:
                try:
                    data = self.alan.runtime.status()
                except Exception as e:
                    data = {"error": str(e)}
            out = json.dumps(data, default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/model":
            text = ""
            if self.alan is not None:
                try:
                    text = self.alan.describe()
                    st = self.alan.runtime.status()
                    text = f"Provider: {text}\n\n" + json.dumps(st.get("models", {}), indent=2, default=str)
                except Exception as e:
                    text = str(e)
            out = json.dumps({"text": text, "provider": text.split(chr(10))[0] if text else ""}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/memory":
            text = ""
            if self.alan is not None:
                try:
                    st = self.alan.runtime.status()
                    mem = st.get("memory", {})
                    text = f"Backend: {mem.get('backend')}\nNote: {mem.get('note')}\nPending: {self.alan.pending_memories()}\n"
                    # recall recent
                    try:
                        items = self.alan.memory.recall("", limit=10) if hasattr(self.alan.memory, "recall") else []
                        if items:
                            text += "\nRecent memories:\n" + "\n".join(f"- {getattr(i,'content',i)}" for i in items)
                    except Exception:
                        pass
                except Exception as e:
                    text = str(e)
            out = json.dumps({"text": text}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/tools":
            tools = []
            if self.alan is not None:
                try:
                    tools = [s.name for s in self.alan.runtime.tools()]
                except Exception as e:
                    tools = [str(e)]
            out = json.dumps({"tools": tools}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/agents":
            agents = []
            if self.alan is not None:
                try:
                    st = self.alan.runtime.status()
                    agents = st.get("agents", [])
                except Exception as e:
                    agents = [str(e)]
            out = json.dumps({"agents": agents}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/sessions":
            from pathlib import Path
            names = []
            try:
                from alan.config import SESSION_DIR
                names = sorted(p.stem for p in SESSION_DIR.glob("*.json"))
            except Exception as e:
                names = [str(e)]
            out = json.dumps({"sessions": names}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if path == "/api/settings":
            info = {}
            try:
                from alan.config import API_KEY_ENV, SETTINGS_FILE, get_api_key
                settings_text = SETTINGS_FILE.read_text() if SETTINGS_FILE.exists() else ""
                info = {
                    "provider_keys": {
                        name: bool(get_api_key(name)) for name in API_KEY_ENV
                    },
                    "vision_base_url": os.environ.get("VISION_BASE_URL", ""),
                    "vision_api_key_set": bool(os.environ.get("VISION_API_KEY")),
                    "vision_model": os.environ.get("VISION_MODEL", ""),
                }
                # parse openai base_url/model from settings.toml
                import re
                m = re.search(r"\[openai\](.*?)(?=\n\[|$)", settings_text, re.S)
                if m:
                    sec = m.group(1)
                    bm = re.search(r'base_url\s*=\s*"([^"]*)"', sec)
                    mm = re.search(r'model\s*=\s*"([^"]*)"', sec)
                    if bm: info["openai_base_url"] = bm.group(1)
                    if mm: info["openai_model"] = mm.group(1)
                else:
                    info["openai_base_url"] = ""
                    info["openai_model"] = ""
            except Exception as e:
                info = {"error": str(e)}
            out = json.dumps(info, default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if path == "/api/providers":
            out_data = {"builtin": [], "custom": []}
            try:
                from alan.config import PROVIDER_NAMES, API_KEY_ENV, get_api_key, load_custom_providers
                for name in PROVIDER_NAMES:
                    key = get_api_key(name) or ""
                    out_data["builtin"].append({
                        "name": name,
                        "env": API_KEY_ENV.get(name, ""),
                        "has_key": bool(key),
                    })
                out_data["custom"] = [
                    _public_custom_provider(provider)
                    for provider in load_custom_providers()
                ]
            except Exception as e:
                out_data["error"] = str(e)
            out = json.dumps(out_data, default=str).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if path == "/" or path == "":
            path = "/index.html"
        full = (RESOURCES / path.lstrip("/")).resolve()
        try:
            full.relative_to(RESOURCES.resolve())
        except ValueError:
            self.send_error(403)
            return
        if not full.is_file():
            self.send_error(404)
            return
        data = full.read_bytes()
        if path == "/index.html" or path == "/":
            key = os.environ.get("OPENWEATHER_API_KEY", "")
            text = data.decode("utf-8")
            text = text.replace('window.OWM_KEY = "";', f'window.OWM_KEY = "{key}";')
            data = text.encode("utf-8")
        ctype = "text/html; charset=utf-8"
        if path.endswith(".css"):
            ctype = "text/css"
        elif path.endswith(".js"):
            ctype = "application/javascript"
        elif path.endswith(".png"):
            ctype = "image/png"
        elif path.endswith(".ico"):
            ctype = "image/x-icon"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        try:
            data = json.loads(body.decode("utf-8")) if body else {}
        except Exception:
            data = {}

        if parsed.path.startswith("/api/approvals/"):
            decision = {"ok": False, "message": "no approval bridge"}
            if APPROVAL_BRIDGE is not None:
                try:
                    approval_id = int(parsed.path.rsplit("/", 1)[-1])
                except (ValueError, TypeError):
                    approval_id = None
                if approval_id is not None:
                    resolved = APPROVAL_BRIDGE.decide(
                        approval_id, bool(data.get("approve"))
                    )
                    decision = {
                        "ok": resolved,
                        "message": "" if resolved else "already resolved or expired",
                    }
            out = json.dumps(decision).encode("utf-8")

        elif parsed.path == "/api/chat":
            text = (data.get("message") or "").strip()
            result = _chat_response(text, self.alan)
            if result.pop("configured", False):
                ok, err = _reinit_alan(self)
                if not ok:
                    result["reply"] = (
                        f"The key was saved locally, but Alan could not reload: {err}"
                    )
            out = json.dumps(result).encode("utf-8")

        elif parsed.path == "/api/new_chat":
            if self.alan is not None:
                try:
                    self.alan.reset()
                except Exception as e:
                    pass
            out = json.dumps({"ok": True}).encode("utf-8")

        elif parsed.path == "/api/settings":
            result = {"ok": False, "message": "Alan not initialized"}
            try:
                from alan.config import CONFIG_DIR, ENV_FILE, SETTINGS_FILE
                from .credentials import save_provider_api_keys
                from dotenv import set_key

                CONFIG_DIR.mkdir(parents=True, exist_ok=True)
                def set_env(key, val):
                    set_key(str(ENV_FILE), key, str(val), quote_mode="always")
                    os.environ[key] = str(val)

                provider_keys = data.get("provider_keys", {})
                save_provider_api_keys(provider_keys)
                if "openai_key" in data and data.get("openai_key"):
                    set_env("OPENAI_API_KEY", data["openai_key"])
                if "vision_base_url" in data:
                    set_env("VISION_BASE_URL", data["vision_base_url"])
                if "vision_api_key" in data and data.get("vision_api_key"):
                    set_env("VISION_API_KEY", data["vision_api_key"])
                if "vision_model" in data:
                    set_env("VISION_MODEL", data["vision_model"])
                # Update settings.toml openai section
                if SETTINGS_FILE.exists():
                    st = SETTINGS_FILE.read_text()
                    if "openai_base_url" in data and data.get("openai_base_url"):
                        import re
                        st = re.sub(r'(\[openai\][^\[]*?base_url\s*=\s*")([^"]*)(")', lambda m: m.group(1) + data["openai_base_url"] + m.group(3), st, count=1, flags=re.S)
                    if "openai_model" in data and data.get("openai_model"):
                        import re
                        st = re.sub(r'(\[openai\][^\[]*?model\s*=\s*")([^"]*)(")', lambda m: m.group(1) + data["openai_model"] + m.group(3), st, count=1, flags=re.S)
                    SETTINGS_FILE.write_text(st, encoding="utf-8")

                # Re-init Alan
                if self.alan is not None:
                    try:
                        self.alan.close()
                    except Exception:
                        pass
                from alan.assistant import Alan
                self.alan = Alan()
                try:
                    self.alan.start_scheduler()
                except Exception:
                    pass
                NeonHandler.alan = self.alan
                result = {"ok": True, "message": "Settings saved and Alan re-initialized."}
            except Exception as e:
                result = {"ok": False, "message": f"{type(e).__name__}: {e}"}
            out = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        elif parsed.path == "/api/providers":
            result = {"ok": False, "message": ""}
            try:
                from alan.config import load_custom_providers, save_custom_providers

                action = (data.get("action") or "save").strip().lower()
                items = load_custom_providers()

                if action == "delete":
                    name = (data.get("name") or "").strip()
                    before = len(items)
                    items = [x for x in items if x.get("name") != name]
                    if len(items) == before:
                        result = {"ok": False, "message": f"No provider named {name!r}"}
                    else:
                        save_custom_providers(items)
                        ok, err = _reinit_alan(self)
                        result = {
                            "ok": ok,
                            "message": "Provider deleted." if ok else f"Deleted, but reload failed: {err}",
                        }

                elif action == "test":
                    from openai import OpenAI

                    base_url = (data.get("base_url") or "").strip()
                    api_key = (data.get("api_key") or "").strip()
                    model = (data.get("model") or "").strip()
                    if not base_url or not model:
                        result = {"ok": False, "message": "Base URL and model are required."}
                    elif not api_key:
                        result = {"ok": False, "message": "API key is required."}
                    else:
                        client = OpenAI(api_key=api_key, base_url=base_url, timeout=60.0)
                        resp = client.chat.completions.create(
                            model=model,
                            messages=[{"role": "user", "content": "Reply with exactly: OK"}],
                            max_tokens=64,
                        )
                        text = (resp.choices[0].message.content or "").strip()
                        if not text:
                            text = "(connected, model returned an empty message)"
                        result = {"ok": True, "message": f"Connected. Model replied: {text[:120]}"}

                else:
                    name = (data.get("name") or "").strip().lower()
                    for ch in " /\\":
                        name = name.replace(ch, "-")
                    base_url = (data.get("base_url") or "").strip()
                    api_key = (data.get("api_key") or "").strip()
                    model = (data.get("model") or "").strip()
                    label = (data.get("label") or name).strip()
                    try:
                        priority = int(data.get("priority") or 1)
                    except Exception:
                        priority = 1
                    if not name or not base_url or not model:
                        result = {"ok": False, "message": "Name, Base URL and Model are required."}
                    elif not api_key and not data.get("keep_key"):
                        result = {"ok": False, "message": "API key is required."}
                    else:
                        existing = next((x for x in items if x.get("name") == name), None)
                        if not api_key and existing:
                            api_key = existing.get("api_key", "")
                        entry = {
                            "name": name,
                            "label": label,
                            "base_url": base_url,
                            "api_key": api_key,
                            "model": model,
                            "priority": priority,
                        }
                        items = [x for x in items if x.get("name") != name]
                        items.append(entry)
                        save_custom_providers(items)
                        ok, err = _reinit_alan(self)
                        result = {
                            "ok": ok,
                            "message": f"Saved {label}. Alan reloaded." if ok
                            else f"Saved, but reload failed: {err}",
                        }
            except Exception as e:
                result = {"ok": False, "message": f"{type(e).__name__}: {e}"}
            out = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        elif parsed.path == "/api/notify":
            title = data.get("title", "Alan")
            message = data.get("message", "")
            if NOTIFY_CALLBACK is not None:
                try:
                    NOTIFY_CALLBACK(title, message)
                    result = {"ok": True}
                except Exception as e:
                    result = {"ok": False, "message": str(e)}
            else:
                result = {"ok": False, "message": "No notifier"}
            out = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        elif parsed.path == "/api/save_memory":
            result = {"ok": False, "message": "Alan not initialized"}
            if self.alan is not None:
                try:
                    path = self.alan.save_session()
                    # Also store the conversation as a session-level memory.
                    try:
                        if MemoryItem is not None and getattr(self.alan, "memory", None) is not None:
                            convo = "\n".join(
                                f"{m.get('role','?')}: {m.get('content','')}"
                                for m in getattr(self.alan, "history", [])
                            )
                            if convo.strip():
                                self.alan.memory.remember(MemoryItem(
                                    content=f"Saved session {self.alan.session_id}:\n{convo}",
                                    level=MemoryLevel.L2_SESSION,
                                    source="desktop",
                                ))
                    except Exception:
                        pass
                    result = {"ok": True, "message": f"Session saved: {path}"}
                except Exception as e:
                    result = {"ok": False, "message": f"{type(e).__name__}: {e}"}
            out = json.dumps(result).encode("utf-8")

        elif parsed.path == "/api/vision":
            prompt = data.get("prompt") or "Describe this image in detail."
            credential_result = configure_provider_from_message(prompt)
            if credential_result is not None:
                result = credential_result
                if result.pop("configured", False):
                    ok, err = _reinit_alan(self)
                    if not ok:
                        result["reply"] = (
                            f"The key was saved locally, but Alan could not reload: {err}"
                        )
            elif provider_setup_requested(prompt):
                result = {
                    "reply": "Send the supported provider name and API key together in one message. Alan will save it locally without sending it to the model."
                }
            elif not VISION_AVAILABLE:
                result = {"reply": "[vision toolkit not available]"}
            else:
                try:
                    imgs = data.get("images") or ([data.get("image")] if data.get("image") else [])
                    imgs = [ (i if str(i).startswith("data:") else "data:image/png;base64," + str(i)) for i in imgs if i ]
                    if len(imgs) == 1:
                        reply = describe_image(imgs[0], prompt)
                    else:
                        reply = describe_image(imgs, prompt)
                except Exception as e:
                    reply = f"[vision error] {type(e).__name__}: {e}"
                result = {"reply": reply}
            out = json.dumps(result).encode("utf-8")

        else:
            self.send_error(404)
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


def _reinit_alan(handler):
    """Close and rebuild Alan so config changes take effect. Returns (ok, err)."""
    try:
        if handler.alan is not None:
            try:
                handler.alan.close()
            except Exception:
                pass
        from alan.assistant import Alan

        handler.alan = Alan()
        try:
            handler.alan.start_scheduler()
        except Exception:
            pass
        NeonHandler.alan = handler.alan
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def start_server(alan, port=PORT):
    NeonHandler.alan = alan
    httpd = ThreadingHTTPServer(("127.0.0.1", port), NeonHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, port
