"""Reviewed physical boundaries -> fresh, unit-scale composite from original scans."""
from pathlib import Path
import argparse,copy,json,sys
import numpy as np
from PIL import Image
HERE=Path(__file__).resolve().parent
BASE=HERE.parent
sys.path.insert(0,str(BASE));sys.path.insert(0,str(BASE/'stitch'));sys.path.insert(0,str(BASE/'stitch_root'))
import batch_pipeline as b
import native_stitch as n
import photometric_export as pe
ROOT=Path('D:/扫描件处理_全量_20261222')
WORK=HERE/'merge_work';WORK.mkdir(exist_ok=True)
OUT=HERE/'merge_candidates';OUT.mkdir(exist_ok=True)
n.HERE=WORK;n.DEST=OUT
def rebuild(group):
    old=json.loads((ROOT/'02_互补海报合并'/group/'处理记录_接缝校正.json').read_text(encoding='utf-8-sig'))
    r=copy.deepcopy(old);allp=[];changes=[]
    for src in r['sources']:
        manual=b.manual_entry(src['name'])
        polys=manual.get('polygons_source') or ([manual['polygon_source']] if manual.get('polygon_source') else [])
        if not polys:
            single=json.loads((ROOT/'01_逐张处理'/Path(src['name']).stem/'处理记录.json').read_text(encoding='utf-8-sig'))
            polys=[p['polygon_source'] for p in single['pieces']]
        if len(polys)!=1:raise ValueError(f'{group}: source {src["name"]} has {len(polys)} outlines')
        p=np.asarray(polys[0],float);sz=src['native_size'];p[:,0]=np.clip(p[:,0],0,sz[0]-1);p[:,1]=np.clip(p[:,1],0,sz[1]-1)
        changes.append({'name':src['name'],'old_outline':src['physical_outline_native'],'new_outline':p.tolist(),'review_status':manual.get('boundary_status')})
        src['physical_outline_native']=p.tolist();src['boundary_refinement']={'method':'Audit v2 reviewed source-native physical boundary','manual_status':manual.get('boundary_status')}
        allp.append(n.map_points(np.array(src['source_to_output']),p))
    points=np.concatenate(allp);lo=np.floor(points.min(0)).astype(int)-2;hi=np.ceil(points.max(0)).astype(int)+3
    shift=np.eye(3);shift[:2,2]=-lo
    for src in r['sources']:src['source_to_output']=(shift@np.array(src['source_to_output'])).tolist()
    r['output_size']=(hi-lo).tolist();r['audit_v2']={'changes':changes,'canvas_translation':(-lo).tolist(),'original_output':old['output_file'],'method':'Rebuilt from original scans once; retained existing rigid alignment; physical boundary union only, no fabricated content.'}
    gd=WORK/group;gd.mkdir(exist_ok=True)
    (gd/'before_record.json').write_text(json.dumps(old,ensure_ascii=False,indent=2),encoding='utf-8')
    (gd/'geometry.json').write_text(json.dumps(r,ensure_ascii=False,indent=2),encoding='utf-8')
    r=n.make_seams(r);r=pe.export(r)
    with Image.open(r['output_file']) as im:
        im.thumbnail((1800,1800));im.save(OUT/group/'合并预览.png')
    print('CANDIDATE_READY',group,flush=True)
if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('--groups',required=True);args=ap.parse_args()
    for g in args.groups.split(','):rebuild(g)
