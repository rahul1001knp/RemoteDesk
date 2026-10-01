"""Screen capture + JPEG encoding.

All calls must run on ONE dedicated thread (mss keeps per-thread GDI handles
on Windows), so server.py runs them through a single-worker executor.
"""
import io
import sys
import zlib

from PIL import Image

IS_WINDOWS = sys.platform == "win32"


class Capturer:
    def __init__(self):
        self._sct = None
        self._monitors = None

    # ------------------------------------------------------------------ setup
    def _ensure(self):
        if IS_WINDOWS and self._sct is None:
            import mss  # imported lazily so the module loads anywhere

            self._sct = mss.mss()
            self._monitors = None

    def reset(self):
        """Drop handles (after an error, or when displays change)."""
        try:
            if self._sct is not None:
                self._sct.close()
        except Exception:
            pass
        self._sct = None
        self._monitors = None

    def monitors(self):
        """List of {left, top, width, height} in physical pixels."""
        if self._monitors is None:
            self._ensure()
            if IS_WINDOWS:
                mons = self._sct.monitors[1:]  # [0] is the union of all screens
                self._monitors = [
                    {k: int(m[k]) for k in ("left", "top", "width", "height")}
                    for m in mons
                ]
            else:
                from PIL import ImageGrab

                w, h = ImageGrab.grab().size
                self._monitors = [{"left": 0, "top": 0, "width": w, "height": h}]
        return self._monitors

    # ---------------------------------------------------------------- capture
    def grab(self, index, scale, quality, last_crc):
        """Capture monitor `index`.

        Returns ("same", None, crc) if the screen is unchanged since last_crc,
        ("frame", jpeg_bytes, crc) otherwise.  Raises on failure.
        """
        mons = self.monitors()
        mon = mons[index if 0 <= index < len(mons) else 0]

        if IS_WINDOWS:
            shot = self._sct.grab(mon)
            raw = shot.bgra
            crc = zlib.crc32(raw)
            if crc == last_crc:
                return "same", None, crc
            img = Image.frombytes("RGB", shot.size, raw, "raw", "BGRX")
        else:
            from PIL import ImageGrab

            img = ImageGrab.grab(
                bbox=(mon["left"], mon["top"],
                      mon["left"] + mon["width"], mon["top"] + mon["height"])
            )
            crc = zlib.crc32(img.tobytes())
            if crc == last_crc:
                return "same", None, crc

        if scale < 0.999:
            size = (max(1, int(img.width * scale)), max(1, int(img.height * scale)))
            img = img.resize(size, Image.BILINEAR)

        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=int(quality))
        return "frame", buf.getvalue(), crc
