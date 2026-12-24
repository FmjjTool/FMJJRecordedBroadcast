from pathlib import Path
import json,math
HERE=Path(__file__).resolve().parent
rows={}
for path in sorted((HERE/'stitch').glob('*/geometry.json')):
 r=json.loads(path.read_text(encoding='utf-8'))
 for s in r.get('sources',[]):
  m=s['source_to_output'];angle=math.degrees(math.atan2(m[0][1],m[0][0]))
  rows[s['name']]={'name':s['name'],'polygons_source':[s['physical_outline_native']],'angle_ccw':angle,
   'notes':['来自同一实物互补扫描的人工纸张外轮廓，经原分辨率边缘精化；保留实体白色图案与纸面。','扫描范围截断的边缘不补造。'],
   'stitch_group':r['group'],'source_sha256':s['sha256']}
(HERE/'stitch_boundaries.json').write_text(json.dumps(list(rows.values()),ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({'count':len(rows),'numbers':[int(k[13:17]) for k in rows]},ensure_ascii=False))
