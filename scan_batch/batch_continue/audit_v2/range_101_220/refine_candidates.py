from pathlib import Path
import json,sys,importlib.util
import numpy as np
from PIL import Image,ImageDraw
BASE=Path('_smoking/scan_analysis/batch_continue').resolve();OUT=BASE/'audit_v2/range_101_220'
sys.path.insert(0,str(BASE.parent/'vendor'));import cv2
spec=importlib.util.spec_from_file_location('bp',BASE/'batch_pipeline.py');bp=importlib.util.module_from_spec(spec);spec.loader.exec_module(bp)
fixes=[]
def rec(n):return json.loads(Path(f'D:/扫描件处理_全量_20261222/01_逐张处理/IMG_20260729_{n:04d}/处理记录.json').read_text(encoding='utf-8'))['pieces'][0]
def entry(n,p,angle=None,holes=None,notes=None):
 old=rec(n);e=dict(name=f'IMG_20260729_{n:04d}.png',polygon_source=np.asarray(p).round(3).tolist(),angles_ccw=[old['angle_ccw'] if angle is None else angle],holes_source=old.get('holes_source',[]) if holes is None else holes,notes=notes or []);fixes.append(e);return e
def saveall():
 (OUT/'fixes.json').write_text(json.dumps(fixes,ensure_ascii=False,indent=2),encoding='utf-8')
# Preserve all pale body and white physical extension, while following the visible outside seam.
entry(155,[[0,0],[4105,0],[4103,920],[4120,955],[4150,1000],[4148,1400],[4143,2300],[4136,3300],[4132,4300],[4126,5200],[4122,6000],[4116,6328],[4106,6361],[4080,6378],[3000,6371],[2000,6366],[1000,6357],[0,6351]],angle=.35,holes=[],notes=['本轮按物理外沿恢复浅蓝实体面与白色上延展区，圆扣保留为实物；去除右侧、底侧扫描台。'])
entry(156,[[240,0],[5103,0],[5103,6420],[4000,6415],[3000,6410],[2000,6405],[1000,6400],[250,6397],[180,6389],[165,6357],[168,5600],[170,4700],[173,3800],[176,2900],[180,1900],[184,1050],[190,1000],[225,990],[234,800]],angle=.30,holes=[],notes=['本轮按物理外沿恢复整面浅蓝实体与白色上延展区；源扫描右侧截断，不补造；圆扣保留为实物。'])
# 111 scanner black rail becomes output left edge; retain source-clipped white physical paper.
p=rec(111)['polygon_source'];entry(111,[[.34,.5],[2180,.5],[2450,3],[2800,9],[3400,18],[4000,23],[4500,26],[4762.7,27],p[2],p[3]],notes=['原生顶部黑色扫描轨已确认，按可见纸沿逐段裁除；纸面延伸到源边的部分保留。'])
p=rec(113)['polygon_source'];entry(113,[[126,84],[1700,83],[3400,88],[5102.65,88],p[2],p[3],[55,130],[72,99],[95,87]],notes=['原生顶部黑轨及白色扫描台已确认，沿实体纸的上缘去除；保留原左右和底边。'])
saveall()
# Mat holes: threshold only within manually checked aperture boxes, include shadow to true cut wall.
for n,boxes in {207:[(2310,1060,2460,1290),(2835,1090,2985,1325)],208:[(2090,5130,2250,5370),(2620,5145,2780,5390)]}.items():
 a=np.array(Image.open(f'D:/扫描件/IMG_20260729_{n:04d}.png').convert('RGB'));holes=[]
 for x0,y0,x1,y1 in boxes:
  b=a[y0:y1,x0:x1];m=((b.min(2)>231)&((b.max(2).astype(int)-b.min(2))<20)).astype('uint8');c=max(cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)[0],key=cv2.contourArea);mask=np.zeros(m.shape,'uint8');cv2.drawContours(mask,[c],-1,1,-1);mask=cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((5,5),'uint8'));c=max(cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)[0],key=cv2.contourArea);c=cv2.approxPolyDP(c,1.5,True)[:,0]+[x0,y0];holes.append(c.tolist())
 entry(n,rec(n)['polygon_source'],holes=holes,notes=['原生局部确认两处长条安装通孔，补真实透明孔，保留周围实体及切口阴影。'])
