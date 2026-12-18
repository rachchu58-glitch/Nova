"""Nova Assistant - a small personal AI assistant for Android (Kivy).

Features: chat (online AI + offline built-ins), voice in/out, web page reading,
universal REST API connections, and self-upgrade via Python plugins
(you approve every plugin before it is installed).
"""
import ast
import datetime
import json
import operator
import os
import random
import re
import socket
import threading
import webbrowser
from html.parser import HTMLParser
from urllib.parse import quote_plus

import requests
from kivy.app import App
from kivy.clock import Clock
from kivy.core.window import Window
from kivy.metrics import dp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.gridlayout import GridLayout
from kivy.uix.label import Label
from kivy.uix.popup import Popup
from kivy.uix.scrollview import ScrollView
from kivy.uix.spinner import Spinner
from kivy.uix.switch import Switch
from kivy.uix.textinput import TextInput
from kivy.utils import escape_markup, platform

ANDROID = platform == "android"
if ANDROID:
    from android import activity
    from jnius import PythonJavaClass, autoclass, java_method

    class _TTSListener(PythonJavaClass):
        __javainterfaces__ = ["android/speech/tts/TextToSpeech$OnInitListener"]
        __javacontext__ = "app"

        def __init__(self, cb):
            super().__init__()
            self.cb = cb

        @java_method("(I)V")
        def onInit(self, status):
            self.cb(status == 0)


DEFAULTS = {
    "name": "Nova",
    "provider": "openai",  # "openai" = any OpenAI-compatible API, or "anthropic"
    "base_url": "https://api.openai.com/v1",
    "api_key": "",
    "model": "gpt-4o-mini",
    "speak": True,
    "connections": {},
}
PROVIDER_URLS = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com/v1"}
DEFAULT_MODELS = {"openai": "gpt-4o-mini", "anthropic": "claude-sonnet-5-5"}

HELP = (
    "I can do these:\n"
    "- Just chat (needs internet + API key in Settings)\n"
    "- time / date\n"
    "- calc 12*(3+4)\n"
    "- remember <text> / notes / forget all\n"
    "- open <website>  |  search <words>\n"
    "- read <website>  (fetch a page and summarize it)\n"
    "- connect add <name> <base_url> [key]  |  connect list\n"
    "- api <name> GET|POST <path> [json]  |  api <full-url>\n"
    "- upgrade <what new skill you want>  (I write a Python plugin, you type 'approve')\n"
    "- plugins  |  remove plugin <name>\n"
    "Tap Mic to talk to me."
)

JOKES = [
    "Why do programmers prefer dark mode? Because light attracts bugs.",
    "I would tell you a UDP joke, but you might not get it.",
    "There are 10 kinds of people: those who know binary and those who don't.",
]

UPGRADE_SYSTEM = (
    "You write small Python plugins for an Android assistant app. Return ONLY one Python code block. "
    "The code must define handle(text) that returns a reply string when the text is relevant, "
    "otherwise None. Use only the standard library and requests. No infinite loops, no deleting files, "
    "no shell commands."
)

_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.Mod: operator.mod, ast.Pow: operator.pow,
    ast.USub: operator.neg,
}


def safe_calc(expr):
    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and abs(b) > 100:
                raise ValueError("exponent too large")
            return _OPS[type(n.op)](a, b)
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        raise ValueError("unsupported")

    return ev(ast.parse(expr, mode="eval"))


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.out.append(data.strip())


def open_url(url):
    if ANDROID:
        Intent = autoclass("android.content.Intent")
        Uri = autoclass("android.net.Uri")
        act = autoclass("org.kivy.android.PythonActivity").mActivity
        act.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
    else:
        webbrowser.open(url)


def fix_url(u):
    u = u.strip()
    return u if re.match(r"^https?://", u) else "https://" + u


