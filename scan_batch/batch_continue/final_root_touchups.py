import json
from pathlib import Path
import numpy as np
from PIL import Image,ImageDraw
import batch_pipeline as b
op=b.HERE/'root_orientation.json';orient=json.loads(op.read_text(encoding='utf-8-sig'))
for n,parts in {23:[1,3],25:[1,2],26:[1,2]}.items():
 for j in parts:orient[f'IMG_20260729_{n:04d}.png'][str(j)]=270
op.write_text(json.dumps(orient,ensure_ascii=False,indent=2),encoding='utf-8')
name='IMG_20260729_0001.png';record=json.loads((b.DEST/'01_逐张处理'/Path(name).stem/'处理记录.json').read_text(encoding='utf-8-sig'))
with Image.open(b.SOURCE/name) as im:arr=np.asarray(im.convert('RGB'))
polys=[];angles=[];thumbs=[]
for piece in record['pieces']:
 poly=np.asarray(piece['polygon_source']);lo=np.maximum(np.floor(poly.min(0)).astype(int)-4,0);hi=np.minimum(np.ceil(poly.max(0)).astype(int)+5,[arr.shape[1],arr.shape[0]])
 x0,y0=lo;x1,y1=hi;rgb=arr[y0:y1,x0:x1];mask=np.zeros(rgb.shape[:2],np.uint8)
 b.cv2.fillPoly(mask,[np.round(poly-lo).astype(np.int32)],255)
 f=rgb.astype(np.int16);white=((f.min(2)>228)&((f.max(2)-f.min(2))<20)&(mask>0)).astype(np.uint8)
 _,labels=b.cv2.connectedComponents(white,8);boundary=mask-b.cv2.erode(mask,np.ones((5,5),np.uint8));touch=np.unique(labels[boundary>0]);touch=touch[touch>0]
 removed=np.isin(labels,touch);kept=mask.copy();kept[removed]=0
 contours,_=b.cv2.findContours(kept,b.cv2.RETR_EXTERNAL,b.cv2.CHAIN_APPROX_SIMPLE);contour=max(contours,key=b.cv2.contourArea)
 refined=b.cv2.approxPolyDP(contour,.5,True).reshape(-1,2)+lo
 ratio=float(removed.sum()/np.count_nonzero(mask));assert ratio<.04,ratio
 polys.append(refined.tolist());angle=piece['angle_ccw']-orient.get(name,{}).get(str(piece['index']),0);angles.append(angle)
 im,_=b.render(Image.fromarray(arr),refined,angle+orient.get(name,{}).get(str(piece['index']),0),np.array([1.,1.]));thumbs.append(b.flatten(im,(250,400)))
 print(name,piece['index'],ratio,flush=True)
bp=b.HERE/'root_boundaries.json';entries=json.loads(bp.read_text(encoding='utf-8-sig'))
entries=[r for r in entries if r['name']!=name]+[{'name':name,'polygons_source':polys,'angles_ccw':angles,'boundary_status':'reviewed_physical_rounded_cards','notes':['White scanner backing removed only when connected to the exterior of the eight gold rounded cards; physical gold border and interior white artwork retained. Native contour, no inward rectangular crop.']}]
bp.write_text(json.dumps(entries,ensure_ascii=False,indent=2),encoding='utf-8')
canvas=Image.new('RGB',(1080,880),'#cccccc')
for j,im in enumerate(thumbs):canvas.paste(im,(j%4*270+(270-im.width)//2,j//4*440+20))
canvas.save(b.HERE/'root_diagnostics'/'0001_white_corner_candidate.jpg',quality=94)
