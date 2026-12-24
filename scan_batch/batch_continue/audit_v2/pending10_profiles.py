from pathlib import Path
import numpy as np
from PIL import Image

SRC = Path(r'D:\扫描件')
OUT = Path(r'D:\PythonApps\FMJJRecordedBroadcast\_smoking\scan_analysis\batch_continue\audit_v2\pending10_review')
lines = []
for n in (29, 30, 31, 32):
    im = Image.open(SRC / f'IMG_20260729_{n:04d}.png').convert('RGB').resize((1276, 1754), Image.BILINEAR)
    a = np.asarray(im).astype(np.float32)
    L = 0.299 * a[:, :, 0] + 0.587 * a[:, :, 1] + 0.114 * a[:, :, 2]
    mx = a.max(2); mn = a.min(2)
    S = (mx - mn)
    lines.append('=' * 60)
    lines.append(f'{n}: size={im.size} (downscaled 1/4; multiply by 4 for native)')
    # row means of top 40 rows (downscaled = 160 native)
    lines.append('top row mean L (rows 0..79 step 4): ' + ' '.join(f'{y*4}:{L[y].mean():.0f}' for y in range(0, 80, 4)))
    # for sampled columns, first y where mean L of 7x7 > 225
    for x in range(20, 1276, 100):
        col = L[:, max(0, x - 3):x + 4].mean(1)
        idx = np.where(col > 225)[0]
        y = int(idx[0]) if len(idx) else -1
        lines.append(f'  x={x*4}: first L>225 at y={y*4 if y>=0 else -1}')
    # left/right edge: for sampled rows, first x where L>225
    for y in range(100, 1754, 150):
        row = L[max(0, y - 3):y + 4].mean(0)
        idx = np.where(row > 225)[0]
        xl = int(idx[0]) if len(idx) else -1
        xr = int(idx[-1]) if len(idx) else -1
        lines.append(f'  y={y*4}: first L>225 x={xl*4 if xl>=0 else -1}, last x={xr*4 if xr>=0 else -1}')
    # bottom rows
    lines.append('bottom row mean L (last 80 rows step 8): ' + ' '.join(f'{1754-y}:{L[-1-y].mean():.0f}' for y in range(0, 80, 8)))

(OUT / 'brightness_profiles.txt').write_text('\n'.join(lines), encoding='utf-8')
print('ok')