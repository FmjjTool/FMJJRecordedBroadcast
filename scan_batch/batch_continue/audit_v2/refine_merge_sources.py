from pathlib import Path
import json,sys
import numpy as np
from PIL import Image,ImageDraw
from scipy.ndimage import median_filter,gaussian_filter1d
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent));import batch_pipeline as b
cv2=b.cv2
PLAN={101:[0,1,2],102:[0,2,3],105:[0,1,2],106:[0,2],107:[2],108:[0,1,2],109:[0,2],110:[0,2,3],119:[2,3],120:[2],121:[1,2],140:[0,1,2],141:[0,2],142:[0,2,3]}
OUT=HERE/'root_source_candidates';OUT.mkdir(exist_ok=True)
entries=[]
for num,edges in PLAN.items():
 name=f'IMG_20260729_{num:04d}.png';old=b.manual_entry(name);p=np.asarray(old.get('polygon_source') or old['polygons_source'][0],float)
 im=Image.open(b.SOURCE/name).convert('RGB');a=np.asarray(im);h,w=a.shape[:2]
 gray=cv2.GaussianBlur(cv2.cvtColor(a,cv2.COLOR_RGB2GRAY).astype(np.float32),(0,0),1.1);segments=[];reports=[]
 for i in range(4):
  aa,bb=p[i],p[(i+1)%4];v=bb-aa;L=np.linalg.norm(v);u=v/L;normal=np.array([-u[1],u[0]])
  ts=np.linspace(0,1,max(30,round(L/10)));qs=aa+ts[:,None]*v
  if i not in edges:
   segments.append(qs);continue
  if num==106 and i==0:
   aa=np.array([0.,25.]);bb=np.array([w-1.,55.]);v=bb-aa;L=np.linalg.norm(v);u=v/L;normal=np.array([-u[1],u[0]]);qs=aa+ts[:,None]*v
  if num==106 and i==0:
   # The scanner backing becomes dark on the right. The physical edge remains
   # near y=13..21; a white-only gradient can jump into the printed parasol.
   xx=np.clip(qs[:,0].round().astype(int),0,w-1)
   vals=np.stack([np.median(gray[:45,max(0,x-8):min(w,x+9)],axis=1) for x in xx])
   grad=np.abs(vals[:,6:33]-vals[:,10:37])
   yy=np.argmax(grad,axis=1)+9
   yy=gaussian_filter1d(median_filter(yy.astype(float),size=9,mode='nearest'),2)
   traced=np.column_stack([qs[:,0],yy])
   segments.append(traced);reports.append({'edge':i,'method':'reviewed_top_8_36px_unsigned_gradient','y_range':[float(yy.min()),float(yy.max())]})
   continue
  radius=220
  ds=np.arange(-radius,radius+1,dtype=float);coords=qs[:,None,:]+ds[None,:,None]*normal
  vals=cv2.remap(gray,coords[:,:,0].astype(np.float32),coords[:,:,1].astype(np.float32),cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
  # Physical dark print begins after a bright scanner surface. Gradients are only
  # searched on edges manually confirmed to border the scanner, never full image.
  delta=vals[:,:-8]-vals[:,8:];scores=delta.copy()
  outside=vals[:,:-8];inside=vals[:,8:]
  scores[(outside<210)|(delta<18)|(inside>239)]=-999
  scores-=np.abs(ds[4:-4])[None,:]*.006
  ks=np.argmax(scores,axis=1);good=(scores[np.arange(len(qs)),ks]>0)&(ts>.025)&(ts<.975)
  off=ds[ks+4]+2.0
  if good.sum()<len(qs)*.35:
   raise ValueError(f'{num} edge{i}: insufficient physical edge evidence {good.mean()}')
  off=np.interp(np.arange(len(qs)),np.flatnonzero(good),off[good]);off=median_filter(off,size=9,mode='nearest');off=gaussian_filter1d(off,2)
  traced=qs+off[:,None]*normal;traced[:,0]=np.clip(traced[:,0],0,w-1);traced[:,1]=np.clip(traced[:,1],0,h-1)
  segments.append(traced);reports.append({'edge':i,'reliable_fraction':float(good.mean()),'offset_median':float(np.median(off)),'offset_range':[float(off.min()),float(off.max())]})
 # Meet adjacent physical edges at their intersection. Leaving the old corner
 # in either edge would create a thin scanner-colored spike after rotation.
 corners=[]
 for i in range(4):
  left=segments[(i-1)%4];right=segments[i]
  a0=left[-10:].mean(0);av=left[-1]-left[-10]
  b0=right[:10].mean(0);bv=right[9]-right[0]
  t=np.linalg.solve(np.column_stack([av,-bv]),b0-a0)[0]
  q=a0+t*av;q=np.clip(q,[0,0],[w-1,h-1]);corners.append(q)
 poly=[]
 for i,s in enumerate(segments):
  start,end=corners[i],corners[(i+1)%4];v=end-start
  t=(s-start)@v/(v@v);s=s[(t>0)&(t<1)]
  poly.extend([start.tolist()]+s.tolist()+[end.tolist()])
 e={'name':name,'polygon_source':poly,'angles_ccw':old.get('angles_ccw') or [old.get('angle_ccw',0)],'source_size':[w,h],'holes_source':old.get('holes_source',[]),'boundary_status':'reviewed_native_print_edge','notes':['Audit v2: traced source-native physical print edge after manual edge atlas review; preserved source-clipped edges, recovered previously cut print, removed external scanner white strips.','Absolute total rotation; no scale/stretch/inpaint.'],'edge_evidence':reports}
 entries.append(e)
 # Native edge probes show candidate green; original red.
 c=Image.new('RGB',(1600,1230),'#333');d=ImageDraw.Draw(c);d.text((10,5),name+' candidate green / old red; source-native',fill='white')
 polygon=np.asarray(poly)
 for i in range(4):
  aa,bb=p[i],p[(i+1)%4];v=bb-aa
  for k,t in enumerate([.12,.5,.88]):
   q=aa+t*v;x,y=q;box=(round(x)-250,round(y)-150,round(x)+250,round(y)+150)
   patch=im.crop(box).convert('RGB');pd=ImageDraw.Draw(patch);shift=np.array(box[:2])
   pd.line([tuple(aa-shift),tuple(bb-shift)],fill='red',width=1)
   pts=polygon-shift;pd.line([tuple(q) for q in pts]+[tuple(pts[0])],fill='#18e251',width=2)
   px=k*530+5;py=i*300+30;c.paste(patch,(px,py));d.text((px+3,py+3),f'edge {i}, t={t}',fill='red')
 c.save(OUT/f'{num:04d}.jpg',quality=96);print(num,reports,flush=True);im.close()
(HERE/'root_merge_sources.json').write_text(json.dumps(entries,ensure_ascii=False,indent=2),encoding='utf-8')
