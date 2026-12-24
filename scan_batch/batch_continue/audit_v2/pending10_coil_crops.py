from pathlib import Path
from PIL import Image, ImageDraw
import numpy as np

DEST = Path(r'D:\扫描件处理_全量_20261222\01_逐张处理')
OUT = Path(r'D:\PythonApps\FMJJRecordedBroadcast\_smoking\scan_analysis\batch_continue\audit_v2\pending10_review')

def sheet_for(n, side):
    p = next((DEST / f'IMG_20260729_{n:04d}').glob(f'*__01.png'))
    im = Image.open(p).convert('RGBA')
    w, h = im.size
    cw, ch = 520, 900
    xs = 0 if side == 'left' else w - cw
    ys = [0, (h - ch) // 3, 2 * (h - ch) // 3, h - ch]
    sheet = Image.new('RGB', (cw * 4 + 30, ch * 2 + 30), (20, 20, 20))
    d = ImageDraw.Draw(sheet)
    arr = np.array(im.crop((xs, 0, xs + cw, h)))
    for i, y0 in enumerate(ys):
        crop = arr[y0:y0 + ch]
        rgb = crop[:, :, :3].astype(np.float32)
        a = crop[:, :, 3:4].astype(np.float32) / 255.0
        # top row: magenta bg, bottom row: dark bg
        for row, bg in enumerate([(255, 0, 255), (20, 20, 20)]):
            bgarr = np.array(bg, dtype=np.float32)[None, None, :]
            comp = (rgb * a + bgarr * (1 - a)).astype(np.uint8)
            sheet.paste(Image.fromarray(comp), (5 + i * (cw + 5), 5 + row * (ch + 5)))
        d.rectangle([5 + i * (cw + 5), 5, 5 + i * (cw + 5) + 260, 27], fill=(0, 0, 0))
        d.text((10 + i * (cw + 5), 10), f'{n} {side} y={y0}..{y0+ch} magenta/dark', fill=(255, 255, 255))
    sheet.save(OUT / f'out_{n:04d}_{side}_coil.jpg', quality=88)
    print(n, im.size)

sheet_for(49, 'left')
sheet_for(50, 'right')