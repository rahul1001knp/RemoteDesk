"""RemoteDesk Host - the app you install on the laptop you want to control.

Shows a small window (status, addresses to connect to, connected devices),
sits in the system tray, and can start automatically with Windows.
Flags:  --minimized   start hidden in the tray (used by auto-start)
"""
import logging
import logging.handlers
import os
import socket
import sys
import threading
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import rdproto as P
import host_server as H

APP_NAME = "RemoteDesk Host"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "RemoteDeskHost"


# ------------------------------------------------------------------ helpers
def setup_logging():
    path = os.path.join(P.app_data_dir(), "host.log")
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    if sys.stderr:
        root.addHandler(logging.StreamHandler())


def local_addresses():
    """IPv4 addresses of this PC; Tailscale ones (100.64.0.0/10) first."""
    addrs = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addrs.add(info[4][0])
    except OSError:
        pass
    try:  # primary LAN address (no packets are actually sent)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        addrs.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    addrs.discard("127.0.0.1")

    def is_tailscale(a):
        p = [int(x) for x in a.split(".")]
        return p[0] == 100 and 64 <= p[1] <= 127
    out = [(a, "Tailscale - works from anywhere") for a in sorted(addrs) if is_tailscale(a)]
    out += [(a, "Local network (same Wi-Fi)") for a in sorted(addrs) if not is_tailscale(a)]
    return out


def launch_command():
    if getattr(sys, "frozen", False):
        return '"%s" --minimized' % sys.executable
    pyw = sys.executable.replace("python.exe", "pythonw.exe")
    return '"%s" "%s" --minimized' % (pyw, os.path.abspath(__file__))


def autostart_enabled():
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_VALUE)
            return True
    except OSError:
        return False


def set_autostart(on):
    if sys.platform != "win32":
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_VALUE, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_VALUE)
            except OSError:
                pass


def make_icon_image(size=64):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 64
    d.rounded_rectangle([4 * s, 8 * s, 60 * s, 46 * s], radius=6 * s, fill=(37, 99, 235))
    d.rectangle([10 * s, 14 * s, 54 * s, 40 * s], fill=(219, 234, 254))
    d.rectangle([26 * s, 46 * s, 38 * s, 54 * s], fill=(37, 99, 235))
    d.rounded_rectangle([16 * s, 54 * s, 48 * s, 59 * s], radius=2 * s, fill=(37, 99, 235))
    return img


def ask_new_password(parent):
    while True:
        p1 = simpledialog.askstring(APP_NAME, "Choose a password for remote access\n"
                                    "(at least 8 characters):", show="*", parent=parent)
        if p1 is None:
            return None
        if len(p1) < 8:
            messagebox.showwarning(APP_NAME, "Use at least 8 characters.", parent=parent)
            continue
        p2 = simpledialog.askstring(APP_NAME, "Type the password again:", show="*", parent=parent)
        if p2 is None:
            return None
        if p1 == p2:
            return p1
        messagebox.showwarning(APP_NAME, "Passwords didn't match.", parent=parent)


