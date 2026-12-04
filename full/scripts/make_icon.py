#!/usr/bin/env python3
"""生成 autoCode 应用图标（多尺寸 .ico，无第三方依赖）。

图形是一个圆角蓝色底上的白色 ``</>``，斜杠用琥珀色点出"代码/题目"意味。
所有尺寸都按矢量距离场现场渲染，避免缩放发糊；ICO 使用 32 位 BMP 帧，
兼容 Windows 10/11 的快捷方式与资源管理器。

用法（在 full/ 目录内）::

    python scripts/make_icon.py
    python scripts/make_icon.py --out assets/autocode.ico
    python scripts/make_icon.py --png-preview .tmp/autocode-256.png
"""

from __future__ import annotations

import argparse
import math
import struct
import zlib
from pathlib import Path

SIZES = (16, 32, 48, 256)
BG_TOP = (47, 107, 255)
BG_BOTTOM = (10, 37, 92)
WHITE = (255, 255, 255)
AMBER = (255, 197, 80)

# 归一化坐标（相对画布边长）。两边留 6% 透明边，Windows 图标更像常规软件。
MARGIN = 0.06
RADIUS = 0.22
STROKE = 0.075
SLASH_STROKE = 0.070
LEFT = ((0.37, 0.34), (0.23, 0.50), (0.37, 0.66))
RIGHT = ((0.63, 0.34), (0.77, 0.50), (0.63, 0.66))
SLASH = ((0.565, 0.31), (0.435, 0.69))


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return low if value < low else high if value > high else value


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[float, float, float]:
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t)


def _sd_round_rect(px: float, py: float, cx: float, cy: float, half: float, radius: float) -> float:
    """圆角正方形的有符号距离：内部为负，外部为正。"""
    qx = abs(px - cx) - half + radius
    qy = abs(py - cy) - half + radius
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - radius


def _sd_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    """点到线段的距离。"""
    dx = bx - ax
    dy = by - ay
    length2 = dx * dx + dy * dy
    if length2 == 0:
        return math.hypot(px - ax, py - ay)
    t = _clamp(((px - ax) * dx + (py - ay) * dy) / length2)
    return math.hypot(px - (ax + dx * t), py - (ay + dy * t))


def _coverage(distance: float) -> float:
    """一像素宽的边缘抗锯齿覆盖值。"""
    return _clamp(0.5 - distance)


def _polyline_coverage(px: float, py: float, points: tuple[tuple[float, float], ...], width: float) -> float:
    half = width / 2.0
    best = 0.0
    for (ax, ay), (bx, by) in zip(points, points[1:]):
        cov = _coverage(_sd_segment(px, py, ax, ay, bx, by) - half)
        if cov > best:
            best = cov
    return best


def _render(size: int) -> bytearray:
    """按目标尺寸渲染 RGBA（top-down）像素。"""
    pixels = bytearray(size * size * 4)
    margin = size * MARGIN
    center = size / 2.0
    half = center - margin
    radius = max(1.0, (size - 2.0 * margin) * RADIUS)
    stroke = max(1.0, size * STROKE)
    slash_stroke = max(1.0, size * SLASH_STROKE)

    left = tuple((x * size, y * size) for x, y in LEFT)
    right = tuple((x * size, y * size) for x, y in RIGHT)
    slash = tuple((x * size, y * size) for x, y in SLASH)

    for y in range(size):
        py = y + 0.5
        for x in range(size):
            px = x + 0.5
            bg_cov = _coverage(_sd_round_rect(px, py, center, center, half, radius))
            if bg_cov <= 0:
                continue

            t = _clamp((py - margin) / max(1.0, size - 2.0 * margin))
            red, green, blue = _mix(BG_TOP, BG_BOTTOM, t)

            code_cov = max(
                _polyline_coverage(px, py, left, stroke),
                _polyline_coverage(px, py, right, stroke),
            )
            slash_cov = _polyline_coverage(px, py, slash, slash_stroke)

            # 白色括号在下，琥珀色斜杠在上；两者都在底板上，不改变像素透明度。
            if code_cov > 0:
                red = red * (1.0 - code_cov) + WHITE[0] * code_cov
                green = green * (1.0 - code_cov) + WHITE[1] * code_cov
                blue = blue * (1.0 - code_cov) + WHITE[2] * code_cov
            if slash_cov > 0:
                red = red * (1.0 - slash_cov) + AMBER[0] * slash_cov
                green = green * (1.0 - slash_cov) + AMBER[1] * slash_cov
                blue = blue * (1.0 - slash_cov) + AMBER[2] * slash_cov

            offset = (y * size + x) * 4
            pixels[offset] = round(red)
            pixels[offset + 1] = round(green)
            pixels[offset + 2] = round(blue)
            pixels[offset + 3] = round(bg_cov * 255)
    return pixels


def _dib_frame(rgba: bytearray, size: int) -> bytes:
    """把 RGBA 转成 ICO 使用的 32 位 BMP/DIB 帧（BGRA + 全零 AND 掩码）。"""
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    xor = bytearray(size * size * 4)
    for y in range(size):
        src_y = size - 1 - y
        src = src_y * size * 4
        dst = y * size * 4
        for x in range(size):
            i = src + x * 4
            j = dst + x * 4
            xor[j] = rgba[i + 2]
            xor[j + 1] = rgba[i + 1]
            xor[j + 2] = rgba[i]
            xor[j + 3] = rgba[i + 3]
    mask_row = ((size + 31) // 32) * 4
    mask = bytes(mask_row * size)
    return header + bytes(xor) + mask


def _png_preview(rgba: bytearray, size: int) -> bytes:
    """可选 PNG 预览，方便肉眼检查图标。"""
    raw = bytearray()
    stride = size * 4
    for y in range(size):
        raw.append(0)
        raw.extend(rgba[y * stride : (y + 1) * stride])

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b"")


def build_ico() -> bytes:
    frames = [(size, _dib_frame(_render(size), size)) for size in SIZES]
    directory = bytearray(struct.pack("<HHH", 0, 1, len(frames)))
    offset = 6 + 16 * len(frames)
    for size, data in frames:
        width = 0 if size >= 256 else size
        directory.extend(struct.pack("<BBBBHHII", width, width, 0, 0, 1, 32, len(data), offset))
        offset += len(data)
    return bytes(directory) + b"".join(data for _, data in frames)


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 autoCode 应用图标")
    root = Path(__file__).resolve().parents[1]
    parser.add_argument("--out", type=Path, default=root / "assets" / "autocode.ico")
    parser.add_argument("--png-preview", type=Path, help="另存一张 256px PNG 预览")
    args = parser.parse_args()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(build_ico())
    print(f"icon: {args.out} ({args.out.stat().st_size} bytes)")

    if args.png_preview:
        args.png_preview.parent.mkdir(parents=True, exist_ok=True)
        args.png_preview.write_bytes(_png_preview(_render(256), 256))
        print(f"preview: {args.png_preview}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