class Brain:
    def __init__(self, data_dir):
        self.dir = data_dir
        self.plugin_dir = os.path.join(data_dir, "plugins")
        os.makedirs(self.plugin_dir, exist_ok=True)
        self.cfg_file = os.path.join(data_dir, "config.json")
        self.mem_file = os.path.join(data_dir, "memory.json")
        self.cfg = dict(DEFAULTS)
        self.cfg.update(self._load(self.cfg_file, {}))
        self.memory = self._load(self.mem_file, [])
        self.hist, self.pending, self.plugins = [], None, {}
        self.load_plugins()

    # ---------- storage ----------
    @staticmethod
    def _load(path, default):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    def save_cfg(self):
        with open(self.cfg_file, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f)

    def save_mem(self):
        with open(self.mem_file, "w", encoding="utf-8") as f:
            json.dump(self.memory, f)

    # ---------- network / AI ----------
    def online(self):
        try:
            socket.create_connection(("1.1.1.1", 53), timeout=3).close()
            return True
        except OSError:
            return False

    def ai_ready(self):
        return bool(self.cfg["api_key"]) and self.online()

    def ask(self, prompt, system=None, use_hist=True):
        c = self.cfg
        base = c["base_url"].rstrip("/")
        system = system or (
            f"You are {c['name']}, a smart, concise personal assistant on the user's Android phone. "
            "Reply in plain text without markdown."
        )
        msgs = (self.hist[-10:] if use_hist else []) + [{"role": "user", "content": prompt}]
        if c["provider"] == "anthropic":
            r = requests.post(
                base + "/messages",
                headers={"x-api-key": c["api_key"], "anthropic-version": "2023-06-01",
                         "content-type": "application/json"},
                json={"model": c["model"], "max_tokens": 1500, "system": system, "messages": msgs},
                timeout=60,
            )
            if r.status_code >= 400:
                raise RuntimeError(f"API error {r.status_code}: {r.text[:200]}")
            out = r.json()["content"][0]["text"]
        else:
            r = requests.post(
                base + "/chat/completions",
                headers={"Authorization": "Bearer " + c["api_key"]},
                json={"model": c["model"],
                      "messages": [{"role": "system", "content": system}] + msgs},
                timeout=60,
            )
            if r.status_code >= 400:
                raise RuntimeError(f"API error {r.status_code}: {r.text[:200]}")
            out = r.json()["choices"][0]["message"]["content"]
        out = out.strip()
        if use_hist:
            self.hist += [{"role": "user", "content": prompt}, {"role": "assistant", "content": out}]
        return out

    # ---------- plugins (self-upgrade) ----------
    def load_plugins(self):
        self.plugins = {}
        for fn in sorted(os.listdir(self.plugin_dir)):
            if not fn.endswith(".py"):
                continue
            try:
                with open(os.path.join(self.plugin_dir, fn), encoding="utf-8") as f:
                    src = f.read()
                ns = {"requests": requests}
                exec(compile(src, fn, "exec"), ns)
                if callable(ns.get("handle")):
                    self.plugins[fn[:-3]] = ns["handle"]
            except Exception:
                pass

    def upgrade(self, desc):
        out = self.ask(desc, system=UPGRADE_SYSTEM, use_hist=False)
        m = re.search(r"```(?:python)?\n(.*?)```", out, re.S)
        code = (m.group(1) if m else out).strip()
        ast.parse(code)  # syntax check
        if "def handle" not in code:
            raise ValueError("generated code has no handle(text) function")
        name = re.sub(r"[^a-z0-9]+", "_", desc.lower()).strip("_")[:24] or "plugin"
        self.pending = (name, code)
        return f"I wrote this plugin:\n\n{code}\n\nRead it. Type 'approve' to install or 'reject' to discard."

    def install_pending(self):
        name, code = self.pending
        self.pending = None
        with open(os.path.join(self.plugin_dir, name + ".py"), "w", encoding="utf-8") as f:
            f.write(code)
        self.load_plugins()
        return f"Installed plugin '{name}'. It is active now."

    # ---------- commands ----------
    def handle(self, text):
        t = text.strip()
        low = t.lower()
        if not t:
            return ""
        c = self.cfg

        if self.pending:
            if low in ("approve", "yes", "install"):
                return self.install_pending()
            if low in ("reject", "no", "cancel"):
                self.pending = None
                return "Discarded."

        for name, fn in list(self.plugins.items()):
            try:
                r = fn(t)
                if r:
                    return str(r)
            except Exception:
                continue

        words = low.split()
        if low in ("help", "?"):
            return HELP
        if len(words) <= 5 and "time" in words:
            return datetime.datetime.now().strftime("It is %I:%M %p.")
        if len(words) <= 5 and ("date" in words or "today" in words):
            return datetime.datetime.now().strftime("Today is %A, %d %B %Y.")

        m = re.match(r"^(?:calc|calculate|what is|what's)?\s*([\d\s.+\-*/%()^]+)$", low)
        if m and re.search(r"[+\-*/%^]", m.group(1)):
            try:
                return "= " + str(safe_calc(m.group(1).replace("^", "**")))
            except Exception:
                return "I couldn't calculate that."

        if low.startswith("remember "):
            self.memory.append(t[9:].strip())
            self.save_mem()
            return "Saved."
        if low in ("notes", "memory", "what do you remember"):
            return "\n".join(f"{i+1}. {x}" for i, x in enumerate(self.memory)) or "Nothing saved yet."
        if low == "forget all":
            self.memory = []
            self.save_mem()
            return "Memory cleared."

        if low.startswith("open "):
            open_url(fix_url(t[5:]))
            return "Opening it."
        if low.startswith("search "):
            open_url("https://www.google.com/search?q=" + quote_plus(t[7:]))
            return "Searching."
        if low.startswith("read "):
            return self.read_page(fix_url(t[5:]))

        if low.startswith("connect "):
            return self.connect_cmd(t)
        if low.startswith("api "):
            return self.api_cmd(t)

        if low.startswith(("upgrade ", "add skill ", "add feature ")):
            desc = t.split(" ", 1)[1] if low.startswith("upgrade ") else t.split(" ", 2)[2]
            if not self.ai_ready():
                return "Upgrading needs internet and an API key (Settings)."
            try:
                return self.upgrade(desc)
            except Exception as e:
                return f"Upgrade failed: {e}"
        if low == "plugins":
            return ", ".join(self.plugins) or "No plugins installed."
        if low.startswith("remove plugin "):
            p = os.path.join(self.plugin_dir, re.sub(r"[^a-z0-9_]", "", low[14:]) + ".py")
            if os.path.exists(p):
                os.remove(p)
                self.load_plugins()
                return "Plugin removed."
            return "No such plugin."

        if self.ai_ready():
            try:
                return self.ask(t)
            except Exception as e:
                return f"AI error: {e}\n(Offline mode still works. Type 'help'.)"
        return self.offline(low)

    def offline(self, low):
        n = self.cfg["name"]
        if re.search(r"\b(hi|hello|hey)\b", low):
            return f"Hello! I'm {n}. Type 'help' to see what I can do."
        if "how are you" in low:
            return "Running smoothly."
        if "who are you" in low or "your name" in low:
            return f"I'm {n}, your personal assistant."
        if "joke" in low:
            return random.choice(JOKES)
        if "thank" in low:
            return "Anytime."
        return ("I'm offline or no API key is set, so I only know built-in commands. "
                "Type 'help', or add an API key in Settings for full AI.")

    def read_page(self, url):
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0 (Android) NovaAssistant"})
            p = _TextExtractor()
            p.feed(r.text)
            text = " ".join(p.out)[:6000]
        except Exception as e:
            return f"Couldn't read that page: {e}"
        if not text:
            return "The page had no readable text."
        if self.ai_ready():
            try:
                return self.ask("Summarize this web page briefly:\n\n" + text, use_hist=False)
            except Exception:
                pass
        return text[:800]

    def connect_cmd(self, t):
        parts = t.split()
        if len(parts) >= 2 and parts[1].lower() == "list":
            conns = self.cfg["connections"]
            return "\n".join(f"{k}: {v['base']}" for k, v in conns.items()) or "No connections yet."
        if len(parts) >= 4 and parts[1].lower() == "add":
            self.cfg["connections"][parts[2]] = {"base": parts[3].rstrip("/"),
                                                  "key": parts[4] if len(parts) > 4 else ""}
            self.save_cfg()
            return f"Connection '{parts[2]}' saved."
        return "Usage: connect add <name> <base_url> [key]  |  connect list"

    def api_cmd(self, t):
        parts = t.split(None, 4)
        try:
            if len(parts) == 2 and re.match(r"^https?://", parts[1]):
                r = requests.get(parts[1], timeout=30)
            else:
                name, method, path = parts[1], parts[2].upper(), parts[3]
                conn = self.cfg["connections"].get(name)
                if not conn:
                    return f"No connection '{name}'. Use: connect add <name> <base_url> [key]"
                headers = {"Authorization": "Bearer " + conn["key"]} if conn["key"] else {}
                body = json.loads(parts[4]) if len(parts) > 4 else None
                r = requests.request(method, conn["base"] + "/" + path.lstrip("/"),
                                     headers=headers, json=body, timeout=30)
            return f"[{r.status_code}] " + r.text[:1500]
        except Exception as e:
            return f"API call failed: {e}\nUsage: api <name> GET|POST <path> [json]"


