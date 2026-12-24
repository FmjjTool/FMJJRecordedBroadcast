import json,sys,traceback
from pathlib import Path
import numpy as np
import native_stitch as n
R=json.loads((n.HERE.parent/'root_boundaries.json').read_text(encoding='utf-8'))
polys={int(x['name'][-8:-4]):x['polygons_source'][0] for x in R if int(x['name'][-8:-4]) in [218,219,220,221]}
for group,ids in {'0218_0219':[218,219],'0220_0221':[220,221]}.items():
 n.GROUPS[group]=ids;n.UPRIGHT[group]=270
 for sid in ids:n.POLYS[sid]=(np.array(polys[sid])*np.array([1018/5104,1400/7016])).tolist()
 n.KNOWN_PAIR_OVERRIDE[group]=[{'a':ids[0],'b':ids[1],'status':'reliable_candidate_pending_native_review'}]
n.MIN_NATIVE_PATCHES=12;n.SEAM_LONG_SIDE=1200
if __name__=='__main__':
 rows=[]
 for g in ['0218_0219','0220_0221']:
  try:
   r=n.make_seams(n.calculate(g));rows.append({'group':g,'status':'native_geometry_completed','max_median':max(p['global_median_px'] for p in r['pairs']),'max_p90':max(p['global_p90_px'] for p in r['pairs'])})
  except Exception as e:traceback.print_exc();rows.append({'group':g,'status':'rejected','reason':str(e)})
  (n.HERE/'banner_geometry_results.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8');print(rows[-1],flush=True)
