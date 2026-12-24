from pathlib import Path
import json,sys,hashlib
import numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
ROOT=HERE.parent
sys.path.insert(0,str(ROOT.parent/'vendor'))
import cv2

def load(num):
 p=next(Path('D:/扫描件').glob('*_%04d.png'%num))
 im=Image.open(p).convert('RGB');s=im.copy();s.thumbnail((1600,1600),Image.Resampling.LANCZOS)
 return p,im,s,np.asarray(s)

def threshold_poly(a,thr,roi=None):
 gray=cv2.cvtColor(a,cv2.COLOR_RGB2GRAY)
 m=(gray<thr).astype(np.uint8)
 if roi:
  x0,y0,x1,y1=roi;m[:y0]=0;m[y1:]=0;m[:,:x0]=0;m[:,x1:]=0
 m=cv2.morphologyEx(m,cv2.MORPH_CLOSE,np.ones((5,5),np.uint8))
 cs,_=cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_NONE)
 c=max(cs,key=cv2.contourArea)
 return cv2.approxPolyDP(c,.55,True).reshape(-1,2).astype(float)

def diag(num,s,poly):
 d=s.copy();dr=ImageDraw.Draw(d);pts=[tuple(p) for p in poly]
 dr.line(pts+[pts[0]],fill='#ff0000',width=2)
 d.save(HERE/('%04d_polygon_overlay.jpg'%num),quality=97)
 m=np.zeros((s.height,s.width),np.uint8);cv2.fillPoly(m,[np.round(poly*16).astype(np.int32)],255,lineType=cv2.LINE_AA,shift=4)
 check=np.zeros((s.height,s.width,3),np.uint8);yy,xx=np.mgrid[:s.height,:s.width];check[:]=np.where(((xx//14+yy//14)%2)[...,None],225,245)
 bg=Image.fromarray(check);bg.paste(s,mask=Image.fromarray(m));bg.save(HERE/('%04d_mask_preview.jpg'%num),quality=97)

def smooth_manual(points,spacing=3):
 # Catmull-Rom interpolation through manually observed source boundary marks.
 pts=np.asarray(points,float);padded=np.vstack([pts[0],pts,pts[-1]])
 out=[]
 for i in range(1,len(padded)-2):
  p0,p1,p2,p3=padded[i-1:i+3]
  count=max(2,int(np.linalg.norm(p2-p1)/spacing))
  for t in np.linspace(0,1,count,endpoint=False):
   out.append(.5*((2*p1)+(-p0+p2)*t+(2*p0-5*p1+4*p2-p3)*t*t+(-p0+3*p1-3*p2+p3)*t*t*t))
 out.append(pts[-1]);return np.array(out)

def fan55():
 p,im,s,a=load(55)
 marks=[[1124,0],[1133,80],[1134,180],[1129,250],[1120,320],[1107,420],[1090,510],[1064,610],[1031,710],[989,810],[933,910],[878,980],[817,1050],[746,1120],[655,1200],[550,1280],[438,1350],[340,1400],[214,1450],[81,1490],[0,1510]]
 arc=smooth_manual(marks,4)
 gray=cv2.GaussianBlur(cv2.cvtColor(a,cv2.COLOR_RGB2GRAY).astype(np.float32),(5,5),0)
 tangent=np.gradient(arc,axis=0);normal=np.column_stack([tangent[:,1],-tangent[:,0]]);normal/=np.linalg.norm(normal,axis=1)[:,None]
 offsets=np.arange(-15,31,dtype=float)
 v=arc[:,None,:]+normal[:,None,:]*offsets[None,:,None]
 mx=v[:,:,0].astype(np.float32);my=v[:,:,1].astype(np.float32)
 val=cv2.remap(gray,mx,my,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
 diff=val[:,4:]-val[:,:-4]
 # The strongest outward light transition is near the observed fabric edge.
 scores=diff+.08*offsets[2:-2][None,:]
 valid=diff>1.2
 # Prefer the outermost coherent fabric-to-background transition; folds
 # and textured white fibres make the strongest inner transition unsafe.
 last=np.where(valid,np.arange(diff.shape[1])[None,:],-1).max(1)
 pick=np.where(last>=0,last,np.argmax(scores,axis=1))+2
 off=offsets[pick]
 off=np.array([np.median(off[max(0,i-4):i+5]) for i in range(len(off))])
 innerpick=np.argmax(diff-.045*np.abs(offsets[2:-2])[None,:]**2,axis=1)+2
 inner=offsets[innerpick]+1
 inner=np.array([np.median(inner[max(0,i-4):i+5]) for i in range(len(inner))])
 blend=np.clip((arc[:,1]-880)/160,0,1)
 off=inner*(1-blend)+off*blend
 refined=arc+normal*off[:,None]
 refined=np.clip(refined,[0,0],[s.width-1,s.height-1]);refined[0,1]=0;refined[-1,0]=0
 poly=np.vstack([[0,0],refined])
 diag(55,s,poly)
 return p,im,s,poly

def main():
 rows=[]
 def add(num,p,im,s,native,angle,notes):
  scale=np.array([s.width/im.width,s.height/im.height])
  poly=native*scale
  diag(num,s,poly)
  rows.append({'name':p.name,'polygon_source':np.round(native,3).tolist(),'angle_ccw':angle,'notes':notes,'source_size':list(im.size),'source_sha256':hashlib.sha256(p.read_bytes()).hexdigest(),'diagnostic':str(HERE/('%04d_polygon_overlay.jpg'%num))})
  # Native source pixels with the chosen boundary overlaid.
  full=np.asarray(im)
  perim=np.vstack([native,native[0]])
  lens=np.linalg.norm(np.diff(perim,axis=0),axis=1);cum=np.r_[0,np.cumsum(lens)]
  marks=np.linspace(0,cum[-1],9,endpoint=False)
  sheet=Image.new('RGB',(3*512,3*544),'#dde5ec');dd=ImageDraw.Draw(sheet)
  for j,dist in enumerate(marks):
   i=min(np.searchsorted(cum,dist,side='right')-1,len(lens)-1);f=(dist-cum[i])/max(lens[i],1e-6);q=perim[i]*(1-f)+perim[i+1]*f
   x0=int(np.clip(round(q[0])-256,0,im.width-512));y0=int(np.clip(round(q[1])-256,0,im.height-512))
   tile=im.crop((x0,y0,x0+512,y0+512));d=ImageDraw.Draw(tile)
   pts=[(float(x-x0),float(y-y0)) for x,y in native];d.line(pts+[pts[0]],fill='red',width=2)
   xx=(j%3)*512;yy=(j//3)*544;sheet.paste(tile,(xx,yy+32));dd.text((xx+5,yy+8),'native %d,%d'%(x0,y0),fill='black')
  sheet.save(HERE/('%04d_native_boundary_checks.jpg'%num),quality=97)
 p,im,s,poly=fan55()
 native=poly/[s.width/im.width,s.height/im.height]
 add(55,p,im,s,native,0.0,'Dense observed outer fan arc; keep all in-frame fan fabric and ribs. Source is already clipped at the top and left; missing out-of-frame material is not reconstructed. The silhouette is filled and no threshold holes are cut into pale fabric. Minor folded rim and edge shadow may remain. Native boundary patches visually checked.')
 p,im,s,a=load(206)
 full=np.asarray(im);scale=np.array([s.width/im.width,s.height/im.height])
 gray=cv2.cvtColor(full,cv2.COLOR_RGB2GRAY);mask=(gray<225).astype(np.uint8)
 roi=np.round(np.array([50,523,1000,1480])/[scale[0],scale[1],scale[0],scale[1]]).astype(int)
 x0,y0,x1,y1=roi;mask[:y0]=0;mask[y1:]=0;mask[:,:x0]=0;mask[:,x1:]=0
 cs,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE);body=max(cs,key=cv2.contourArea)
 mask[:]=0;cv2.drawContours(mask,[body],-1,255,cv2.FILLED)
 right=[[539,17],[554,20],[567,27],[578,39],[585,53],[587,69],[584,91],[580,120],[576,160],[573,200],[571,245],[570,285],[571,330],[573,375],[577,420],[583,470],[590,515],[592,545]]
 left=[[482,545],[484,515],[489,470],[493,425],[496,380],[498,330],[498,290],[497,240],[494,180],[490,120],[487,80],[487,65],[490,49],[498,34],[510,24],[525,18],[539,17]]
 handle=np.vstack([smooth_manual(right,2),smooth_manual(left,2)]) /scale
 cv2.fillPoly(mask,[np.round(handle).astype(np.int32)],255)
 cs,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_NONE);native=cv2.approxPolyDP(max(cs,key=cv2.contourArea),1.5,True).reshape(-1,2).astype(float)
 add(206,p,im,s,native,180.0,'Full fan body joined to manually traced complete clear handle, including rounded handle top. Fill the outer silhouette; do not punch out uncertain handle holes. Native handle and edge patches visually checked. Slight clear-plastic edge/shadow is intentionally retained to avoid clipping real material.')
 for num,thr,roi,angle,note in [(324,175,(9,60,1130,1500),181.474,'Actual dark box exterior only. Left scanner border and top scanner line excluded. Bunny-shaped internal white area is retained because this polygon describes the exterior only. The 1.474 degree fine angle comes from the native top straight edge.'),(207,248,(80,150,1080,1200),184.505,'Complete pale circular fan with the real top notch; external silhouette only, small attachment slots retained opaque rather than risking removal of pale material. The 4.505 degree fine angle comes from the native straight notch edge. Minor pale edge/shadow is retained to protect the actual rim.'),(208,248,(60,280,1080,1320),1.599,'Complete pale circular fan with the real lower notch; external silhouette only, small attachment slots retained opaque rather than risking removal of pale material. The 1.599 degree fine angle comes from the native straight notch edge. Minor pale edge/shadow is retained to protect the actual rim.')]:
  p,im,s,a=load(num);scale=np.array([s.width/im.width,s.height/im.height]);r=np.round(np.array(roi)/[scale[0],scale[1],scale[0],scale[1]]).astype(int)
  native=threshold_poly(np.asarray(im),thr,tuple(r));add(num,p,im,s,native,angle,note+' Native boundary patches visually checked.')
 (ROOT/'manual_boundaries.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
 print(json.dumps([{'name':r['name'],'points':len(r['polygon_source']),'angle':r['angle_ccw']} for r in rows]))

if __name__=='__main__':main()
