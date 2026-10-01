"""Creates remotedesk.ico for the Windows executables (run by build_windows.bat)."""
from PIL import Image, ImageDraw


def icon(size=256):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size / 64
    d.rounded_rectangle([4 * s, 8 * s, 60 * s, 46 * s], radius=6 * s, fill=(37, 99, 235))
    d.rectangle([10 * s, 14 * s, 54 * s, 40 * s], fill=(219, 234, 254))
    d.rectangle([26 * s, 46 * s, 38 * s, 54 * s], fill=(37, 99, 235))
    d.rounded_rectangle([16 * s, 54 * s, 48 * s, 59 * s], radius=2 * s, fill=(37, 99, 235))
    return img


if __name__ == "__main__":
    icon().save("remotedesk.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (256, 256)])
    print("wrote remotedesk.ico")
