"""RemoteDesk - desktop client (install on the PC you connect FROM)."""
import io
import os
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from PIL import Image, ImageTk

if sys.platform == "win32":   # crisp rendering on high-DPI screens
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

import rdproto as P
from client_core import AuthError, ConnectFailed, Connection, NeedPassword

APP_NAME = "RemoteDesk"
IS_WIN = sys.platform == "win32"
QUALITY = {"Low (fast)": 35, "Medium": 55, "High": 75, "Best": 90}

# Tk keysym -> protocol key code (browser KeyboardEvent.code names)
KEYSYM = {
    "Return": "Enter", "KP_Enter": "NumpadEnter", "Escape": "Escape",
    "BackSpace": "Backspace", "Tab": "Tab", "space": "Space",
    "Shift_L": "ShiftLeft", "Shift_R": "ShiftRight",
    "Control_L": "ControlLeft", "Control_R": "ControlRight",
    "Alt_L": "AltLeft", "Alt_R": "AltRight", "Win_L": "MetaLeft", "Win_R": "MetaRight",
    "Super_L": "MetaLeft", "Super_R": "MetaRight", "App": "ContextMenu", "Menu": "ContextMenu",
    "Left": "ArrowLeft", "Right": "ArrowRight", "Up": "ArrowUp", "Down": "ArrowDown",
    "Prior": "PageUp", "Next": "PageDown", "Home": "Home", "End": "End",
    "Insert": "Insert", "Delete": "Delete", "Caps_Lock": "CapsLock", "Num_Lock": "NumLock",
    "Scroll_Lock": "ScrollLock", "Pause": "Pause", "Print": "PrintScreen",
    "minus": "Minus", "equal": "Equal", "bracketleft": "BracketLeft",
    "bracketright": "BracketRight", "backslash": "Backslash", "semicolon": "Semicolon",
    "apostrophe": "Quote", "quoteright": "Quote", "grave": "Backquote", "quoteleft": "Backquote",
    "comma": "Comma", "period": "Period", "slash": "Slash",
}
for _i in range(1, 25):
    KEYSYM["F%d" % _i] = "F%d" % _i
for _i in range(10):
    KEYSYM["KP_%d" % _i] = "Numpad%d" % _i

# Windows virtual-key -> code (Tk on Windows puts the VK in event.keycode)
VK = {0xBA: "Semicolon", 0xBB: "Equal", 0xBC: "Comma", 0xBD: "Minus", 0xBE: "Period",
      0xBF: "Slash", 0xC0: "Backquote", 0xDB: "BracketLeft", 0xDC: "Backslash",
      0xDD: "BracketRight", 0xDE: "Quote", 0xE2: "IntlBackslash", 0x6A: "NumpadMultiply",
      0x6B: "NumpadAdd", 0x6D: "NumpadSubtract", 0x6E: "NumpadDecimal", 0x6F: "NumpadDivide",
      0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x1B: "Escape", 0x20: "Space"}
for _i in range(26):
    VK[0x41 + _i] = "Key" + chr(65 + _i)
for _i in range(10):
    VK[0x30 + _i] = "Digit%d" % _i
    VK[0x60 + _i] = "Numpad%d" % _i


def key_code(event):
    ks = event.keysym
    if ks in KEYSYM:
        return KEYSYM[ks]
    if IS_WIN and event.keycode in VK:      # physical key, independent of Shift
        return VK[event.keycode]
    if len(ks) == 1 and ks.isalpha() and ks.isascii():
        return "Key" + ks.upper()
    if len(ks) == 1 and ks.isdigit():
        return "Digit" + ks
    return None


