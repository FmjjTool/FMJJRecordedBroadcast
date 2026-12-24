from pathlib import Path
import hashlib
import json
import math
import os

HERE = Path(__file__).resolve().parent
def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))

incoming_path = HERE / 'cyan_bookmark_319.json'
incoming = read(incoming_path)
expected = {'IMG_20260729_0319.png', 'IMG_20260729_0340.png'}
assert len(incoming) == 2 and {r['name'] for r in incoming} == expected
for entry in incoming:
    assert entry['source_size'] == [5104, 7016]
    assert len(entry['polygons_source']) == len(entry['angles_ccw']) == 2
    assert all(math.isfinite(angle) for angle in entry['angles_ccw'])
    for polygon in entry['polygons_source'] + entry.get('holes_source', []):
        assert len(polygon) >= 3
        assert all(len(p) == 2 and all(math.isfinite(v) for v in p) and 0 <= p[0] < 5104 and 0 <= p[1] < 7016 for p in polygon)
    assert not read(HERE / 'qc_orientation.json').get(entry['name']), 'QC extra orientation must be cleared by its writer'
assert len(next(r for r in incoming if r['name'].endswith('_0319.png'))['holes_source']) == 1

root_path = HERE / 'root_boundaries.json'
root_bytes = root_path.read_bytes()
root = read(root_path)
orientation_path = HERE / 'root_orientation.json'
orientation_bytes = orientation_path.read_bytes()
orientation = read(orientation_path)
for name in expected:
    orientation.pop(name, None)
root = [r for r in root if r['name'] not in expected] + incoming
backup = HERE / 'pre_final_bookmark_integration'
backup.mkdir(exist_ok=True)
for path, original, value in [(root_path, root_bytes, root), (orientation_path, orientation_bytes, orientation)]:
    saved = backup / path.name
    if not saved.exists():
        saved.write_bytes(original)
    temp = path.with_suffix(path.suffix + '.integration.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, path)
print(json.dumps({'integrated': sorted(expected), 'incoming_sha256': hashlib.sha256(incoming_path.read_bytes()).hexdigest(), 'root_entries': len(root)}, ensure_ascii=False))
