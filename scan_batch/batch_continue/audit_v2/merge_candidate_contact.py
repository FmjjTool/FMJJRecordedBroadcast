from pathlib import Path
from PIL import Image, ImageDraw

p = Path(r'_smoking/scan_analysis/batch_continue/audit_v2')
rows = sorted((p / 'merge_candidates').iterdir())
for i in range(0, len(rows), 4):
    page = Image.new('RGB', (1600, 1160), '#49384b')
    d = ImageDraw.Draw(page)
    for j, g in enumerate(rows[i:i + 4]):
        im = Image.open(g / '合并预览.png').convert('RGB')
        im.thumbnail((780, 540))
        x, y = j % 2 * 800 + 10, j // 2 * 580 + 30
        page.paste(im, (x, y))
        d.text((x, y - 22), g.name, fill='white')
    page.save(p / f'merge_candidate_contact_{i // 4}.jpg', quality=92)
print('sheets', (len(rows) + 3) // 4)