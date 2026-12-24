from pathlib import Path
from PIL import Image

SRC = Path(r'D:\扫描件')
OUT = Path(r'D:\PythonApps\FMJJRecordedBroadcast\_smoking\scan_analysis\batch_continue\audit_v2\pending10_review')
for n in (29, 30, 31, 32):
    im = Image.open(SRC / f'IMG_20260729_{n:04d}.png').convert('RGB')
    w, h = im.size
    # draw light grid every 500 px with labels
    from PIL import ImageDraw
    d = ImageDraw.Draw(im)
    for x in range(0, w, 500):
        d.line([(x, 0), (x, h)], fill=(255, 0, 0), width=3)
        d.text((x + 8, 8), str(x), fill=(255, 0, 0))
    for y in range(0, h, 500):
        d.line([(0, y), (w, y)], fill=(255, 0, 0), width=3)
        d.text((8, y + 8), str(y), fill=(255, 0, 0))
    im = im.resize((1000, int(1000 * h / w)), Image.LANCZOS)
    im.save(OUT / f'src_{n:04d}_grid.jpg', quality=85)
print('ok')