#!/usr/bin/env python3
"""把一张现成照片壁纸转成界面用的浅色 / 暗色两张图。

液态玻璃的库只采样 .stage-bg 那个 <img>，CSS 遮罩不会被采样（见技能坑 6d），
所以明暗只能出两张图：浅色 = 提亮 + 白纱，暗色 = 压暗 + 压饱和。

用法：python3 tools/gen_wallpaper_from.py 源图.jpg app/static
"""
import sys
from pathlib import Path

from PIL import Image, ImageEnhance, ImageStat

W, H = 2560, 1440


def cover(im: Image.Image) -> Image.Image:
    """等比裁切铺满 16:9"""
    sw, sh = im.size
    target = W / H
    if sw / sh > target:
        nw = int(sh * target)
        im = im.crop(((sw - nw) // 2, 0, (sw + nw) // 2, sh))
    else:
        nh = int(sw / target)
        im = im.crop((0, (sh - nh) // 2, sw, (sh + nh) // 2))
    return im.resize((W, H), Image.Resampling.LANCZOS)


def tone_map(im: Image.Image, lo: int, hi: int) -> Image.Image:
    """把亮度按 2%~98% 分位线性压到 [lo, hi]，保留中间调的相对关系。"""
    g = im.convert("L")
    hist = g.histogram()
    total = sum(hist)
    acc, p2, p98 = 0, 0, 255
    for v, n in enumerate(hist):
        acc += n
        if acc >= total * 0.02 and not p2:
            p2 = v
        if acc >= total * 0.98:
            p98 = v
            break
    scale = (hi - lo) / max(1, p98 - p2)
    lut = [max(0, min(255, round(lo + (i - p2) * scale))) for i in range(256)]
    return im.point(lut * 3)


def wash(im: Image.Image, color, alpha: float) -> Image.Image:
    layer = Image.new("RGB", im.size, color)
    return Image.blend(im, layer, alpha)


def mean(im: Image.Image):
    return tuple(round(v) for v in ImageStat.Stat(im).mean)


def main():
    src = Path(sys.argv[1])
    out = Path(sys.argv[2] if len(sys.argv) > 2 else "app/static")
    base = cover(Image.open(src).convert("RGB"))

    # 浅色：面板里是深色正文，壁纸又必须"看得清"。两条都要满足，所以不是提亮
    # 也不是混白纱，而是**把动态范围压到 [70,190]**：暗部抬起来（深色正文在
    # 玻璃上才站得住），高光压下去（玻璃再叠 brightness 也不会冲顶过曝）。
    # 中间调保留原有明暗关系 → 沙丘的纹理、天空的层次都还在。
    light = tone_map(base, lo=84, hi=212)
    light = ImageEnhance.Color(light).enhance(1.25)

    # 暗色：压暗 + 压饱和 + 冷色纱，白字才站得住
    dark = ImageEnhance.Brightness(base).enhance(0.55)
    dark = wash(dark, (10, 16, 30), 0.16)
    dark = ImageEnhance.Color(dark).enhance(0.92)

    out.mkdir(parents=True, exist_ok=True)
    for name, im in (("wallpaper-light.jpg", light), ("wallpaper-dark.jpg", dark)):
        p = out / name
        im.save(p, "JPEG", quality=86, optimize=True, progressive=True)
        print(name, p.stat().st_size, mean(im))


if __name__ == "__main__":
    main()