# ---------------------------------------------------------------------- app
class HostApp:
    def __init__(self, start_hidden):
        self.cfg_path, self.cfg = H.load_host_config()
        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry("480x620")
        self.root.minsize(440, 560)
        try:
            from PIL import ImageTk
            self._icon = ImageTk.PhotoImage(make_icon_image(32))
            self.root.iconphoto(True, self._icon)
        except Exception:
            pass
        self.tray = None
        self.server = None
        self._dirty = threading.Event()
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self.hide)

        if "key" not in self.cfg:
            self.root.deiconify()
            pw = ask_new_password(self.root)
            if not pw:
                self.root.destroy()
                sys.exit(0)
            H.set_password(self.cfg, pw)
            P.save_json(self.cfg_path, self.cfg)
            if sys.platform == "win32" and messagebox.askyesno(
                    APP_NAME, "Start RemoteDesk Host automatically when you sign in to Windows?"):
                set_autostart(True)
                self.autostart_var.set(True)

        self.start_server()
        self.start_tray()
        if start_hidden:
            self.hide()
        self.root.after(500, self._poll)

    # -------------------------------------------------------------- layout
    def _build_ui(self):
        pad = {"padx": 12, "pady": 3}
        f = ttk.Frame(self.root, padding=8)
        f.pack(fill="both", expand=True)

        idrow = ttk.Frame(f)
        idrow.pack(fill="x", **pad)
        ttk.Label(idrow, text="Laptop ID:", font=("Segoe UI", 11)).pack(side="left")
        self.id_label = ttk.Label(idrow, text="", font=("Segoe UI", 18, "bold"), foreground="#1d4ed8")
        self.id_label.pack(side="left", padx=8)
        ttk.Button(idrow, text="Copy", width=6, command=self._copy_id).pack(side="right")
        self.relay_label = ttk.Label(f, text="", wraplength=420)
        self.relay_label.pack(anchor="w", **pad)
        self.status = ttk.Label(f, text="Starting...", font=("Segoe UI", 10, "bold"))
        self.status.pack(anchor="w", **pad)

        rf = ttk.LabelFrame(f, text="Internet access (your relay server)", padding=8)
        rf.pack(fill="x", padx=12, pady=6)
        ttk.Label(rf, text="Relay address (IP:port)").grid(row=0, column=0, sticky="w")
        self.relay_var = tk.StringVar(value=self.cfg.get("relay", ""))
        ttk.Entry(rf, textvariable=self.relay_var, width=26).grid(row=0, column=1, sticky="we", padx=6, pady=2)
        ttk.Label(rf, text="Relay key").grid(row=1, column=0, sticky="w")
        self.relay_key_var = tk.StringVar(value=self.cfg.get("relay_key", ""))
        ttk.Entry(rf, textvariable=self.relay_key_var, width=26, show="*").grid(row=1, column=1, sticky="we", padx=6, pady=2)
        ttk.Button(rf, text="Save", command=self._save_relay).grid(row=0, column=2, rowspan=2, padx=4)
        rf.columnconfigure(1, weight=1)

        ttk.Label(f, text="Direct connection (same Wi-Fi / Tailscale):").pack(anchor="w", **pad)
        self.addr_box = tk.Text(f, height=3, width=48, relief="flat", font=("Consolas", 9))
        self.addr_box.pack(fill="x", **pad)

        ttk.Label(f, text="Connected devices:").pack(anchor="w", **pad)
        self.clients_box = tk.Listbox(f, height=3)
        self.clients_box.pack(fill="x", **pad)

        self.autostart_var = tk.BooleanVar(value=autostart_enabled())
        cb = ttk.Checkbutton(f, text="Start with Windows", variable=self.autostart_var,
                             command=lambda: set_autostart(self.autostart_var.get()))
        cb.pack(anchor="w", **pad)
        if sys.platform != "win32":
            cb.state(["disabled"])
        self.awake_var = tk.BooleanVar(value=self.cfg.get("keep_awake", True))
        ttk.Checkbutton(f, text="Keep this PC awake (needed for remote access)",
                        variable=self.awake_var, command=self._save_awake).pack(anchor="w", **pad)

        row = ttk.Frame(f)
        row.pack(fill="x", pady=8, padx=8)
        ttk.Button(row, text="Change password", command=self.change_password).pack(side="left", padx=4)
        ttk.Button(row, text="Disconnect all", command=lambda: self.server and
                   self.server.disconnect_all()).pack(side="left", padx=4)
        ttk.Button(row, text="Quit", command=self.quit).pack(side="right", padx=4)

    def _copy_id(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.cfg.get("host_id", ""))

    def _save_relay(self):
        relay = self.relay_var.get().strip()
        if relay:
            try:
                P.split_hostport(relay, P.RELAY_DEFAULT_PORT)
            except ValueError:
                messagebox.showwarning(APP_NAME, "Use the form  IP:port  e.g. 140.238.1.2:443")
                return
        self.cfg["relay"] = relay
        self.cfg["relay_key"] = self.relay_key_var.get().strip()
        P.save_json(self.cfg_path, self.cfg)
        if self.server:
            self.server.restart_relay()

    def _refresh_status(self):
        self.id_label.configure(text=P.format_id(self.cfg.get("host_id", "")))
        st = self.server.relay_status if self.server else ""
        color = "#15803d" if st.startswith("Online") else ("#64748b" if st == "Not set up" else "#b91c1c")
        self.relay_label.configure(text="Internet: " + st, foreground=color)

    def _save_awake(self):
        self.cfg["keep_awake"] = bool(self.awake_var.get())
        P.save_json(self.cfg_path, self.cfg)
        messagebox.showinfo(APP_NAME, "Takes effect next time the app starts.")

    def refresh_addresses(self):
        port = self.cfg["port"]
        if not self.cfg.get("allow_direct", True):
            lines = ["Direct connections are turned off."]
        else:
            lines = ["%s:%s    (%s)" % (a, port, why) for a, why in local_addresses()]
            lines.append("PC name: %s" % socket.gethostname())
        self.addr_box.configure(state="normal")
        self.addr_box.delete("1.0", "end")
        self.addr_box.insert("1.0", "\n".join(lines))
        self.addr_box.configure(state="disabled")

    # ------------------------------------------------------------- server
    def start_server(self):
        self.server = H.HostServer(self.cfg, on_change=self._dirty.set,
                                   save_config=lambda: P.save_json(self.cfg_path, self.cfg))
        try:
            self.server.start()
        except OSError as e:
            messagebox.showerror(APP_NAME, "Could not listen on port %s.\nIs RemoteDesk Host "
                                 "already running?\n\n%s" % (self.cfg["port"], e))
            self.root.destroy()
            sys.exit(1)
        self.status.configure(text="Running - waiting for connections")
        self.refresh_addresses()
        self._refresh_status()

    def _poll(self):
        if self._dirty.is_set():
            self._dirty.clear()
            self._refresh_status()
            clients = self.server.clients()
            self.clients_box.delete(0, "end")
            for c in clients:
                self.clients_box.insert("end", c)
            self.status.configure(text=("%d device(s) connected" % len(clients)) if clients
                                  else "Running - waiting for connections")
            if self.tray:
                self.tray.title = "%s - %d connected" % (APP_NAME, len(clients))
        self.root.after(500, self._poll)

    def change_password(self):
        pw = ask_new_password(self.root)
        if pw:
            H.set_password(self.cfg, pw)
            P.save_json(self.cfg_path, self.cfg)
            messagebox.showinfo(APP_NAME, "Password changed. Devices will need the new "
                                "password next time they connect.")

    # --------------------------------------------------------------- tray
    def start_tray(self):
        try:
            import pystray
        except ImportError:
            return
        menu = pystray.Menu(
            pystray.MenuItem("Open", lambda: self.root.after(0, self.show), default=True),
            pystray.MenuItem("Quit", lambda: self.root.after(0, self.quit)))
        self.tray = pystray.Icon("RemoteDeskHost", make_icon_image(64), APP_NAME, menu)
        threading.Thread(target=self.tray.run, daemon=True).start()

    def show(self):
        self.refresh_addresses()
        self.root.deiconify()
        self.root.lift()

    def hide(self):
        if self.tray:
            self.root.withdraw()   # keeps running in the tray
        else:
            self.root.iconify()

    def quit(self):
        if self.server and self.server.clients() and not messagebox.askyesno(
                APP_NAME, "Devices are connected. Quit anyway?"):
            return
        if self.tray:
            self.tray.stop()
        if self.server:
            self.server.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main():
    setup_logging()
    HostApp(start_hidden="--minimized" in sys.argv).run()


if __name__ == "__main__":
    main()
