"""Render the adaptive foreground at each Android launcher density."""
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent
LOGO = ROOT.parent / 'web/frontend/public/logo.jpg'
RES = ROOT / 'gen/android/app/src/main/res'


def foreground(logo: Image.Image, size: int) -> Image.Image:
    # Android masks the central 72 dp of a 108 dp layer. The artwork must
    # stay inside the 66 dp safe circle, including the detached upper dots.
    side = round(size * 0.56)
    inset = (size - side) // 2
    layer = Image.new('RGB', (size, size), '#071828')
    layer.paste(logo.resize((side, side), Image.Resampling.LANCZOS), (inset, inset))
    center = (size - 1) / 2
    radius = size * 33 / 108
    for y in range(size):
        for x in range(size):
            if layer.getpixel((x, y))[0] > 128 and (x - center) ** 2 + (y - center) ** 2 > radius ** 2:
                raise ValueError(f'Launcher artwork exceeds the safe circle at {size}px')
    return layer


if __name__ == '__main__':
    with Image.open(LOGO) as source:
        for density, size in zip(('mdpi', 'hdpi', 'xhdpi', 'xxhdpi', 'xxxhdpi'), (108, 162, 216, 324, 432)):
            target = RES / f'mipmap-{density}' / 'ic_launcher_foreground.png'
            foreground(source, size).save(target, optimize=True)
