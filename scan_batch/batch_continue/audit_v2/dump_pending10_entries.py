from pathlib import Path
import json

BASE = Path(r'D:\PythonApps\FMJJRecordedBroadcast\_smoking\scan_analysis\batch_continue')
FILES = ['stitch_boundaries.json', 'textile_boundaries.json', 'physical_pages.json', 'manual_boundaries.json', 'qc_boundaries.json', 'root_boundaries.json', 'final_edges.json', 'audit_boundaries.json']
want = {f'IMG_20260729_{n:04d}.png' for n in (7, 10, 27, 29, 30, 31, 32, 49, 50, 238)}

def iter_entries(data):
    if isinstance(data, dict):
        for key in ('entries', 'files'):
            if key in data and isinstance(data[key], (list, dict)):
                data = data[key]
                break
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, dict):
                    vv = dict(v)
                    vv.setdefault('name', k)
                    yield vv
        elif isinstance(data, list):
            for v in data:
                if isinstance(v, dict):
                    yield v
    elif isinstance(data, list):
        for v in data:
            if isinstance(v, dict):
                yield v

out = []
for fn in FILES:
    p = BASE / fn
    if not p.exists():
        continue
    data = json.loads(p.read_text(encoding='utf-8-sig'))
    for e in iter_entries(data):
        if e.get('name') in want:
            slim = {}
            for k, v in e.items():
                if k in ('polygons_source', 'polygon_source'):
                    slim[k] = f'<poly {len(v)} pts>' if (v and isinstance(v[0], list) and isinstance(v[0][0], (int, float))) else f'<polygons {len(v)}>'
                elif k == 'holes_source':
                    slim[k] = f'<holes {len(v)}>'
                else:
                    slim[k] = v
            out.append({'file': fn, 'entry': slim})

(BASE / 'audit_v2' / 'pending10_entries_summary.json').write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding='utf-8')
print('count', len(out))