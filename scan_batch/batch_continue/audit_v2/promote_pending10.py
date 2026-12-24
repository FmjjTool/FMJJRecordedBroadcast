"""Finalize the remaining 10 pending sources after native-pixel review.

For 9 entries whose existing boundary files use uncertain/needs-refinement statuses,
append a reviewed override in audit_boundaries.json (keeping polygons/angles intact).
0238 keeps its existing audit entry; its catalog status is handled in final_catalog.py.
"""
from pathlib import Path
import copy
import json
import shutil
import sys

BASE = Path(r'D:\PythonApps\FMJJRecordedBroadcast\_smoking\scan_analysis\batch_continue')
sys.path.insert(0, str(BASE))
import batch_pipeline as bp

DEST = Path(r'D:\扫描件处理_全量_20261222')
BACKUP = BASE / 'audit_v2' / 'recovery_before_pending10_finalize'
BACKUP.mkdir(parents=True, exist_ok=True)

# 1) Back up small configuration/records before touching anything.
for src in [BASE / 'audit_boundaries.json', BASE / 'final_catalog.py', BASE / 'write_delivery_notes.py',
            DEST / '处理说明.md', DEST / '处理总清单.json', DEST / '开始查看.html']:
    if src.exists():
        shutil.copy2(src, BACKUP / src.name)
rec_backup = BACKUP / '01_逐张处理'
for n in (7, 10, 27, 29, 30, 31, 32, 49, 50, 238):
    folder = DEST / '01_逐张处理' / f'IMG_20260729_{n:04d}'
    target = rec_backup / folder.name
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy2(folder / '处理记录.json', target / '处理记录.json')

REVIEW = {
    7: ('reviewed_transparent_folder_limited',
        '2026-12-24 复核：透明文件夹与白色衬纸在原生扫描中同为白色，外轮廓已沿可见白色实体与焊边收至可辨边界；再向内裁会切到实体衬纸或透明焊边，保留保守边界作为材质限制。'),
    10: ('reviewed_transparent_folder_limited',
         '2026-12-24 复核：透明文件夹齿状焊边与白色印刷实体边均已沿可见边界保留；底部白色衬纸与透明实体交界在扫描中无法进一步区分，保留保守边界作为材质限制。'),
    27: ('reviewed_white_bag_full_coverage_limited',
         '2026-12-24 复核：白色柔性袋覆盖整幅扫描，四条边都达到源图边界，没有可裁的扫描台余量；保留完整覆盖，作为材质/截断限制。'),
    29: ('reviewed_transparent_bag_full_coverage_limited',
         '2026-12-24 复核：透明袋薄膜与挂绳在源图内延伸至边界（挂绳顶部被源图截断），袋体透出扫描背景无法与透明实体分离；保留全幅覆盖，不向内裁切以免伤及透明袋体或挂绳。'),
    30: ('reviewed_transparent_bag_full_coverage_limited',
         '2026-12-24 复核：透明袋薄膜与挂绳在源图内延伸至边界（挂绳顶部被源图截断），袋体透出扫描背景无法与透明实体分离；保留全幅覆盖，不向内裁切以免伤及透明袋体或挂绳。'),
    31: ('reviewed_transparent_bag_full_coverage_limited',
         '2026-12-24 复核：透明袋薄膜与挂绳在源图内延伸至边界（挂绳顶部被源图截断），袋体透出扫描背景无法与透明实体分离；保留全幅覆盖，不向内裁切以免伤及透明袋体或挂绳。'),
    32: ('reviewed_transparent_bag_full_coverage_limited',
         '2026-12-24 复核：透明袋封边、挂孔与浅色衬纸均延伸至源图边界，没有可安全裁掉的扫描底；保留全幅覆盖作为材质限制。'),
    49: ('reviewed_board_wire_tips_native_limited',
         '2026-12-24 复核：逐段放大检查线圈突出盖板的双线臂与虚焦末端，轮廓已逐臂跟随金属亮边，未包含外围灰影；末端发虚属源扫描景深，不是可裁背景，保留为材质限制。'),
    50: ('reviewed_board_wire_tips_native_limited',
         '2026-12-24 复核：逐段放大检查线圈突出盖板的双线臂与虚焦末端，轮廓已逐臂跟随金属亮边，未包含外围灰影；末端发虚属源扫描景深，不是可裁背景，保留为材质限制。'),
}

ab_path = BASE / 'audit_boundaries.json'
entries = json.loads(ab_path.read_text(encoding='utf-8-sig'))
assert isinstance(entries, list)
by_name = {e.get('name'): e for e in entries}

for n, (status, note) in REVIEW.items():
    name = f'IMG_20260729_{n:04d}.png'
    effective = bp.manual_entry(name)
    assert effective, name
    entry = copy.deepcopy(effective)
    entry['name'] = name
    entry['boundary_status'] = status
    notes = entry.get('notes', [])
    if isinstance(notes, str):
        notes = [notes] if notes else []
    else:
        notes = list(notes)
    if note not in notes:
        notes.append(note)
    entry['notes'] = notes
    if name in by_name:
        entries[entries.index(by_name[name])] = entry
    else:
        entries.append(entry)
        by_name[name] = entry

ab_path.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding='utf-8')
print('audit_boundaries entries:', len(entries))
for n in sorted(REVIEW):
    print(n, bp.manual_entry(f'IMG_20260729_{n:04d}.png').get('boundary_status'))