class Voice:
    REQ = 4242

    def __init__(self):
        self.tts, self.ready, self.cb = None, False, None
        if ANDROID:
            try:
                TTS = autoclass("android.speech.tts.TextToSpeech")
                act = autoclass("org.kivy.android.PythonActivity").mActivity
                self._listener = _TTSListener(self._on_init)
                self.tts = TTS(act, self._listener)
                activity.bind(on_activity_result=self._on_result)
            except Exception:
                self.tts = None

    def _on_init(self, ok):
        self.ready = ok

    def speak(self, text):
        if self.tts and self.ready:
            try:
                self.tts.speak(text[:600], 0, None, None)
            except Exception:
                pass

    def listen(self, callback):
        if not ANDROID:
            return False
        try:
            self.cb = callback
            Intent = autoclass("android.content.Intent")
            RI = autoclass("android.speech.RecognizerIntent")
            i = Intent(RI.ACTION_RECOGNIZE_SPEECH)
            i.putExtra(RI.EXTRA_LANGUAGE_MODEL, RI.LANGUAGE_MODEL_FREE_FORM)
            i.putExtra(RI.EXTRA_PROMPT, "Speak now")
            autoclass("org.kivy.android.PythonActivity").mActivity.startActivityForResult(i, self.REQ)
            return True
        except Exception:
            return False

    def _on_result(self, req, res, data):
        if req != self.REQ or res != -1 or data is None:
            return
        RI = autoclass("android.speech.RecognizerIntent")
        lst = data.getStringArrayListExtra(RI.EXTRA_RESULTS)
        if lst is not None and lst.size() > 0:
            text = str(lst.get(0))
            Clock.schedule_once(lambda dt: self.cb(text))


