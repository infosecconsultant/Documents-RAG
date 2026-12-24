"""The launcher window (Documents-RAG.exe): sets up, starts and stops everything.

Start does whatever is still missing, in this order:
  1. installs Ollama if it is not there, and starts it if it is not running
  2. downloads the embedding model and the chosen answer model (after asking)
  3. brings the index up to date with the folders
  4. starts the web server and opens the browser
"""
from __future__ import annotations

import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from pathlib import Path

import httpx

from . import config

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
URL = f"http://127.0.0.1:{config.PORT}"
OLLAMA_INSTALLER = "https://ollama.com/download/OllamaSetup.exe"
STEPS = ["Ollama", "Models", "Documents", "Web server"]


def find_ollama() -> str | None:
    found = shutil.which("ollama")
    if found:
        return found
    for base in (os.environ.get("LOCALAPPDATA", ""), os.environ.get("ProgramFiles", "")):
        for sub in ("Programs/Ollama/ollama.exe", "Ollama/ollama.exe"):
            candidate = Path(base) / sub
            if base and candidate.exists():
                return str(candidate)
    return None


def port_in_use() -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", config.PORT)) == 0


class Cancelled(Exception):
    """The user declined a step; not an error."""


def model_size(name: str) -> str:
    from . import llm
    if name == config.EMBED_MODEL:
        return "1.2 GB"
    rec = next((m for m in llm.RECOMMENDED if m["name"] == name), None)
    return f"{rec['gb']} GB" if rec else "size not known"


def model_state(name: str) -> str:
    """'installed', 'missing', or 'unknown' when Ollama is not running to ask."""
    from . import llm
    try:
        if not llm.running():
            return "unknown"
        return "installed" if llm.has_model(name) else "missing"
    except Exception:
        return "unknown"