saveall()
# Follow actual rounded textile boundary rather than four corner rectangle.
for n in [214,215,216,217]:
 a=np.array(Image.open(f'D:/扫描件/IMG_20260729_{n:04d}.png').convert('RGB'));g=cv2.GaussianBlur(a.mean(2).astype('float32'),(7,7),1.5);m=(g<225).astype('uint8');m[:150]=0;m[6000:]=0;m[:,:200]=0;m[:,4900:]=0;m=cv2.morphologyEx(m,cv2.MORPH_CLOSE,np.ones((15,15),'uint8'));c=max(cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_NONE)[0],key=cv2.contourArea)[:,0].astype('float32')[::4]
 # Closed contour, smooth tiny scanner noise, refine to strongest local outside gradient.
 k=7;cs=np.vstack([c[-k:],c,c[:k]]);cs=cv2.GaussianBlur(cs[:,None,:],(1,13),2)[:,0];c=cs[k:-k];t=np.roll(c,-3,0)-np.roll(c,3,0);normal=np.stack([t[:,1],-t[:,0]],1);normal/=np.maximum(np.linalg.norm(normal,axis=1,keepdims=True),1e-6)
 # cv2 external is clockwise image coordinates; determine outward direction empirically.
 def sample(v):return cv2.remap(g,v[:,0].astype('float32')[None],v[:,1].astype('float32')[None],cv2.INTER_LINEAR)[0]
 if np.mean(sample(c+normal*10)-sample(c-normal*10))<0:normal=-normal
 offsets=np.arange(-32,9,dtype='float32');scores=[]
 for off in offsets:scores.append(sample(c+normal*(off+3))-sample(c+normal*(off-3)))
 scores=np.asarray(scores);best=offsets[scores.argmax(0)]+2;c=c+normal*best[:,None]
 cs=np.vstack([c[-k:],c,c[:k]]);cs=cv2.GaussianBlur(cs[:,None,:],(1,7),1)[:,0];c=cs[k:-k];c=cv2.approxPolyDP(c[:,None,:],.8,True)[:,0]
 entry(n,c,notes=['本轮按布垫实体包边和圆角提取外轮廓，清除原四点矩形四角的扫描台，保留浅色包边。'])
 saveall()
# Contact evidence for every candidate, quarter-scale render for visual proof.
for e in fixes:
 n=int(Path(e['name']).stem.rsplit('_',1)[1]);im=Image.open(Path('D:/扫描件')/e['name']).convert('RGB');im.thumbnail((1500,1500));sc=np.array([im.width/5104,im.height/7016]);poly=np.asarray(e['polygon_source'])*sc;holes=[np.asarray(h)*sc for h in e['holes_source']];r,_=bp.render(im,poly,e['angles_ccw'][0],1,holes=holes);r.save(OUT/f'candidate_{n:03d}.png');flat=bp.flatten(r,(950,1150));source=im.copy();source.thumbnail((830,1150));d=ImageDraw.Draw(source);d.line([tuple(v*[source.width/im.width,source.height/im.height]) for v in poly]+[tuple(poly[0]*[source.width/im.width,source.height/im.height])],fill='red',width=2);out=Image.new('RGB',(1850,1200),(180,180,180));out.paste(source,(0,35));out.paste(flat,(870,35));ImageDraw.Draw(out).text((20,10),e['name']+' source boundary | candidate RGBA',fill='black');out.save(OUT/f'candidate_review_{n:03d}.jpg',quality=91)
print('saved candidates',len(fixes))
