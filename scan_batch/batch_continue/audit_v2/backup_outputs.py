from pathlib import Path
import argparse,hashlib,json,shutil
HERE=Path(__file__).resolve().parent
ROOT=Path('D:/扫描件处理_全量_20261222')
BACKUP=HERE/'recovery_before_audit_fixes'
def backup_dir(src):
    target=BACKUP/src.relative_to(ROOT)
    if target.exists():return
    target.parent.mkdir(parents=True,exist_ok=True)
    shutil.copytree(src,target)
    rows=[]
    for p in sorted(target.rglob('*')):
        if p.is_file():
            with p.open('rb') as f:h=hashlib.file_digest(f,'sha256').hexdigest()
            original=src/p.relative_to(target)
            with original.open('rb') as f:assert hashlib.file_digest(f,'sha256').hexdigest()==h
            rows.append({'file':str(p.relative_to(BACKUP)),'sha256':h,'bytes':p.stat().st_size})
    (target/'audit_backup_manifest.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
    print('BACKED_UP',src.name,len(rows),flush=True)
if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('--numbers',default='');ap.add_argument('--groups',default='');args=ap.parse_args()
    for v in filter(None,args.numbers.split(',')):backup_dir(ROOT/'01_逐张处理'/f'IMG_20260729_{int(v):04d}')
    for g in filter(None,args.groups.split(',')):backup_dir(ROOT/'02_互补海报合并'/g)
