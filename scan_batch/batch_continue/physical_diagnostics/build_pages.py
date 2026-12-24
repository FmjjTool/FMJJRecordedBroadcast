from pathlib import Path
from PIL import Image,ImageDraw
import json,math
import numpy as np
HERE=Path(__file__).resolve().parent
ROOT=HERE.parent
SIZES=json.loads((HERE/'sizes.json').read_text(encoding='utf-8'))
INVERTED={7,8,9,19,21,22,161,165,167}
# Explicit physical print edges from reviewed complementary-scan polygons.
REFERENCE={19:[[0,45],[947,53],[946,1372],[0,1367]],21:[[84,53],[1018,72],[1018,1400],[63,1376]],22:[[0,58],[1018,54],[1018,1380],[0,1383]]}
def main():
 rows=[]
 for r in SIZES:
  n=int(r['name'][-8:-4]);w,h=r['source_size'];poly=[[0,0],[w-1,0],[w-1,h-1],[0,h-1]]
  note='Complete physical white page / full-bleed print protection. Entire scan preserved because the true outer paper edge is not yet proven on all sides; scanner-frame boundary is not asserted to be a physical edge. Do not replace with an ink contour or convex hull. Borders remain pending refinement.'
  verified=False
  if n in REFERENCE:
   p=np.array(REFERENCE[n],float)*[w/1018,h/1400];p=np.minimum(p,[w-1,h-1]);poly=p.tolist();verified=True
   note='Reviewed physical print quadrilateral from complementary-scan reference. An edge on the scan perimeter means the print is clipped there, not a proven paper boundary. Preserve the full image and existing signatures; no invented content. Unit-scale rotation only.'
  rows.append({'name':r['name'],'polygons_source':[poly],'angle_ccw':180.0 if n in INVERTED else 0.0,'notes':note,'source_size':[w,h],'physical_boundary_reviewed':verified})
 (ROOT/'physical_pages.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
 print(len(rows))
if __name__=='__main__':main()
