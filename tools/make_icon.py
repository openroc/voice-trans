"""生成托盘图标 vt/assets/vt.ico。

纯 stdlib(手搓 PNG + ICO 容器), 不引 Pillow。画一个圆角蓝底 + 白色麦克风。

    .venv\\Scripts\\python.exe tools\\make_icon.py

改完重跑即可; 结果提交进仓库, 运行时不需要这个脚本。
"""
import math
import os
import struct
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "vt", "assets", "vt.ico")

SIZES = [16, 24, 32, 48, 64, 256]

BG_TOP = (0x2f, 0x81, 0xf7)
BG_BOTTOM = (0x09, 0x69, 0xda)
FG = (0xff, 0xff, 0xff)

SS = 4          # 每像素 4x4 超采样(抗锯齿)


def _rounded_bg(x, y):
    m, rad = 0.055, 0.21
    x0, x1, y0, y1 = m, 1 - m, m, 1 - m
    if not (x0 <= x <= x1 and y0 <= y <= y1):
        return False
    cx = min(max(x, x0 + rad), x1 - rad)
    cy = min(max(y, y0 + rad), y1 - rad)
    return (x - cx) ** 2 + (y - cy) ** 2 <= rad * rad


def _mic(x, y, lw):
    """麦克风: 胶囊 + U 形支架 + 竖杆 + 底座."""
    r = 0.105
    # 胶囊主体
    if abs(x - 0.5) <= r and 0.215 <= y <= 0.525:
        if 0.215 + r <= y <= 0.525 - r:
            return True
        cy = 0.215 + r if y < 0.215 + r else 0.525 - r
        if (x - 0.5) ** 2 + (y - cy) ** 2 <= r * r:
            return True
    # U 形支架: 圆心在胶囊底部, 只画下半圈
    d = math.hypot(x - 0.5, y - 0.505)
    if y >= 0.50 and 0.165 - lw / 2 <= d <= 0.165 + lw / 2:
        return True
    # 竖杆
    if abs(x - 0.5) <= lw / 2 and 0.655 <= y <= 0.770:
        return True
    # 底座
    if 0.395 <= x <= 0.605 and abs(y - 0.770) <= lw / 2:
        return True
    return False


def render(size):
    """-> RGAP bytes"""
    px = bytearray(size * size * 4)
    lw = 0.037 if size >= 32 else 0.055      # 小图标上加粗, 否则糊成一团
    for py in range(size):
        for pxi in range(size):
            cov_bg = 0
            cov_fg = 0
            for sy in range(SS):
                for sx in range(SS):
                    x = (pxi + (sx + 0.5) / SS) / size
                    y = (py + (sy + 0.5) / SS) / size
                    if not _rounded_bg(x, y):
                        continue
                    cov_bg += 1
                    if _mic(x, y, lw):
                        cov_fg += 1
            n = SS * SS
            if cov_bg == 0:
                continue
            ab = cov_bg / n
            af = cov_fg / n
            t = py / max(size - 1, 1)
            br = round(BG_TOP[0] + (BG_BOTTOM[0] - BG_TOP[0]) * t)
            bg_ = round(BG_TOP[1] + (BG_BOTTOM[1] - BG_TOP[1]) * t)
            bb = round(BG_TOP[2] + (BG_BOTTOM[2] - BG_TOP[2]) * t)
            # 前景白色盖在背景上: alpha 取前景覆盖, 颜色混一下
            fr = round(br + (FG[0] - br) * (af / ab))
            fg_ = round(bg_ + (FG[1] - bg_) * (af / ab))
            fb = round(bb + (FG[2] - bb) * (af / ab))
            o = (py * size + pxi) * 4
            px[o] = fr
            px[o + 1] = fg_
            px[o + 2] = fb
            px[o + 3] = round(ab * 255)
    return bytes(px)


def png_bytes(size, rgba):
    raw = b"".join(b"\x00" + rgba[y * size * 4:(y + 1) * size * 4]
                   for y in range(size))

    def chunk(tag, data):
        body = tag + data
        return (struct.pack(">I", len(data)) + body
                + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def build_ico(images):
    """images: [(size, png_bytes)] -> ICO bytes(目录 + 各图)"""
    n = len(images)
    head = struct.pack("<HHH", 0, 1, n)
    offset = 6 + 16 * n
    entries, blobs = b"", b""
    for size, blob in images:
        entries += struct.pack("<BBBBHHII", size if size < 256 else 0,
                               size if size < 256 else 0, 0, 0, 1, 32,
                               len(blob), offset)
        blobs += blob
        offset += len(blob)
    return head + entries + blobs


def main():
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    imgs = [(s, png_bytes(s, render(s))) for s in SIZES]
    data = build_ico(imgs)
    with open(OUT, "wb") as f:
        f.write(data)
    print(f"已生成 {OUT}  ({len(data)} 字节, 尺寸 {SIZES})")


if __name__ == "__main__":
    main()
