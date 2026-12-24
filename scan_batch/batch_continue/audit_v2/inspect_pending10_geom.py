from pathlib import Path
import json
import numpy as np

DEST = Path(r'D:\扫描件处理_全量_20261222\01_逐张处理')
NUMBERS = [7, 10, 27, 29, 30, 31, 32, 49, 50, 238]
out = []
for n in NUMBERS:
    rec = json.loads((DEST / f'IMG_20260729_{n:04d}' / '处理记录.json').read_text(encoding='utf-8'))
    out.append('=' * 70)
    out.append(f'{n}: source_size={rec.get("source_size")} pieces={len(rec["pieces"])}')
    for p in rec['pieces']:
        poly = np.array(p['polygon_source'], dtype=float)
        holes = p.get('holes_source') or []
        out.append(f'  piece {p["index"]}: size={p["size"]} angle={p["angle_ccw"]:.2f} pts={len(poly)} '
                   f'x=[{poly[:,0].min():.1f},{poly[:,0].max():.1f}] y=[{poly[:,1].min():.1f},{poly[:,1].max():.1f}] '
                   f'holes={len(holes)} fill={p.get("fill_ratio")}')
        if len(poly) <= 30:
            out.append('    poly=' + json.dumps(np.round(poly, 1).tolist()))
(outp := DEST.parent / '_pending10_geom.txt').write_text('\n'.join(out), encoding='utf-8')
print('ok')