class Root(BoxLayout):
    def __init__(self, app, **kw):
        super().__init__(orientation="vertical", padding=dp(8), spacing=dp(6), **kw)
        self.app = app
        self.msgs = []

        top = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(6))
        self.status = Label(text="", halign="left", color=(0.5, 0.8, 1, 1))
        self.status.bind(size=lambda w, s: setattr(w, "text_size", s))
        btn = Button(text="Settings", size_hint_x=None, width=dp(100))
        btn.bind(on_release=lambda *_: app.open_settings())
        top.add_widget(self.status)
        top.add_widget(btn)
        self.add_widget(top)

        self.scroll = ScrollView()
        self.log = Label(markup=True, size_hint_y=None, halign="left", valign="top",
                         color=(0.9, 0.95, 1, 1))
        self.log.bind(width=lambda w, v: setattr(w, "text_size", (v - dp(10), None)),
                      texture_size=lambda w, v: setattr(w, "height", v[1] + dp(10)))
        self.scroll.add_widget(self.log)
        self.add_widget(self.scroll)

        row = BoxLayout(size_hint_y=None, height=dp(48), spacing=dp(6))
        self.input = TextInput(multiline=False, hint_text="Type a message...")
        self.input.bind(on_text_validate=lambda *_: self.send())
        mic = Button(text="Mic", size_hint_x=None, width=dp(70))
        mic.bind(on_release=lambda *_: self.mic())
        go = Button(text="Send", size_hint_x=None, width=dp(80))
        go.bind(on_release=lambda *_: self.send())
        for w in (self.input, mic, go):
            row.add_widget(w)
        self.add_widget(row)

        self.add("Nova", f"Hi, I'm {app.brain.cfg['name']}. Type 'help' to see what I can do.")
        self.refresh_status()

    def refresh_status(self):
        def work():
            on = self.app.brain.online()
            Clock.schedule_once(lambda dt: setattr(
                self.status, "text", f"{self.app.brain.cfg['name']}  -  {'online' if on else 'offline'}"))
        threading.Thread(target=work, daemon=True).start()

    def add(self, who, msg):
        color = "66ccff" if who != "You" else "aaffaa"
        self.msgs.append(f"[b][color={color}]{escape_markup(who)}:[/color][/b] {escape_markup(msg)}")
        self.msgs = self.msgs[-30:]
        self.log.text = "\n\n".join(self.msgs)
        Clock.schedule_once(lambda dt: setattr(self.scroll, "scroll_y", 0), 0.1)

    def mic(self):
        if not self.app.voice.listen(self.send):
            self.add("Nova", "Voice input isn't available on this device.")

    def send(self, text=None):
        text = (text or self.input.text).strip()
        if not text:
            return
        self.input.text = ""
        self.add("You", text)
        threading.Thread(target=self._work, args=(text,), daemon=True).start()

    def _work(self, text):
        try:
            reply = self.app.brain.handle(text)
        except Exception as e:
            reply = f"Error: {e}"
        on = self.app.brain.online()
        Clock.schedule_once(lambda dt: self._done(reply, on))

    def _done(self, reply, on):
        name = self.app.brain.cfg["name"]
        self.add(name, reply)
        self.status.text = f"{name}  -  {'online' if on else 'offline'}"
        if self.app.brain.cfg["speak"]:
            self.app.voice.speak(reply)


