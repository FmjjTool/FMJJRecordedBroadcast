from pathlib import Path
import sys,json
import numpy as np
from PIL import Image,ImageDraw
BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE))
import batch_pipeline as b
OUT=Path(__file__).resolve().parent/'last_cyan';OUT.mkdir(exist_ok=True)
entries=[]
for n in [319,340]:
 name='IMG_20260729_%04d.png'%n
 rec=json.loads((b.DEST/'01_逐张处理'/Path(name).stem/'处理记录.json').read_text(encoding='utf-8-sig'))
 im=Image.open(b.SOURCE/name).convert('RGB');arr=np.asarray(im)
 polys=[];angles=[];holes=[]
 root=json.loads((BASE/'root_boundaries.json').read_text(encoding='utf-8-sig'))
 prev=next((e for e in root if e['name']==name),{})
 for pc in rec['pieces']:
  poly=np.asarray(pc['polygon_source'])
  if pc['index']==2:
   # Piece 2 must remain as currently accepted. Prefer the already-refined root
   # physical boundary where present, since it may await native refresh.
   if prev.get('polygons_source'):poly=np.asarray(prev['polygons_source'][1])
   polys.append(poly.tolist());angles.append(pc['angle_ccw']);continue
  lo=np.maximum(np.floor(poly.min(0)).astype(int)-8,0);hi=np.minimum(np.ceil(poly.max(0)).astype(int)+9,[arr.shape[1],arr.shape[0]])
  x0,y0=lo;x1,y1=hi;rgb=arr[y0:y1,x0:x1];f=rgb.astype(np.int16);mask=np.zeros(rgb.shape[:2],np.uint8)
  b.cv2.fillPoly(mask,[np.round(poly-lo).astype(np.int32)],255)
  cyan=((f[:,:,0]<190)&(f[:,:,1]>130)&(f[:,:,1]-f[:,:,0]>30)&(f[:,:,2]-f[:,:,0]>45)&(f[:,:,2]-f[:,:,1]>6)&(f[:,:,2]>160)&(mask>0)).astype(np.uint8)
  _,labels,stats,_=b.cv2.connectedComponentsWithStats(cyan,8)
  boundary=mask-b.cv2.erode(mask,np.ones((5,5),np.uint8));touch=np.unique(labels[boundary>0]);touch=touch[touch>0]
  removed=np.isin(labels,touch);kept=mask.copy();kept[removed]=0
  contours,_=b.cv2.findContours(kept,b.cv2.RETR_EXTERNAL,b.cv2.CHAIN_APPROX_SIMPLE);c=max(contours,key=b.cv2.contourArea)
  c=b.cv2.approxPolyDP(c,.4,True).reshape(-1,2)+lo
  polys.append(c.tolist());angles.append(pc['angle_ccw'])
  if n==319:
   candidates=[k for k in range(1,len(stats)) if k not in touch and stats[k,b.cv2.CC_STAT_AREA]>1000]
   assert len(candidates)==1,[(k,int(stats[k,b.cv2.CC_STAT_AREA])) for k in candidates]
   hole=(labels==candidates[0]).astype(np.uint8)
   cs,_=b.cv2.findContours(hole,b.cv2.RETR_EXTERNAL,b.cv2.CHAIN_APPROX_SIMPLE)
   hc=b.cv2.approxPolyDP(max(cs,key=b.cv2.contourArea),.4,True).reshape(-1,2)+lo
   holes=[hc.tolist()]
  out,mat=b.render(im,np.asarray(c,dtype=np.float32),pc['angle_ccw'],np.array([1.,1.]),holes=[np.asarray(h,dtype=float) for h in holes])
  thumb=b.flatten(out,(650,1100));thumb.save(OUT/('%04d_piece1_review.jpg'%n),quality=96)
  print(n,'removed cyan exterior',round(removed.sum()/np.count_nonzero(mask)*100,4),'percent','points',len(c),'holes',len(holes),flush=True)
 entries.append(dict(name=name,polygons_source=polys,angles_ccw=angles,holes_source=holes,source_size=list(im.size),physical_boundary_reviewed=True,boundary_status='reviewed_physical_white_paper_cyan_removed',notes='Native physical paper boundary reviewed. Saturated cyan connected to the enclosing scanner exterior is removed, preserving all white paper, rounded corners, torn label fibers and printing. For0319 only, the actual circular punched hole is also transparent. Piece2 retains the currently accepted physical boundary. All angles are absolute total angles; remove any additional root orientation for these sources. Unit-scale rotation/translation only.'))
(BASE/'cyan_bookmark_319.json').write_text(json.dumps(entries,ensure_ascii=False,indent=2),encoding='utf-8')
print('Saved',BASE/'cyan_bookmark_319.json',flush=True)
