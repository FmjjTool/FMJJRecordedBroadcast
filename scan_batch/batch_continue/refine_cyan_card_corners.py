import json,sys
from pathlib import Path
import numpy as np
from PIL import Image,ImageDraw
import batch_pipeline as b
dest=b.HERE/'root_diagnostics'/'cyan_corners';dest.mkdir(exist_ok=True)
entries=json.loads((b.HERE/'root_boundaries.json').read_text(encoding='utf-8-sig'))
old_extras={239:{1:180},240:{3:180}}
for n in (3,4,239,240):
 name=f'IMG_20260729_{n:04d}.png'
 record=json.loads((b.DEST/'01_逐张处理'/Path(name).stem/'处理记录.json').read_text(encoding='utf-8-sig'))
 with Image.open(b.SOURCE/name) as image:arr=np.asarray(image.convert('RGB'))
 polys=[];angles=[];diagnostics=[]
 for piece in record['pieces']:
  poly=np.asarray(piece['polygon_source']);lo=np.maximum(np.floor(poly.min(0)).astype(int)-5,0);hi=np.minimum(np.ceil(poly.max(0)).astype(int)+6,[arr.shape[1],arr.shape[0]])
  x0,y0=lo;x1,y1=hi;rgb=arr[y0:y1,x0:x1].astype(np.int16);mask=np.zeros(rgb.shape[:2],np.uint8)
  b.cv2.fillPoly(mask,[np.round(poly-lo).astype(np.int32)],255)
  cyan=((rgb[:,:,0]<115)&(rgb[:,:,1]-rgb[:,:,0]>65)&(rgb[:,:,2]-rgb[:,:,1]>10)&(rgb[:,:,1]>140)&(mask>0)).astype(np.uint8)
  _,labels=b.cv2.connectedComponents(cyan,8);boundary=mask-b.cv2.erode(mask,np.ones((5,5),np.uint8));touch=np.unique(labels[boundary>0]);touch=touch[touch>0]
  removed=np.isin(labels,touch);kept=mask.copy();kept[removed]=0
  contours,_=b.cv2.findContours(kept,b.cv2.RETR_EXTERNAL,b.cv2.CHAIN_APPROX_SIMPLE);contour=max(contours,key=b.cv2.contourArea)
  refined=b.cv2.approxPolyDP(contour,.6,True).reshape(-1,2)+lo
  ratio=float(removed.sum()/np.count_nonzero(mask));assert ratio<.035,(name,piece['index'],ratio)
  polys.append(refined.tolist());angles.append(piece['angle_ccw']-old_extras.get(n,{}).get(piece['index'],0))
  a=Image.fromarray(np.dstack((rgb.astype(np.uint8),kept)));a.thumbnail((600,600));diagnostics.append((piece['index'],ratio,b.flatten(a,(600,600))))
 row={'name':name,'polygons_source':polys,'angles_ccw':angles,'boundary_status':'reviewed_physical_rounded_cards','notes':['Native cyan scanner backing removed only where connected to the proposed card exterior. Physical rounded corners follow the remaining native contour; no generic inward rectangle crop. White card paper and all artwork remain. Strict cyan threshold was limited to these visually verified scanner-backed scans.']}
 entries=[x for x in entries if x['name']!=name]+[row]
 canvas=Image.new('RGB',(650*3,650*2),'#ddd');d=ImageDraw.Draw(canvas)
 for j,(idx,ratio,im) in enumerate(diagnostics):x=j%3*650;y=j//3*650;canvas.paste(im,(x,y+35));d.text((x+5,y+5),f'{n}_{idx} removed {ratio:.3%}',fill='black')
 canvas.save(dest/f'{n:04d}_candidate.jpg',quality=94)
 print(name,[(idx,round(ratio,5)) for idx,ratio,_ in diagnostics],flush=True)
(b.HERE/'root_boundaries.json').write_text(json.dumps(entries,ensure_ascii=False,indent=2),encoding='utf-8')