class Controller:
    """Everything the window does, with no UI code, so it can be tested headless."""

    def __init__(self, log, step=lambda name, state: None, progress=lambda frac: None,
                 confirm=lambda question: True):
        self.log, self.step, self.progress, self.confirm = log, step, progress, confirm
        self.server = None
        self.server_thread: threading.Thread | None = None
        self.ollama_proc: subprocess.Popen | None = None
        self.cancelled = False

    # ------------------------------------------------------------ prerequisites
    def ensure_ollama(self):
        from . import llm
        self.step("Ollama", "working")
        exe = find_ollama()
        if not exe:
            if not self.confirm(
                    "Ollama is not installed. It runs the models on this machine and is "
                    "needed to go on.\n\nDownload and install it now (about 1 GB)?"):
                raise Cancelled("Cancelled: Ollama was not installed.")
            self.install_ollama()
            exe = find_ollama()
            if not exe:
                raise RuntimeError("Ollama was installed but ollama.exe could not be found. "
                                   "Install it from https://ollama.com/download and press Start again.")
        if not llm.running():
            self.log("Starting Ollama")
            self.ollama_proc = subprocess.Popen(
                [exe, "serve"], creationflags=NO_WINDOW,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            for _ in range(90):
                if llm.running():
                    break
                time.sleep(1)
            else:
                raise RuntimeError("Ollama did not start within 90 seconds.")
        self.step("Ollama", "done")

    def install_ollama(self):
        self.log("Ollama is not installed. Installing it now (about 1 GB)")
        if shutil.which("winget"):
            r = subprocess.run(
                ["winget", "install", "-e", "--id", "Ollama.Ollama", "--silent",
                 "--accept-package-agreements", "--accept-source-agreements"],
                creationflags=NO_WINDOW, capture_output=True, text=True)
            if r.returncode == 0 or find_ollama():
                self.log("Ollama installed")
                return
            self.log("winget could not install Ollama; downloading the installer instead")
        target = Path(tempfile.gettempdir()) / "OllamaSetup.exe"
        with httpx.stream("GET", OLLAMA_INSTALLER, follow_redirects=True, timeout=600) as r:
            r.raise_for_status()
            total, done = int(r.headers.get("content-length", 0)), 0
            with open(target, "wb") as f:
                for block in r.iter_bytes(1 << 20):
                    f.write(block)
                    done += len(block)
                    if total:
                        self.progress(done / total)
        self.progress(None)
        subprocess.run([str(target), "/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES"], check=True)
        self.log("Ollama installed")

    def pull_model(self, name: str):
        from . import llm
        self.log(f"Downloading model {name} ({model_size(name)})")
        last = ""
        for ev in llm.pull(name):
            if ev.get("total"):
                self.progress(ev.get("completed", 0) / ev["total"])
            status = ev.get("status", "")
            if status != last and not status.startswith("pulling "):
                self.log(f"  {status}")
                last = status
        self.progress(None)
        self.log(f"Model {name} downloaded")

    def ensure_models(self):
        """Download missing models, but only after the user has agreed to it."""
        from . import llm
        self.step("Models", "working")
        missing = [n for n in (config.EMBED_MODEL, config.chat_model()) if not llm.has_model(n)]
        if missing and not self.confirm(
                "These models are not installed and need to be downloaded:\n\n"
                + "\n".join(f"  {n}  ({model_size(n)})" for n in missing)
                + "\n\nDownload now?"):
            raise Cancelled("Start cancelled: the model was not downloaded.")
        for name in missing:
            self.pull_model(name)
        self.step("Models", "done")

    def download_model(self, name: str):
        """The Download button: fetch one model without starting the site."""
        from . import llm
        self.ensure_ollama()
        if not llm.has_model(name):
            self.pull_model(name)

    def ensure_index(self):
        """Bring the index up to date with the folders."""
        from . import index
        self.step("Documents", "working")
        index.build(log=self.log)
        s = index.stats()
        if not s["folders"]:
            self.log("No folders yet. Add one with \"Add folder…\" to build the index.")
        self.log(f"Loaded {s['documents']} documents, {s['passages']:,} passages")
        self.step("Documents", "done")

    # ------------------------------------------------------------ server
    def start_server(self):
        import uvicorn
        from . import server
        self.step("Web server", "working")
        if self.server_thread and self.server_thread.is_alive():
            self.step("Web server", "done")
            return
        if port_in_use():
            raise RuntimeError(f"Port {config.PORT} is already in use. If {config.APP_NAME} is already running "
                               f"in another window, use that one; otherwise close the program using the port.")
        cfg = uvicorn.Config(server.app, host="127.0.0.1", port=config.PORT,
                             log_config=None, access_log=False)
        self.server = uvicorn.Server(cfg)
        self.server_thread = threading.Thread(target=self.server.run, daemon=True)
        self.server_thread.start()
        for _ in range(60):
            if port_in_use():
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("The web server did not start.")
        self.step("Web server", "done")
        self.log(f"Running at {URL}")

    def start(self):
        self.ensure_ollama()
        self.ensure_models()
        self.ensure_index()
        self.start_server()

    def refresh(self):
        """Pick up new, changed or removed files."""
        self.ensure_ollama()
        self.ensure_models()
        self.ensure_index()

    def prune(self):
        """Take a removed folder's files out of the index. Needs neither Ollama nor the models."""
        from . import index
        self.step("Documents", "working")
        index.build(log=self.log, models=False)
        self.step("Documents", "done")

    def stop(self):
        """Stop the site, free the GPUs, and stop Ollama if this program started it."""
        if self.server:
            self.server.should_exit = True
            if self.server_thread:
                self.server_thread.join(timeout=10)
            self.server = self.server_thread = None
            self.log("Web server stopped")
        from . import llm
        if llm.running():
            for name in (config.chat_model(), config.EMBED_MODEL):   # unload from GPU memory
                try:
                    httpx.post(f"{config.OLLAMA}/api/generate",
                               json={"model": name, "keep_alive": 0}, timeout=10)
                except httpx.HTTPError:
                    pass
        if self.ollama_proc and self.ollama_proc.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.ollama_proc.pid)],
                           creationflags=NO_WINDOW, capture_output=True)
            self.log("Ollama stopped")
        self.ollama_proc = None
        for name in STEPS:
            self.step(name, "idle")


# ---------------------------------------------------------------- window

