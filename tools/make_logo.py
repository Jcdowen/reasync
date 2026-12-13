"""Draw the ReaSync logo (two sync arrows around audio bars, on a dark rounded square) and put it
everywhere it lives:  python3 tools/make_logo.py
  ReaSync/reasync_logo.png   64 px (launcher, ReaSync.lua)
  ReaSync/reasync.ico        16-256 px (Windows shortcuts, Apps list)
  reasync_web.py             LOGO32 / LOGO64 (dashboard)
  reasync_discord.py         LOGO_PNG_B64, 512 px (Discord app icon and bot picture)
Then run tools/embed.py to put the PNG inside ReaSync.lua. Standard library only."""
import base64, math, os, re, struct, sys, zlib

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(REPO, "ReaSync")

BG = (31, 41, 55)          # slate
RING = (242, 95, 92)       # coral
BARS = (245, 247, 250)     # near white


def _in_tri(px, py, a, b, c):
    def s(p1, p2, x, y):
        return (x - p2[0]) * (p1[1] - p2[1]) - (p1[0] - p2[0]) * (y - p2[1])
    d1, d2, d3 = s(a, b, px, py), s(b, c, px, py), s(c, a, px, py)
    return not ((d1 < 0 or d2 < 0 or d3 < 0) and (d1 > 0 or d2 > 0 or d3 > 0))


def _shapes():
    """(kind, test) pairs in unit coordinates, x right and y up, painted in order."""
    R, T = 0.30, 0.075
    arrows = []
    for start, end in ((30, 150), (210, 330)):
        a = math.radians(end)
        px, py = 0.5 + R * math.cos(a), 0.5 + R * math.sin(a)
        tx, ty = -math.sin(a), math.cos(a)          # direction of travel (counter-clockwise)
        rx, ry = math.cos(a), math.sin(a)           # outwards
        h, w = 0.13, 0.105
        arrows.append(((px + tx * h, py + ty * h), (px + rx * w, py + ry * w), (px - rx * w, py - ry * w)))

    def ring(x, y):
        dx, dy = x - 0.5, y - 0.5
        if abs(math.hypot(dx, dy) - R) > T / 2:
            return any(_in_tri(x, y, *t) for t in arrows)
        ang = math.degrees(math.atan2(dy, dx)) % 360
        return 30 <= ang <= 150 or 210 <= ang <= 330 or any(_in_tri(x, y, *t) for t in arrows)

    heights = (0.09, 0.17, 0.25, 0.17, 0.09)
    W, GAP = 0.042, 0.064

    def bars(x, y):
        for i, hgt in enumerate(heights):
            cx = 0.5 + (i - 2) * GAP
            if abs(x - cx) <= W / 2 and abs(y - 0.5) <= hgt / 2:
                return True
            for cy in (0.5 - hgt / 2, 0.5 + hgt / 2):          # round ends
                if math.hypot(x - cx, y - cy) <= W / 2:
                    return True
        return False

    def square(x, y):
        m, r = 0.04, 0.22
        qx, qy = abs(x - 0.5) - (0.5 - m - r), abs(y - 0.5) - (0.5 - m - r)
        return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) <= r

    return [(BG, square), (RING, ring), (BARS, bars)]


def render(size):
    """RGBA rows, anti-aliased by supersampling."""
    ss = 4 if size <= 256 else 2
    shapes = _shapes()
    rows = []
    for py in range(size):
        row = bytearray()
        for px in range(size):
            acc = [0.0, 0.0, 0.0, 0.0]
            for sy in range(ss):
                for sx in range(ss):
                    x = (px + (sx + 0.5) / ss) / size
                    y = 1 - (py + (sy + 0.5) / ss) / size
                    col = None
                    for c, test in shapes:
                        if test(x, y):
                            col = c
                    if col:
                        acc[0] += col[0]; acc[1] += col[1]; acc[2] += col[2]; acc[3] += 1
            n = ss * ss
            a = acc[3] / n
            if acc[3]:
                row += bytes((round(acc[0] / acc[3]), round(acc[1] / acc[3]), round(acc[2] / acc[3]), round(a * 255)))
            else:
                row += b"\0\0\0\0"
        rows.append(bytes(row))
    return rows


def png(size) -> bytes:
    rows = render(size)
    raw = b"".join(b"\0" + r for r in rows)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def ico(images) -> bytes:
    """An .ico of PNG images (Windows Vista and later)."""
    head = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    dirs, data = b"", b""
    for size, img in images:
        dirs += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(img), offset + len(data))
        data += img
    return head + dirs + data


def replace(path, pattern, text):
    s = open(path, encoding="utf-8").read()
    s2, n = re.subn(pattern, lambda m: text, s, count=1, flags=re.S | re.M)
    assert n == 1, f"{path}: {pattern} not found"
    open(path, "w", encoding="utf-8", newline="").write(s2)


if __name__ == "__main__":
    pngs = {}
    for size in (16, 24, 32, 48, 64, 128, 256, 512):
        pngs[size] = png(size)
        print(f"drew {size} px", file=sys.stderr)
    open(os.path.join(APP, "reasync_logo.png"), "wb").write(pngs[64])
    open(os.path.join(APP, "reasync.ico"), "wb").write(ico([(s, pngs[s]) for s in (16, 24, 32, 48, 64, 128, 256)]))
    b = lambda s: base64.b64encode(pngs[s]).decode()
    web = os.path.join(APP, "reasync_web.py")
    replace(web, r'^LOGO32 = "[^"]*"', f'LOGO32 = "{b(32)}"')
    replace(web, r'^LOGO64 = "[^"]*"', f'LOGO64 = "{b(64)}"')
    big = b(512)
    lines = "\n".join(f'    "{big[i:i + 100]}"' for i in range(0, len(big), 100))
    replace(os.path.join(APP, "reasync_discord.py"), r'^LOGO_PNG_B64 = \(\n.*?\n\)', f"LOGO_PNG_B64 = (\n{lines}\n)")
    print("wrote reasync_logo.png, reasync.ico, the dashboard's and Discord's copies - now run tools/embed.py")
