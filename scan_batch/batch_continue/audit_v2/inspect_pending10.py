from pathlib import Path
import json
import sys

BASE = Path(r'D:\PythonApps\FMJJRecordedBroadcast\_smoking\scan_analysis\batch_continue')
A2 = BASE / 'audit_v2'
DEST = Path(r'D:\扫描件处理_全量_20261222')
sys.path.insert(0, str(BASE))
import batch_pipeline as bp

NUMBERS = [7, 10, 27, 29, 30, 31, 32, 49, 50, 238]
records = bp.records()
out = []
for n in NUMBERS:
    name = f'IMG_20260729_{n:04d}.png'
    row = records[name]
    rec = json.loads((DEST / '01_逐张处理' / f'IMG_20260729_{n:04d}' / '处理记录.json').read_text(encoding='utf-8'))
    man = bp.manual_entry(name)
    out.append('=' * 70)
    out.append(f'{n} classification: {json.dumps(row, ensure_ascii=False)[:500]}')
    out.append(f'pieces={len(rec["pieces"])} angles={[round(p["angle_ccw"],2) for p in rec["pieces"]]} sizes={[p["size"] for p in rec["pieces"]]}')
    out.append(f'boundary_status={man.get("boundary_status")} manual_keys={sorted(man.keys())}')
    out.append(f'notes={man.get("notes")}')
    out.append(f'files in audit_v2:')
    for d in sorted(A2.iterdir()):
        if d.is_dir():
            for f in d.iterdir():
                if f.is_file() and f'{n:04d}' in f.name:
                    out.append(f'   {d.name}/{f.name} ({f.stat().st_size})')
    # list files in the scan output dir
    od = DEST / '01_逐张处理' / f'IMG_20260729_{n:04d}'
    out.append('output dir: ' + ', '.join(f'{p.name}({p.stat().st_size})' for p in sorted(od.iterdir())))
    out.append('')
(A2 / 'pending10_state.txt').write_text('\n'.join(out), encoding='utf-8')
print('wrote pending10_state.txt')