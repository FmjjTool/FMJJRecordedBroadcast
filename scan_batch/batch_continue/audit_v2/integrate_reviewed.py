from pathlib import Path
import argparse,json
HERE=Path(__file__).resolve().parent;BASE=HERE.parent
if __name__=='__main__':
 ap=argparse.ArgumentParser();ap.add_argument('files',nargs='+');a=ap.parse_args()
 p=BASE/'audit_boundaries.json';op=BASE/'audit_orientation.json'
 old=json.loads(p.read_text(encoding='utf-8')) if p.exists() else []
 d={e['name']:e for e in old};o=json.loads(op.read_text(encoding='utf-8')) if op.exists() else {}
 for file in a.files:
  values=json.loads((HERE/file).read_text(encoding='utf-8'))
  if isinstance(values,dict):values=values.get('entries',values.get('fixes',values))
  for e in values:
   assert isinstance(e,dict) and 'name' in e
   e.setdefault('boundary_status','reviewed_native_physical_edge')
   d[e['name']]=e
   count=len(e.get('polygons_source') or [e.get('polygon_source')])
   angles=e.get('angles_ccw') or [e.get('angle_ccw',0)]*count
   assert len(angles)==count,(e['name'],count,angles)
   o[e['name']]={str(i+1):0 for i in range(count)}
   print(e['name'],count,angles)
 p.write_text(json.dumps(list(d.values()),ensure_ascii=False,indent=2),encoding='utf-8')
 op.write_text(json.dumps(o,ensure_ascii=False,indent=2),encoding='utf-8')
