#!/usr/bin/env python3
"""生成界面壁纸（浅色 / 暗色各一张）。

为什么不用现成的照片：液态玻璃的折射是「把背景按法线位移几像素」，
背景必须有不连续的地方（色带边界、亮线、颗粒）才看得出弯折。纯平滑渐变上
再大的 refraction 也只是整体偏色，看着就是一块半透明塑料片。

当前风格：斜向流动的色带（ribbon）。想换风格只改 build() 里画图那一段。
用法：python3 tools/gen_wallpaper.py app/static
"""
import math
import random
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

W, H = 2560, 1440


def lerp(a, b, t):
    t = max(0.0, min(1.0, t))
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def mix(stops, t):
    """在色标上取色，stops = [(0~1, rgb), ...]"""
    for i in range(len(stops) - 1):
        p0, c0 = stops[i]
        p1, c1 = stops[i + 1]
        if p0 <= t <= p1:
            return lerp(c0, c1, (t - p0) / max(1e-6, p1 - p0))
    return stops[-1][1]


def build(dark: bool) -> Image.Image:
    rnd = random.Random(20261205)

    if dark:
        palette = [(0.00, (8, 26, 30)), (0.20, (22, 56, 66)), (0.40, (34, 86, 92)),
                   (0.60, (74, 96, 78)), (0.80, (120, 104, 62)), (1.00, (40, 34, 26))]
        rim, rim_a = (186, 232, 226), 46
        grain, sigma, base = 0.055, 15, (10, 16, 18)
        glows = [((0.20, 0.18, 0.52), (96, 170, 178), 0.26),
                 ((0.82, 0.82, 0.55), (206, 176, 108), 0.20)]
    else:
        # 浅色放深色正文，壁纸必须真亮
        palette = [(0.00, (186, 226, 226)), (0.20, (206, 236, 226)), (0.40, (232, 240, 214)),
                   (0.60, (250, 240, 206)), (0.80, (252, 246, 232)), (1.00, (234, 242, 238))]
        rim, rim_a = (255, 255, 250), 110
        grain, sigma, base = 0.042, 19, (240, 244, 238)
        glows = [((0.18, 0.18, 0.50), (250, 255, 250), 0.28),
                 ((0.82, 0.82, 0.55), (255, 250, 232), 0.24)]

    im = Image.new("RGB", (W, H), base)
    d = ImageDraw.Draw(im)

    # ── 斜向色带：n 条，边界是两条低频正弦叠加，整体带一点倾角
    n = 7
    tilt = -0.62
    phases = [rnd.uniform(0, 6.28) for _ in range(n + 1)]
    freqs = [rnd.uniform(0.8, 1.5) for _ in range(n + 1)]
    amps = [rnd.uniform(90, 190) for _ in range(n + 1)]

    def edge(k, x):
        u = x / W
        return (H * (k / n) + tilt * (x - W / 2) * (1.0 / n)
                + amps[k] * math.sin(u * math.pi * freqs[k] + phases[k])
                + amps[k] * 0.32 * math.sin(u * math.pi * freqs[k] * 2.7 + phases[k] * 1.7))

    for k in range(n):
        pts = [(x, edge(k, x)) for x in range(0, W + 1, 8)]
        pts += [(x, edge(k + 1, x)) for x in range(W, -1, -8)]
        d.polygon(pts, fill=mix(palette, k / max(1, n - 1)))

    # 每条边界一道细亮线：玻璃边缘经过这里会被明显"掰弯"，是折射的观察点
    for k in range(1, n):
        line = [(x, edge(k, x)) for x in range(0, W + 1, 6)]
        glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(glow).line(line, fill=rim + (rim_a,), width=3, joint="curve")
        glow = glow.filter(ImageFilter.GaussianBlur(2.0))
        im = Image.alpha_composite(im.convert("RGBA"), glow).convert("RGB")

    # 柔光层次
    for (cx, cy, rad), tint, strength in glows:
        g = Image.new("L", (W, H), 0)
        ImageDraw.Draw(g).ellipse(
            [W * cx - W * rad, H * cy - H * rad, W * cx + W * rad, H * cy + H * rad],
            fill=int(255 * strength))
        g = g.filter(ImageFilter.GaussianBlur(150))
        im = Image.composite(Image.new("RGB", (W, H), tint), im, g)

    # 细颗粒：折射位移在高频纹理上表现为"拖影"
    noise = Image.effect_noise((W, H), sigma).convert("L").filter(ImageFilter.GaussianBlur(0.5))
    im = Image.blend(im, Image.merge("RGB", (noise, noise, noise)), grain)
    if dark:
        # 暗色最后整体压一档：面板里是白字，背景均值超过 ~60 小字就开始发虚
        from PIL import ImageEnhance
        im = ImageEnhance.Brightness(im).enhance(0.58)
    else:
        # 浅色留一点余量给玻璃：玻璃比背景再亮一档才看得见"板"，全白就糊成一片
        from PIL import ImageEnhance
        im = ImageEnhance.Brightness(im).enhance(0.94)
    return im


def main():
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "app/static")
    out.mkdir(parents=True, exist_ok=True)
    for name, dark in (("wallpaper-light.jpg", False), ("wallpaper-dark.jpg", True)):
        im = build(dark)
        p = out / name
        im.save(p, "JPEG", quality=86, optimize=True, progressive=True)
        sm = im.resize((40, 20))
        px = list(sm.get_flattened_data())
        print(name, p.stat().st_size, tuple(round(sum(q[i] for q in px) / len(px)) for i in range(3)))
        im.resize((720, 405)).save(f"/tmp/wp-{name}.png")


if __name__ == "__main__":
    main()