class ClientApp:
    def __init__(self):
        self.store_path = os.path.join(P.app_data_dir(), "client.json")
        self.store = P.load_json(self.store_path, {"hosts": []})
        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry("1100x720")
        self.conn = None
        self.frame_lock = threading.Lock()
        self.pending = None           # (PIL image) waiting to be drawn
        self.unacked = 0
        self.photo = None
        self.img_box = (0, 0, 1, 1)   # x, y, w, h of the drawn image on the canvas
        self.remote_size = (1, 1)
        self.cursor = None
        self.mouse_inside = False
        self.keys_down = set()
        self.stat_frames = 0
        self.stat_bytes = 0
        self.latency = None
        self.status_msg = ""
        self.fullscreen = False
        self._resize_job = None
        self.connect_frame = None
        self.viewer = None
        self.show_connect()

    # =========================================================== connect UI
    def show_connect(self, message=""):
        if self.conn:
            self.conn.close()
            self.conn = None
        if self.viewer:
            self.viewer.destroy()
            self.viewer = None
            for seq in ("<KeyPress>", "<KeyRelease>", "<FocusOut>", "<MouseWheel>",
                        "<Shift-MouseWheel>"):
                self.root.unbind(seq)
        self.root.attributes("-fullscreen", False)
        f = self.connect_frame = ttk.Frame(self.root, padding=30)
        f.place(relx=0.5, rely=0.45, anchor="center")
        ttk.Label(f, text="RemoteDesk", font=("Segoe UI", 20, "bold")).grid(columnspan=2, pady=(0, 16))
        ttk.Label(f, text="Laptop ID  (or IP address for same Wi-Fi / Tailscale)").grid(columnspan=2, sticky="w")
        names = [self._display(h["host"]) for h in self.store["hosts"]]
        self.host_var = tk.StringVar(value=names[0] if names else "")
        cb = ttk.Combobox(f, textvariable=self.host_var, values=names, width=34, font=("Segoe UI", 12))
        cb.grid(columnspan=2, sticky="we", pady=(2, 10))
        ttk.Label(f, text="Password (leave empty if remembered)").grid(columnspan=2, sticky="w")
        self.pw_var = tk.StringVar()
        pw = ttk.Entry(f, textvariable=self.pw_var, show="*", width=36)
        pw.grid(columnspan=2, sticky="we", pady=(2, 10))
        pw.bind("<Return>", lambda e: self.do_connect())
        ttk.Label(f, text="Relay server  (IP:port, needed for IDs)").grid(columnspan=2, sticky="w")
        self.relay_var = tk.StringVar(value=self.store.get("relay", ""))
        ttk.Entry(f, textvariable=self.relay_var, width=36).grid(columnspan=2, sticky="we", pady=(2, 10))
        self.remember_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(f, text="Remember password on this PC", variable=self.remember_var).grid(columnspan=2, sticky="w")
        self.connect_btn = ttk.Button(f, text="Connect", command=self.do_connect)
        self.connect_btn.grid(columnspan=2, sticky="we", pady=(14, 6))
        self.connect_msg = ttk.Label(f, text=message, foreground="#b91c1c", wraplength=320)
        self.connect_msg.grid(columnspan=2)
        (pw if names else cb).focus_set()

    @staticmethod
    def _key(target):
        return P.normalize_id(target) or target.strip()

    @staticmethod
    def _display(key):
        return P.format_id(key) if P.normalize_id(key) else key

    def _saved(self, target):
        k = self._key(target)
        for h in self.store["hosts"]:
            if h["host"] == k:
                return h
        return None

    def do_connect(self):
        target = self.host_var.get().strip()
        if not target:
            self.connect_msg.configure(text="Enter the laptop ID or address.")
            return
        relay = self.relay_var.get().strip()
        pw = self.pw_var.get()
        saved = self._saved(target)
        self.connect_btn.state(["disabled"])
        self.connect_msg.configure(text="Connecting...", foreground="#334155")

        def work():
            conn = Connection(target, relay=relay)
            try:
                info = conn.connect(password=pw or None,
                                    saved_key=None if pw else (saved or {}).get("key"),
                                    saved_salt=(saved or {}).get("salt"))
                self.root.after(0, self._connected, conn, info, target, relay)
            except NeedPassword:
                self.root.after(0, self._connect_failed, "Enter the password.")
            except (AuthError, ConnectFailed) as e:
                self.root.after(0, self._connect_failed, str(e))
            except OSError as e:
                self.root.after(0, self._connect_failed, "Connection failed: %s" % e)
        threading.Thread(target=work, daemon=True).start()

    def _connect_failed(self, msg):
        self.connect_btn.state(["!disabled"])
        self.connect_msg.configure(text=msg, foreground="#b91c1c")

    def _connected(self, conn, info, target, relay):
        k = self._key(target)
        hosts = [h for h in self.store["hosts"] if h["host"] != k]
        entry = {"host": k}
        if self.remember_var.get():
            entry.update(salt=conn.salt, key=conn.key_hex)
        self.store["hosts"] = [entry] + hosts[:9]
        if relay:
            self.store["relay"] = relay
        P.save_json(self.store_path, self.store)
        self.connect_frame.destroy()
        self.conn = conn
        self.root.title("%s - %s" % (APP_NAME, info.get("name", target)))
        self.show_viewer(info)

    # ============================================================ viewer UI
    def show_viewer(self, info):
        v = self.viewer = ttk.Frame(self.root)
        v.pack(fill="both", expand=True)
        bar = ttk.Frame(v, padding=(6, 3))
        bar.pack(fill="x")
        mons = info.get("monitors", [])
        self.mon_var = tk.StringVar(value="Screen 1")
        mon_cb = ttk.Combobox(bar, textvariable=self.mon_var, state="readonly", width=10,
                              values=["Screen %d" % (i + 1) for i in range(len(mons))])
        mon_cb.pack(side="left", padx=3)
        mon_cb.bind("<<ComboboxSelected>>", lambda e: self.conn.settings(
            monitor=int(self.mon_var.get().split()[-1]) - 1))
        self.q_var = tk.StringVar(value="Medium")
        q_cb = ttk.Combobox(bar, textvariable=self.q_var, state="readonly", width=10,
                            values=list(QUALITY))
        q_cb.pack(side="left", padx=3)
        q_cb.bind("<<ComboboxSelected>>", lambda e: self.conn.settings(quality=QUALITY[self.q_var.get()]))
        for label, keys in (("Win", ("MetaLeft",)), ("Alt+Tab", ("AltLeft", "Tab")),
                            ("Task Mgr", ("ControlLeft", "ShiftLeft", "Escape")),
                            ("Lock", ("MetaLeft", "KeyL"))):
            b = ttk.Button(bar, text=label, takefocus=0, command=lambda k=keys: self.conn.combo(*k))
            b.pack(side="left", padx=2)
        ttk.Button(bar, text="Paste text", takefocus=0, command=self.paste_text).pack(side="left", padx=2)
        ttk.Button(bar, text="Disconnect", takefocus=0, command=self.disconnect).pack(side="right", padx=2)
        ttk.Button(bar, text="Full screen", takefocus=0, command=self.toggle_fullscreen).pack(side="right", padx=2)
        self.stats = ttk.Label(bar, text="", foreground="#64748b")
        self.stats.pack(side="right", padx=8)

        c = self.canvas = tk.Canvas(v, bg="black", highlightthickness=0, cursor="arrow")
        c.pack(fill="both", expand=True)
        self.img_item = c.create_image(0, 0, anchor="nw")
        self.cur_item = c.create_polygon(0, 0, 0, 0, fill="white", outline="black", state="hidden")
        self.msg_item = c.create_text(10, 10, anchor="nw", fill="#fbbf24", font=("Segoe UI", 12))

        c.bind("<Configure>", self._on_resize)
        c.bind("<Motion>", self._on_motion)
        c.bind("<Enter>", lambda e: self._set_inside(True))
        c.bind("<Leave>", lambda e: self._set_inside(False))
        for n, b in ((1, 0), (2, 1), (3, 2)):
            c.bind("<ButtonPress-%d>" % n, lambda e, b=b: self._on_button(e, b, True))
            c.bind("<ButtonRelease-%d>" % n, lambda e, b=b: self._on_button(e, b, False))
        self.root.bind("<MouseWheel>", lambda e: self.conn and self.conn.wheel(dy=e.delta))
        self.root.bind("<Shift-MouseWheel>", lambda e: self.conn and self.conn.wheel(dx=-e.delta))
        c.bind("<Button-4>", lambda e: self.conn.wheel(dy=120))
        c.bind("<Button-5>", lambda e: self.conn.wheel(dy=-120))
        self.root.bind("<KeyPress>", self._on_key)
        self.root.bind("<KeyRelease>", self._on_key)
        self.root.bind("<FocusOut>", lambda e: self._release_keys())
        c.focus_set()

        self.conn.start(self._on_frame, self._on_message, self._on_closed)
        self.root.update_idletasks()
        self.conn.start_stream(monitor=0, quality=QUALITY[self.q_var.get()], fps=20,
                               maxw=max(320, c.winfo_width()), maxh=max(240, c.winfo_height()))
        self._last_stat = time.time()
        self._tick()

    # ------------------------------------------------------- network events
    def _on_frame(self, jpeg):            # reader thread
        img = Image.open(io.BytesIO(jpeg))
        img.load()
        with self.frame_lock:
            self.pending = img
            self.unacked += 1
            self.stat_frames += 1
            self.stat_bytes += len(jpeg)

    def _on_message(self, m):             # reader thread
        t = m.get("t")
        if t == "cur":
            self.cursor = (m["x"], m["y"]) if m.get("v") else None
        elif t == "pong":
            self.latency = (time.time() - m.get("ts", 0)) * 1000
        elif t == "status":
            self.status_msg = m.get("msg", "")

    def _on_closed(self, err):            # reader thread
        if err is not None:
            self.root.after(0, self.show_connect, "Connection lost: %s" % err)

    def _tick(self):
        if not self.viewer:
            return
        with self.frame_lock:
            img, self.pending = self.pending, None
            acks, self.unacked = (self.unacked, 0) if img is not None else (0, self.unacked)
        if img is not None:
            self._draw(img)
            for _ in range(acks):
                self.conn.ack()
        self._draw_cursor()
        self.canvas.itemconfigure(self.msg_item, text=self.status_msg)
        now = time.time()
        if now - self._last_stat >= 1.0:
            dt = now - self._last_stat
            lat = " | %d ms" % self.latency if self.latency is not None else ""
            self.stats.configure(text="%.0f fps | %.0f KB/s%s" % (
                self.stat_frames / dt, self.stat_bytes / dt / 1024, lat))
            self.stat_frames = self.stat_bytes = 0
            self._last_stat = now
            self.conn.ping(now)
        self.root.after(8, self._tick)

    def _draw(self, img):
        cw, ch = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        self.remote_size = img.size
        s = min(cw / img.width, ch / img.height)
        w, h = max(1, int(img.width * s)), max(1, int(img.height * s))
        if (w, h) != img.size:
            img = img.resize((w, h), Image.BILINEAR)
        x, y = (cw - w) // 2, (ch - h) // 2
        self.img_box = (x, y, w, h)
        self.photo = ImageTk.PhotoImage(img)
        self.canvas.itemconfigure(self.img_item, image=self.photo)
        self.canvas.coords(self.img_item, x, y)

    def _draw_cursor(self):
        if self.cursor is None or self.mouse_inside:
            self.canvas.itemconfigure(self.cur_item, state="hidden")
            return
        x0, y0, w, h = self.img_box
        x, y = x0 + self.cursor[0] * w, y0 + self.cursor[1] * h
        self.canvas.coords(self.cur_item, x, y, x, y + 16, x + 4, y + 12, x + 7, y + 18,
                           x + 9, y + 17, x + 6, y + 11, x + 11, y + 11)
        self.canvas.itemconfigure(self.cur_item, state="normal")
        self.canvas.tag_raise(self.cur_item)

    # ---------------------------------------------------------- user input
    def _norm(self, e):
        x0, y0, w, h = self.img_box
        return (min(1.0, max(0.0, (e.x - x0) / w)), min(1.0, max(0.0, (e.y - y0) / h)))

    def _set_inside(self, v):
        self.mouse_inside = v

    def _on_motion(self, e):
        self.conn.move(*self._norm(e))

    def _on_button(self, e, b, down):
        self.canvas.focus_set()
        self.conn.button(b, down, *self._norm(e))

    def _on_key(self, e):
        code = key_code(e)
        if not code or not self.conn:
            return "break"
        down = e.type == tk.EventType.KeyPress
        self.conn.key(code, down)
        (self.keys_down.add if down else self.keys_down.discard)(code)
        return "break"

    def _release_keys(self):
        for c in list(self.keys_down):
            self.conn.key(c, False)
        self.keys_down.clear()

    def _on_resize(self, e):
        if self._resize_job:
            self.root.after_cancel(self._resize_job)
        self._resize_job = self.root.after(300, lambda: self.conn and self.conn.settings(
            maxw=max(320, e.width), maxh=max(240, e.height)))

    def paste_text(self):
        try:
            s = self.root.clipboard_get()
        except tk.TclError:
            return
        if s:
            self.conn.text(s[:2000])

    def toggle_fullscreen(self):
        self.fullscreen = not self.fullscreen
        self.root.attributes("-fullscreen", self.fullscreen)

    def disconnect(self):
        if self.conn:
            self._release_keys()
        self.root.title(APP_NAME)
        self.show_connect()

    def run(self):
        self.root.mainloop()
        if self.conn:
            self.conn.close()


if __name__ == "__main__":
    ClientApp().run()
