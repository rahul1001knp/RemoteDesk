"""Mouse / keyboard injection.

Windows: user32 SendInput via ctypes (no extra packages).
Linux/X11: XTest via ctypes (used for local testing; also works on Linux desktops).
Keys arrive as browser `KeyboardEvent.code` strings, e.g. "KeyA", "ArrowLeft".
"""
import ctypes
import sys

IS_WINDOWS = sys.platform == "win32"


def make_backend():
    if IS_WINDOWS:
        return WindowsInput()
    return X11Input()


# =========================================================================
# Windows
# =========================================================================
if IS_WINDOWS:
    from ctypes import wintypes as wt

    # Must happen before any capture so mouse coords == screenshot pixels.
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor aware
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ULONG_PTR = ctypes.c_size_t

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                    ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                    ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]

    user32.SendInput.argtypes = (wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = wt.UINT
    user32.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
    user32.GetCursorPos.argtypes = (ctypes.POINTER(wt.POINT),)
    user32.MapVirtualKeyW.argtypes = (wt.UINT, wt.UINT)
    user32.MapVirtualKeyW.restype = wt.UINT

    INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
    KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x1, 0x2, 0x4
    MOUSE_BTN = {0: (0x0002, 0x0004), 1: (0x0020, 0x0040), 2: (0x0008, 0x0010)}
    MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000

    # code -> (virtual key, extended?)
    VK = {}
    for i in range(26):
        VK["Key" + chr(65 + i)] = (0x41 + i, False)
    for i in range(10):
        VK["Digit%d" % i] = (0x30 + i, False)
        VK["Numpad%d" % i] = (0x60 + i, False)
    for i in range(1, 25):
        VK["F%d" % i] = (0x6F + i, False)
    VK.update({
        "Enter": (0x0D, False), "NumpadEnter": (0x0D, True), "Escape": (0x1B, False),
        "Backspace": (0x08, False), "Tab": (0x09, False), "Space": (0x20, False),
        "ShiftLeft": (0xA0, False), "ShiftRight": (0xA1, False),
        "ControlLeft": (0xA2, False), "ControlRight": (0xA3, True),
        "AltLeft": (0xA4, False), "AltRight": (0xA5, True),
        "MetaLeft": (0x5B, True), "MetaRight": (0x5C, True), "OSLeft": (0x5B, True),
        "ContextMenu": (0x5D, True), "CapsLock": (0x14, False), "NumLock": (0x90, True),
        "ScrollLock": (0x91, False), "Pause": (0x13, False), "PrintScreen": (0x2C, True),
        "Insert": (0x2D, True), "Delete": (0x2E, True), "Home": (0x24, True),
        "End": (0x23, True), "PageUp": (0x21, True), "PageDown": (0x22, True),
        "ArrowLeft": (0x25, True), "ArrowUp": (0x26, True),
        "ArrowRight": (0x27, True), "ArrowDown": (0x28, True),
        "Minus": (0xBD, False), "Equal": (0xBB, False), "BracketLeft": (0xDB, False),
        "BracketRight": (0xDD, False), "Backslash": (0xDC, False), "Semicolon": (0xBA, False),
        "Quote": (0xDE, False), "Backquote": (0xC0, False), "Comma": (0xBC, False),
        "Period": (0xBE, False), "Slash": (0xBF, False), "IntlBackslash": (0xE2, False),
        "NumpadMultiply": (0x6A, False), "NumpadAdd": (0x6B, False),
        "NumpadSubtract": (0x6D, False), "NumpadDecimal": (0x6E, False),
        "NumpadDivide": (0x6F, True),
        "AudioVolumeMute": (0xAD, True), "AudioVolumeDown": (0xAE, True),
        "AudioVolumeUp": (0xAF, True), "MediaPlayPause": (0xB3, True),
        "MediaTrackNext": (0xB0, True), "MediaTrackPrevious": (0xB1, True),
    })

    def _send(*inputs):
        arr = (INPUT * len(inputs))(*inputs)
        user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))

    def _mouse(flags, data=0):
        return INPUT(type=INPUT_MOUSE,
                     mi=MOUSEINPUT(0, 0, data & 0xFFFFFFFF, flags, 0, 0))

    def _key(vk, scan, flags):
        return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(vk, scan, flags, 0, 0))

    class WindowsInput:
        name = "windows-sendinput"

        def keep_awake(self):
            # ES_CONTINUOUS | ES_SYSTEM_REQUIRED: stop the PC from sleeping
            # while the agent runs (the display may still turn off).
            kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)

        def move(self, x, y):
            user32.SetCursorPos(int(x), int(y))

        def button(self, b, down):
            d, u = MOUSE_BTN.get(b, MOUSE_BTN[0])
            _send(_mouse(d if down else u))

        def wheel(self, dx, dy):
            if dy:
                _send(_mouse(MOUSEEVENTF_WHEEL, int(dy)))
            if dx:
                _send(_mouse(MOUSEEVENTF_HWHEEL, int(dx)))

        def key(self, code, down):
            ent = VK.get(code)
            if not ent:
                return False
            vk, ext = ent
            flags = (KEYEVENTF_EXTENDEDKEY if ext else 0) | (0 if down else KEYEVENTF_KEYUP)
            _send(_key(vk, user32.MapVirtualKeyW(vk, 0), flags))
            return True

        def text(self, s):
            for ch in s:
                if ch == "\n":
                    self.key("Enter", True); self.key("Enter", False); continue
                if ch == "\t":
                    self.key("Tab", True); self.key("Tab", False); continue
                units = ch.encode("utf-16-le")
                for i in range(0, len(units), 2):
                    u = int.from_bytes(units[i:i + 2], "little")
                    _send(_key(0, u, KEYEVENTF_UNICODE),
                          _key(0, u, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))

        def cursor(self):
            pt = wt.POINT()
            if user32.GetCursorPos(ctypes.byref(pt)):
                return pt.x, pt.y
            return None