class NovaApp(App):
    title = "Nova Assistant"

    def build(self):
        Window.clearcolor = (0.04, 0.06, 0.1, 1)
        Window.softinput_mode = "below_target"
        self.brain = Brain(self.user_data_dir)
        self.voice = Voice()
        self.root_ui = Root(self)
        return self.root_ui

    def open_settings(self):
        c = self.brain.cfg
        grid = GridLayout(cols=2, spacing=dp(6), row_default_height=dp(44), row_force_default=True)

        def field(label, value, password=False):
            grid.add_widget(Label(text=label))
            ti = TextInput(text=value, multiline=False, password=password)
            grid.add_widget(ti)
            return ti

        name = field("Name", c["name"])
        grid.add_widget(Label(text="Provider"))
        prov = Spinner(text=c["provider"], values=("openai", "anthropic"))
        grid.add_widget(prov)
        base = field("Base URL", c["base_url"])
        key = field("API key", c["api_key"], password=True)
        model = field("Model", c["model"])
        grid.add_widget(Label(text="Speak replies"))
        sw = Switch(active=c["speak"])
        grid.add_widget(sw)

        def on_provider(_sp, val):
            other = "anthropic" if val == "openai" else "openai"
            if base.text.strip().rstrip("/") == PROVIDER_URLS[other]:
                base.text = PROVIDER_URLS[val]
            if model.text.strip() == DEFAULT_MODELS[other]:
                model.text = DEFAULT_MODELS[val]

        prov.bind(text=on_provider)

        box = BoxLayout(orientation="vertical", spacing=dp(8), padding=dp(8))
        hint = Label(text="'openai' works with any OpenAI-compatible API (change Base URL).",
                     size_hint_y=None, height=dp(40), font_size="12sp")
        hint.bind(size=lambda w, s: setattr(w, "text_size", s))
        box.add_widget(hint)
        box.add_widget(grid)
        save = Button(text="Save", size_hint_y=None, height=dp(48))
        box.add_widget(save)
        pop = Popup(title="Settings", content=box, size_hint=(0.95, 0.8))

        def do_save(*_):
            c.update(name=name.text.strip() or "Nova", provider=prov.text,
                     base_url=base.text.strip(), api_key=key.text.strip(),
                     model=model.text.strip(), speak=sw.active)
            self.brain.save_cfg()
            self.root_ui.refresh_status()
            pop.dismiss()

        save.bind(on_release=do_save)
        pop.open()


if __name__ == "__main__":
    NovaApp().run()