def _windows_prefers_dark() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def _dark_title_bar(root) -> None:
    """Ask Windows to draw the title bar dark, to match a dark window."""
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        value = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:
        pass


def main():
    config.DATA.mkdir(parents=True, exist_ok=True)
    logfile = open(config.DATA / "launcher.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:          # windowed executable: there is no console
        sys.stdout = logfile
    if sys.stderr is None:
        sys.stderr = logfile

    try:                            # sharp text on high-DPI screens
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    import sv_ttk

    from . import folders, llm

    root = tk.Tk()
    root.title(config.APP_NAME)
    try:
        root.iconbitmap(str(Path(__file__).parent / "static" / "icon.ico"))
    except tk.TclError:
        pass
    # follows the Windows light/dark setting; DOCS_RAG_THEME=light or dark overrides it
    dark = {"light": False, "dark": True}.get(os.environ.get("DOCS_RAG_THEME", "").lower(),
                                              _windows_prefers_dark())
    sv_ttk.set_theme("dark" if dark else "light")
    scale = root.winfo_fpixels("1i") / 96          # 1.0 at 100% display scaling
    px = lambda n: int(round(n * scale))
    root.geometry(f"{px(760)}x{px(780)}")
    root.minsize(px(660), px(640))
    if dark:
        root.update_idletasks()
        _dark_title_bar(root)

    # A small palette on top of the theme, for status colours and quiet text.
    C = ({"muted": "#9aa0a6", "ok": "#6fd39a", "warn": "#f0b860", "bad": "#ff7b72", "idle": "#6b7280",
          "link": "#6ea8ff", "log_bg": "#161616", "log_fg": "#d0d4d9", "border": "#3a3a3a"} if dark else
         {"muted": "#5f6673", "ok": "#1a7f45", "warn": "#b25e09", "bad": "#c62828", "idle": "#9aa1ab",
          "link": "#0b62d6", "log_bg": "#ffffff", "log_fg": "#1f2328", "border": "#d9dce1"})
    FONT, MONO = "Segoe UI", "Cascadia Mono"
    style = ttk.Style()
    style.configure("Title.TLabel", font=(FONT, 18, "bold"))
    style.configure("Heading.TLabel", font=(FONT, 11, "bold"))
    style.configure("Muted.TLabel", font=(FONT, 9))
    muted = {"style": "Muted.TLabel", "foreground": C["muted"]}      # the theme ignores a style's colour
    style.configure("Status.TLabel", font=(FONT, 11))
    style.configure("Treeview", rowheight=px(26), font=(FONT, 9))

    events: queue.Queue = queue.Queue()
    busy = threading.Event()

    def log(msg):
        logfile.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n")
        events.put(("log", str(msg)))

    def confirm(question: str) -> bool:
        """Ask a yes/no question from a worker thread; the dialog runs on the UI thread."""
        reply: queue.Queue = queue.Queue()
        events.put(("ask", question, reply))
        return reply.get()

    ctl = Controller(log, step=lambda n, s: events.put(("step", n, s)),
                     progress=lambda f: events.put(("progress", f)), confirm=confirm)

    page = ttk.Frame(root, padding=(px(22), px(18), px(22), px(18)))
    page.pack(fill="both", expand=True)

    def card(title: str) -> ttk.Frame:
        """A bordered panel with a heading; returns the frame to put things in."""
        outer = ttk.Frame(page, style="Card.TFrame", padding=(px(16), px(12), px(16), px(14)))
        outer.pack(fill="x", pady=(0, px(12)))
        ttk.Label(outer, text=title, style="Heading.TLabel").pack(anchor="w", pady=(0, px(8)))
        return outer

    # ---- header: name on the left, status on the right
    head = ttk.Frame(page)
    head.pack(fill="x")
    ttk.Label(head, text=config.APP_NAME, style="Title.TLabel").pack(side="left")
    status = tk.StringVar(value="Stopped")
    ttk.Label(head, textvariable=status, style="Status.TLabel").pack(side="right")
    dot = ttk.Label(head, text="●", font=(FONT, 12), foreground=C["idle"])
    dot.pack(side="right", padx=(0, px(6)))

    sub = ttk.Frame(page)
    sub.pack(fill="x", pady=(px(2), px(12)))
    tagline = ttk.Label(sub, text="Ask questions about your own folders of documents. Runs on this machine.",
                        **muted)
    tagline.pack(side="left")
    # the address is a real link: click to open it in the default browser
    link = ttk.Label(sub, text=URL + "  ↗", font=(FONT, 10, "underline"), foreground=C["link"],
                     cursor="hand2")
    link.bind("<Button-1>", lambda _e: webbrowser.open(URL))

    # ---- main actions and the setup steps
    actions = ttk.Frame(page)
    actions.pack(fill="x", pady=(0, px(12)))
    start_btn = ttk.Button(actions, text="Start", style="Accent.TButton", width=12)
    stop_btn = ttk.Button(actions, text="Stop", width=10)
    open_btn = ttk.Button(actions, text="Open in browser")
    for b in (start_btn, stop_btn, open_btn):
        b.pack(side="left", padx=(0, px(8)))
    step_dots = {}
    for name in reversed(STEPS):                 # packed from the right, so reversed
        ttk.Label(actions, text=name, **muted).pack(side="right", padx=(0, px(12)))
        d = ttk.Label(actions, text="●", font=(FONT, 9), foreground=C["idle"])
        d.pack(side="right", padx=(0, px(4)))
        step_dots[name] = d
    step_colour = {"idle": C["idle"], "working": C["warn"], "done": C["ok"], "failed": C["bad"]}
    step_state = {name: "idle" for name in STEPS}

    def set_step(name: str, st: str):
        step_state[name] = st
        step_dots[name]["foreground"] = step_colour[st]

    # ---- answer model
    model_card = card("Answer model")
    model_var = tk.StringVar(value=config.chat_model())
    names = [m["name"] for m in llm.RECOMMENDED]
    if model_var.get() not in names:
        names.insert(0, model_var.get())
    row = ttk.Frame(model_card)
    row.pack(fill="x")
    model_box = ttk.Combobox(row, textvariable=model_var, values=names, width=28)
    model_box.pack(side="left")
    download_btn = ttk.Button(row, text="Download")
    download_btn.pack(side="left", padx=px(8))
    installed_var = tk.StringVar()
    installed_lbl = ttk.Label(row, textvariable=installed_var, font=(FONT, 9, "bold"))
    installed_lbl.pack(side="left")
    model_note = tk.StringVar()
    ttk.Label(model_card, textvariable=model_note, **muted).pack(anchor="w", pady=(px(6), 0))
    state = {"model": "unknown"}     # installed | missing | unknown, for the selected model

    def check_model(*_):
        """Look up (off the UI thread) whether the selected model is installed."""
        name = model_var.get().strip()
        rec = next((m for m in llm.RECOMMENDED if m["name"] == name), None)
        model_note.set(rec["note"] if rec else "")
        threading.Thread(target=lambda: events.put(("model", name, model_state(name))),
                         daemon=True).start()
    model_var.trace_add("write", check_model)

    def show_model(name: str, st: str):
        if name != model_var.get().strip():
            return                                   # the selection moved on meanwhile
        state["model"] = st
        size = model_size(name)
        if st == "installed":
            installed_var.set("Installed. Nothing to download.")
            installed_lbl["foreground"] = C["ok"]
            download_btn["text"] = "Download"
        elif st == "missing":
            installed_var.set(f"Not installed. Needs a {size} download.")
            installed_lbl["foreground"] = C["warn"]
            download_btn["text"] = f"Download ({size})"
        else:
            installed_var.set("Ollama is not running, so it is not known yet whether this is installed.")
            installed_lbl["foreground"] = C["muted"]
            download_btn["text"] = "Download"
        refresh_buttons()

    # ---- folders
    folder_card = card("Folders")
    folder_list = ttk.Treeview(folder_card, columns=("path",), show="headings", height=3,
                               selectmode="browse")
    folder_list.heading("#1", text="Folder", anchor="w")
    folder_list.column("#1", anchor="w", stretch=True)
    folder_list.pack(fill="x")

    def shown(path: str) -> str:
        """'Manuals   (D:\\Docs\\Manuals)': the name first, because long paths get cut off."""
        return f"{Path(path).name or path}    ({path})"
    prow = ttk.Frame(folder_card)
    prow.pack(fill="x", pady=(px(10), 0))
    choose_btn = ttk.Button(prow, text="Add folder…")
    choose_btn.pack(side="left")
    remove_btn = ttk.Button(prow, text="Remove selected")
    remove_btn.pack(side="left", padx=px(8))
    rescan_btn = ttk.Button(prow, text="Update from folders")
    rescan_btn.pack(side="left")
    folder_note = tk.StringVar()
    ttk.Label(folder_card, textvariable=folder_note, wraplength=px(680), justify="left",
              **muted).pack(anchor="w", pady=(px(8), 0))

    def show_folders():
        current = [str(f) for f in folders.current()]
        if list(folder_list.get_children()) != current:
            folder_list.delete(*folder_list.get_children())
            for f in current:
                folder_list.insert("", "end", iid=f, values=(shown(f),))     # the row id is the path
        if not current:
            folder_note.set("No folders yet. Add one or more folders of documents to build the index. "
                            "Files stay on this machine.")
            return
        try:
            from . import index
            stats = index.stats()
            n = stats["files"]
            skipped = sum(1 for r in stats["skipped"] if not r["partial"])
            note = f", {skipped} skipped (reasons are in the activity log below)" if skipped else ""
            folder_note.set(f"{n} file{'' if n == 1 else 's'} indexed{note}. "
                            "Press Update from folders after adding or changing files.")
        except Exception:
            folder_note.set("")

    def add_folder():
        current = folders.current()
        picked = filedialog.askdirectory(
            title="Choose a folder of documents to index",
            initialdir=str(current[-1].parent) if current and current[-1].parent.is_dir() else None,
            mustexist=True)
        if not picked:
            return
        try:
            folders.add(picked)
        except ValueError as err:
            messagebox.showinfo(config.APP_NAME, str(err))
            return
        show_folders()
        run(ctl.refresh, "Indexing the new folder…")

    def remove_folder():
        chosen = folder_list.selection()
        if not chosen:
            messagebox.showinfo(config.APP_NAME, "Select a folder in the list first.")
            return
        folder = chosen[0]
        if not messagebox.askyesno(
                config.APP_NAME, f"Remove this folder from the index?\n\n{folder}\n\n"
                "The files themselves are not touched."):
            return
        folders.remove(folder)
        show_folders()
        run(ctl.prune, "Removing the folder from the index…")

    choose_btn["command"] = add_folder
    rescan_btn["command"] = lambda: run(ctl.refresh, "Updating from the folders…")
    remove_btn["command"] = remove_folder

    # ---- activity log
    ttk.Label(page, text="Activity", style="Heading.TLabel").pack(anchor="w", pady=(px(2), px(6)))
    bar = ttk.Progressbar(page, mode="determinate", maximum=1.0)
    bar.pack(fill="x", pady=(0, px(6)))
    log_frame = ttk.Frame(page)
    log_frame.pack(fill="both", expand=True)
    scroll = ttk.Scrollbar(log_frame)
    scroll.pack(side="right", fill="y")
    box = tk.Text(log_frame, height=10, state="disabled", wrap="word", font=(MONO, 9), relief="flat",
                  bg=C["log_bg"], fg=C["log_fg"], padx=px(10), pady=px(8), borderwidth=0,
                  highlightthickness=1, highlightbackground=C["border"], highlightcolor=C["border"],
                  yscrollcommand=scroll.set)
    box.pack(side="left", fill="both", expand=True)
    scroll["command"] = box.yview
    box.tag_configure("warn", foreground=C["warn"])
    box.tag_configure("bad", foreground=C["bad"])
    box.tag_configure("good", foreground=C["ok"])

    def write_log(text: str):
        tag = ("bad" if text.startswith("Problem:") else
               "warn" if "SKIPPED" in text or "PARTLY READ" in text or text.startswith("Skipped ") else
               "good" if text.startswith("Running at") else "")
        box["state"] = "normal"
        box.insert("end", text + "\n", tag)
        box.see("end")
        box["state"] = "disabled"

    # ---- behaviour
    def is_running():
        return bool(ctl.server_thread and ctl.server_thread.is_alive())

    def show_status(text: str, colour: str, with_link: bool = False):
        status.set(text)
        dot["foreground"] = C[colour]
        if with_link:
            tagline.pack_forget()
            link.pack(side="left")
        else:
            link.pack_forget()
            tagline.pack(side="left")

    def run(task, working: str):
        if busy.is_set():
            return
        busy.set()
        show_status(working, "warn")
        refresh_buttons()

        def worker():
            try:
                task()
            except Cancelled as note:
                events.put(("log", str(note)))
            except Exception as err:
                logfile.write(traceback.format_exc())
                events.put(("log", f"Problem: {err}"))
                events.put(("failed", str(err)))
            finally:
                busy.clear()
                events.put(("finished",))
        threading.Thread(target=worker, daemon=True).start()

    def start():
        config.save_setting("chat_model", model_var.get().strip() or config.DEFAULT_CHAT_MODEL)

        def task():
            ctl.start()
            webbrowser.open(URL)
        run(task, "Starting…")

    def download():
        name = model_var.get().strip()
        if not name:
            return
        if not messagebox.askyesno(config.APP_NAME, f"Download {name} ({model_size(name)})?"):
            return
        run(lambda: ctl.download_model(name), f"Downloading {name}…")

    download_btn["command"] = download
    start_btn["command"] = start
    stop_btn["command"] = lambda: run(ctl.stop, "Stopping…")
    open_btn["command"] = lambda: webbrowser.open(URL)

    def refresh_buttons():
        working, up = busy.is_set(), is_running()
        start_btn["state"] = "disabled" if working or up else "normal"
        stop_btn["state"] = "disabled" if working or not up else "normal"
        open_btn["state"] = "normal" if up else "disabled"
        model_box["state"] = "disabled" if working else "normal"
        download_btn["state"] = "disabled" if working or state["model"] == "installed" else "normal"
        has_folder = bool(folders.current())
        choose_btn["state"] = "disabled" if working else "normal"
        rescan_btn["state"] = "disabled" if working or not has_folder else "normal"
        remove_btn["state"] = "disabled" if working or not has_folder else "normal"

    def pump():
        try:
            while True:
                ev = events.get_nowait()
                if ev[0] == "log":
                    write_log(ev[1])
                elif ev[0] == "step":
                    set_step(ev[1], ev[2])
                elif ev[0] == "progress":
                    bar["value"] = ev[1] or 0
                elif ev[0] == "ask":
                    ev[2].put(messagebox.askyesno(config.APP_NAME, ev[1]))
                elif ev[0] == "model":
                    show_model(ev[1], ev[2])
                elif ev[0] == "failed":
                    state["failed"] = True
                    for name in STEPS:
                        if step_state[name] == "working":
                            set_step(name, "failed")
                elif ev[0] == "finished":
                    if state.pop("failed", False):
                        show_status("Could not finish. See the activity log.", "bad")
                    elif is_running():
                        show_status("Running", "ok", with_link=True)
                    else:
                        show_status("Stopped", "idle")
                    if not is_running():
                        for name in STEPS:
                            if step_state[name] == "working":
                                set_step(name, "idle")
                    bar["value"] = 0
                    refresh_buttons()
                    check_model()
                    show_folders()
        except queue.Empty:
            pass
        root.after(150, pump)

    def on_close():
        if busy.is_set() and not messagebox.askokcancel(
                config.APP_NAME, "Work is still in progress. Close anyway?"):
            return
        try:
            ctl.stop()
        finally:
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    refresh_buttons()
    check_model()
    show_folders()
    log(f"Data folder: {config.DATA}")
    pump()
    if "--autostart" in sys.argv:
        root.after(300, start)
    root.mainloop()


if __name__ == "__main__":
    main()