# =========================================================================
# Linux / X11 (XTest)
# =========================================================================
X11_KEYSYM = {
    "Enter": "Return", "NumpadEnter": "KP_Enter", "Escape": "Escape",
    "Backspace": "BackSpace", "Tab": "Tab", "Space": "space",
    "ShiftLeft": "Shift_L", "ShiftRight": "Shift_R", "ControlLeft": "Control_L",
    "ControlRight": "Control_R", "AltLeft": "Alt_L", "AltRight": "Alt_R",
    "MetaLeft": "Super_L", "MetaRight": "Super_R", "CapsLock": "Caps_Lock",
    "Insert": "Insert", "Delete": "Delete", "Home": "Home", "End": "End",
    "PageUp": "Prior", "PageDown": "Next", "ArrowLeft": "Left", "ArrowUp": "Up",
    "ArrowRight": "Right", "ArrowDown": "Down", "Minus": "minus", "Equal": "equal",
    "BracketLeft": "bracketleft", "BracketRight": "bracketright",
    "Backslash": "backslash", "Semicolon": "semicolon", "Quote": "apostrophe",
    "Backquote": "grave", "Comma": "comma", "Period": "period", "Slash": "slash",
    "PrintScreen": "Print", "ContextMenu": "Menu",
}


class X11Input:
    name = "x11-xtest"

    def __init__(self):
        self.x = ctypes.CDLL("libX11.so.6")
        self.xt = ctypes.CDLL("libXtst.so.6")
        self.x.XOpenDisplay.restype = ctypes.c_void_p
        self.x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.x.XDefaultRootWindow.restype = ctypes.c_ulong
        self.x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        self.x.XStringToKeysym.restype = ctypes.c_ulong
        self.x.XStringToKeysym.argtypes = [ctypes.c_char_p]
        self.x.XKeysymToKeycode.restype = ctypes.c_ubyte
        self.x.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self.x.XFlush.argtypes = [ctypes.c_void_p]
        for f in ("XTestFakeMotionEvent", "XTestFakeButtonEvent", "XTestFakeKeyEvent"):
            getattr(self.xt, f).argtypes = None
        self.dpy = self.x.XOpenDisplay(None)
        if not self.dpy:
            raise RuntimeError("Cannot open X display (is DISPLAY set?)")
        self.root = self.x.XDefaultRootWindow(self.dpy)
        self._wheel_acc = [0.0, 0.0]

    def keep_awake(self):
        pass

    def _flush(self):
        self.x.XFlush(ctypes.c_void_p(self.dpy))

    def move(self, x, y):
        self.xt.XTestFakeMotionEvent(ctypes.c_void_p(self.dpy), -1, int(x), int(y), ctypes.c_ulong(0))
        self._flush()

    def _btn(self, n, down):
        self.xt.XTestFakeButtonEvent(ctypes.c_void_p(self.dpy), n, 1 if down else 0, ctypes.c_ulong(0))

    def button(self, b, down):
        self._btn({0: 1, 1: 2, 2: 3}.get(b, 1), down)
        self._flush()

    def wheel(self, dx, dy):
        # Windows units: 120 per notch, positive dy = scroll up
        for axis, val, pos, neg in ((1, dy, 4, 5), (0, dx, 7, 6)):
            self._wheel_acc[axis] += val
            while abs(self._wheel_acc[axis]) >= 120:
                s = 1 if self._wheel_acc[axis] > 0 else -1
                n = pos if s > 0 else neg
                self._btn(n, True); self._btn(n, False)
                self._wheel_acc[axis] -= 120 * s
        self._flush()

    def _keycode(self, name):
        ks = self.x.XStringToKeysym(name.encode())
        return self.x.XKeysymToKeycode(ctypes.c_void_p(self.dpy), ks) if ks else 0

    def key(self, code, down):
        if code.startswith("Key") and len(code) == 4:
            name = code[3].lower()
        elif code.startswith("Digit"):
            name = code[5:]
        elif code.startswith("F") and code[1:].isdigit():
            name = code
        else:
            name = X11_KEYSYM.get(code)
        kc = self._keycode(name) if name else 0
        if not kc:
            return False
        self.xt.XTestFakeKeyEvent(ctypes.c_void_p(self.dpy), kc, 1 if down else 0, ctypes.c_ulong(0))
        self._flush()
        return True

    def text(self, s):
        for ch in s:
            if ch == "\n":
                name = "Return"
            elif ch == " ":
                name = "space"
            else:
                name = ch if ch.isalnum() and ord(ch) < 128 else "U%04X" % ord(ch)
            kc = self._keycode(name)
            if kc:
                shift = ch.isupper()
                skc = self._keycode("Shift_L")
                d = ctypes.c_void_p(self.dpy)
                if shift:
                    self.xt.XTestFakeKeyEvent(d, skc, 1, ctypes.c_ulong(0))
                self.xt.XTestFakeKeyEvent(d, kc, 1, ctypes.c_ulong(0))
                self.xt.XTestFakeKeyEvent(d, kc, 0, ctypes.c_ulong(0))
                if shift:
                    self.xt.XTestFakeKeyEvent(d, skc, 0, ctypes.c_ulong(0))
        self._flush()

    def cursor(self):
        r, c = ctypes.c_ulong(), ctypes.c_ulong()
        rx, ry, wx, wy = (ctypes.c_int() for _ in range(4))
        m = ctypes.c_uint()
        ok = self.x.XQueryPointer(ctypes.c_void_p(self.dpy), ctypes.c_ulong(self.root),
                                  ctypes.byref(r), ctypes.byref(c), ctypes.byref(rx),
                                  ctypes.byref(ry), ctypes.byref(wx), ctypes.byref(wy),
                                  ctypes.byref(m))
        return (rx.value, ry.value) if ok else None
