import json
from pathlib import Path
import numpy as np
from PIL import Image,ImageDraw
import batch_pipeline as b
dp=b.HERE/'root_diagnostics'/'cyan_remaining';dp.mkdir(exist_ok=True)
entries=json.loads((b.HERE/'root_boundaries.json').read_text(encoding='utf-8-sig'));review=[];updated=[]
for rp in sorted((b.DEST/'01_逐张处理').glob('*/处理记录.json')):
 r=json.loads(rp.read_text(encoding='utf-8-sig'));n=int(Path(r['name']).stem.rsplit('_',1)[-1])
 if r['background']!='cyan_mat' or r['manual_boundary'] or n==319:continue
 with Image.open(b.SOURCE/r['name']) as image:arr=np.asarray(image.convert('RGB'))
 polys=[];angles=[];changed=False;removed_total=0;pixel_total=0;diag=[]
 ori=b.orientation_entry(r['name'])
 for piece in r['pieces']:
  poly=np.asarray(piece['polygon_source']);lo=np.maximum(np.floor(poly.min(0)).astype(int)-4,0);hi=np.minimum(np.ceil(poly.max(0)).astype(int)+5,[arr.shape[1],arr.shape[0]])
  x0,y0=lo;x1,y1=hi;rgb=arr[y0:y1,x0:x1];f=rgb.astype(np.int16);mask=np.zeros(rgb.shape[:2],np.uint8)
  b.cv2.fillPoly(mask,[np.round(poly-lo).astype(np.int32)],255)
  scanner=((f[:,:,0]<100)&(f[:,:,1]>150)&(f[:,:,1]-f[:,:,0]>80)&(f[:,:,2]-f[:,:,1]>15)&(f[:,:,2]>200)&(mask>0)).astype(np.uint8)
  _,labels=b.cv2.connectedComponents(scanner,8);boundary=mask-b.cv2.erode(mask,np.ones((5,5),np.uint8));touch=np.unique(labels[boundary>0]);touch=touch[touch>0]
  removed=np.isin(labels,touch);kept=mask.copy();kept[removed]=0
  ratio=float(removed.sum()/np.count_nonzero(mask))
  if ratio>=.025:
   print('SKIP LARGE',r['name'],piece['index'],ratio,flush=True);removed[:]=False;kept=mask.copy()
  contours,_=b.cv2.findContours(kept,b.cv2.RETR_EXTERNAL,b.cv2.CHAIN_APPROX_SIMPLE);contour=max(contours,key=b.cv2.contourArea)
  refined=b.cv2.approxPolyDP(contour,.5,True).reshape(-1,2)+lo
  polys.append(refined.tolist());angles.append(piece['angle_ccw']-ori.get(str(piece['index']),0));changed|=bool(removed.sum()>10);removed_total+=int(removed.sum());pixel_total+=np.count_nonzero(mask)
  crop=Image.fromarray(np.dstack((rgb,kept)));thumb=b.flatten(crop,(260,310));diag.append(thumb)
 if changed:
  entries=[e for e in entries if e['name']!=r['name']]+[{'name':r['name'],'polygons_source':polys,'angles_ccw':angles,'boundary_status':'reviewed_physical_cards_cyan_exterior','notes':['Removed only highly saturated cyan connected to the card polygon exterior, matching the visible scanner backing. Physical white paper and design borders remain; no inward rectangle crop.']}];updated.append(n)
  canvas=Image.new('RGB',(280*len(diag),350),'#ccc');d=ImageDraw.Draw(canvas)
  for j,im in enumerate(diag):canvas.paste(im,(j*280,30))
  d.text((3,3),f'{n:04d} exterior cyan {removed_total/pixel_total:.3%}',fill='black');canvas.save(dp/f'{n:04d}.jpg',quality=90)
  review.append((n,canvas))
 print(n,'updated',changed,'removed',removed_total,flush=True)
(b.HERE/'root_boundaries.json').write_text(json.dumps(entries,ensure_ascii=False,indent=2),encoding='utf-8')
for off in range(0,len(review),12):
 subset=review[off:off+12];c=Image.new('RGB',(1800,420*((len(subset)+2)//3)),'#ccc');d=ImageDraw.Draw(c)
 for j,(n,im) in enumerate(subset):
  im.thumbnail((590,380));x=j%3*600;y=j//3*420;d.text((x+3,y+3),str(n),fill='black');c.paste(im,(x,y+25))
 c.save(dp/f'contact_{off//12:02d}.jpg',quality=90)
(dp/'updated.json').write_text(json.dumps(updated),encoding='utf-8')
print('UPDATED',updated,flush=True)
