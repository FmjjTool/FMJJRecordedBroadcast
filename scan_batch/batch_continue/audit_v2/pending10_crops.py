from pathlib import Path
from PIL import Image, ImageDraw

SRC = Path(r'D:\扫描件')
OUT = Path(r'D:\PythonApps\FMJJRecordedBroadcast\_smoking\scan_analysis\batch_continue\audit_v2\pending10_review')
OUT.mkdir(parents=True, exist_ok=True)
NUMBERS = [27, 29, 30, 31, 32]
C = 640  # native crop size per corner

for n in NUMBERS:
    im = Image.open(SRC / f'IMG_20260729_{n:04d}.png').convert('RGB')
    w, h = im.size
    crops = [
        ('TL', (0, 0)),
        ('TR', (w - C, 0)),
        ('BL', (0, h - C)),
        ('BR', (w - C, h - C)),
    ]
    sheet = Image.new('RGB', (C * 2 + 20, C * 2 + 20), (40, 40, 40))
    d = ImageDraw.Draw(sheet)
    for i, (label, (x0, y0)) in enumerate(crops):
        c = im.crop((x0, y0, x0 + C, y0 + C))
        ox = 5 + (i % 2) * (C + 10)
        oy = 5 + (i // 2) * (C + 10)
        sheet.paste(c, (ox, oy))
        d.rectangle([ox, oy, ox + 150, oy + 22], fill=(0, 0, 0))
        d.text((ox + 5, oy + 5), f'{label} x0={x0} y0={y0}', fill=(255, 255, 255))
    sheet.save(OUT / f'src_{n:04d}_corners.jpg', quality=88)
    print(n, im.size)
print('done')