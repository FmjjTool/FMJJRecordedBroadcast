"""Promote the 14 reviewed merge candidates into the official delivery folder.

Old official files are already preserved in recovery_before_audit_fixes/02_互补海报合并.
After promotion run final_catalog.py --metadata to restore source pHYs/DPI and
refresh record hashes.
"""
from pathlib import Path
import hashlib
import json
import shutil
import sys

HERE = Path(__file__).resolve().parent
ROOT = Path('D:/扫描件处理_全量_20261222')
GROUPS = ['0033_0034', '0035_0036', '0037_0038', '0039_0040', '0041_0042', '0043_0044', '0045_0046',
          '0084_0085', '0101_0102', '0105_0107', '0108_0110', '0111_0113', '0119_0121', '0140_0142']


def sha256(p):
    with p.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def main():
    for g in GROUPS:
        src = HERE / 'merge_candidates' / g
        dst = ROOT / '02_互补海报合并' / g
        backup = HERE / 'recovery_before_audit_fixes' / '02_互补海报合并' / g
        assert (backup / '处理记录_接缝校正.json').is_file(), f'backup missing: {g}'
        pngs = list(src.glob('*原生透明保边*.png'))
        assert len(pngs) == 1, (g, pngs)
        dst_png = dst / pngs[0].name
        shutil.copy2(pngs[0], dst_png)
        shutil.copy2(src / '合并预览.png', dst / '合并预览.png')
        r = json.loads((src / '处理记录_接缝校正.json').read_text(encoding='utf-8-sig'))
        assert r['group'] == g
        r['output_file'] = str(dst_png)
        r['output_bytes'] = dst_png.stat().st_size
        r['output_sha256'] = sha256(dst_png)
        r['status'] = 'audit_v2_boundary_rebuilt_merge_review_accepted'
        r.setdefault('audit_v2', {})['merged_into_official'] = '2026-12-24'
        (dst / '处理记录_接缝校正.json').write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding='utf-8')
        print('PROMOTED', g, r['output_size'], r['output_bytes'], flush=True)


if __name__ == '__main__':
    main()