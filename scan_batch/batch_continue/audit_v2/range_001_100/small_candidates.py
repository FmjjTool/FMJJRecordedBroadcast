from pathlib import Path
import sys,json,math
import numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parents[1]));import batch_pipeline as bp
cv2=bp.cv2
BASE=Path('D:/扫描件处理_全量_20261222/01_逐张处理')
fixes=[]

def preview(n,src,poly,angle,suffix=''):
    out,_=bp.render(src,poly,angle,1.)
    out.save(HERE/f'small_{n:04d}{suffix}_candidate.png',compress_level=2)
    bp.flatten(out,(1000,1200)).save(HERE/f'small_{n:04d}{suffix}_candidate.jpg',quality=96)
    overlay=src.copy();d=ImageDraw.Draw(overlay);d.line([tuple(q) for q in poly]+[tuple(poly[0])],fill='#00cc40',width=2)
    overlay.thumbnail((1400,1700));overlay.save(HERE/f'small_{n:04d}{suffix}_edges.jpg',quality=97)

for n in [14,75]:
    r=json.loads((BASE/f'IMG_20260729_{n:04d}'/'处理记录.json').read_text(encoding='utf-8'));src=Image.open(r['source']).convert('RGB');arr=np.asarray(src);old=np.array(r['pieces'][0]['polygon_source'])
    if n==14:
        chroma=arr.max(2).astype(np.int16)-arr.min(2).astype(np.int16)
        m=(chroma>16).astype(np.uint8);m=cv2.morphologyEx(m,cv2.MORPH_CLOSE,np.ones((9,9),np.uint8))
        cs,_=cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_NONE);c=max(cs,key=cv2.contourArea)
        m=np.zeros(m.shape,np.uint8);cv2.drawContours(m,[c],-1,1,-1)
        expanded=cv2.dilate(m,np.ones((21,21),np.uint8))
        m|=expanded&(arr.mean(2)<155).astype(np.uint8)
        m=cv2.dilate(m,np.ones((5,5),np.uint8))
        cs,_=cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE);poly=cv2.approxPolyDP(max(cs,key=cv2.contourArea),.7,True).reshape(-1,2).astype(float)
    else:
        # Search inward from the existing conservative contour. A strong
        # outer edge of the solid white acrylic is retained; no print mask.
        tmp=np.zeros(arr.shape[:2],np.uint8);cv2.fillPoly(tmp,[np.round(old).astype(np.int32)],255)
        cs,_=cv2.findContours(tmp,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_NONE);c=max(cs,key=cv2.contourArea).reshape(-1,2).astype(float)
        p=c[::7]; tangent=np.roll(c,-28,axis=0)-np.roll(c,28,axis=0);tangent=tangent[::7];tangent/=np.maximum(np.linalg.norm(tangent,axis=1)[:,None],.01)
        normal=np.column_stack((tangent[:,1],-tangent[:,0]))
        test=p+normal*8
        inside=tmp[np.clip(test[:,1].astype(int),0,tmp.shape[0]-1),np.clip(test[:,0].astype(int),0,tmp.shape[1]-1)]>0
        normal[inside]*=-1
        ds=np.arange(-50,5,.5);xy=p[:,None,:]+normal[:,None,:]*ds[None,:,None]
        color=cv2.GaussianBlur(arr.astype(np.float32),(0,0),1.3)
        vals=cv2.remap(color,xy[:,:,0].astype(np.float32),xy[:,:,1].astype(np.float32),cv2.INTER_LINEAR)
        grad=np.linalg.norm(np.gradient(vals,axis=1),axis=2)
        score=grad*np.exp(-((ds+15)/35)**2)[None,:]
        idx=score.argmax(1);distance=ds[idx];strength=grad[np.arange(len(p)),idx]
        distance[strength<3]=0
        # Median suppresses isolated highlights and retains little tips.
        from statistics import median
        distance=np.array([median(np.roll(distance,k)[i] for k in range(-3,4)) for i in range(len(distance))])
        poly=p+normal*distance[:,None]
    angle=r['pieces'][0]['angle_ccw'];preview(n,src,poly,angle)
    fixes.append(dict(name=r['name'],polygon_source=poly.tolist(),angles_ccw=[angle],holes_source=r['pieces'][0].get('holes_source',[]),notes=['2026-12-23 native visual audit: physical outside edge refined; white stitched/solid acrylic rim retained; scanner bed outside removed.']))

n=76;r=json.loads((BASE/f'IMG_20260729_{n:04d}'/'处理记录.json').read_text(encoding='utf-8'));src=Image.open(r['source']).convert('RGB');arr=np.asarray(src);angles=[]
for p in r['pieces']:
    angle=p['angle_ccw']
    if p['index'] in (3,4):
        poly=np.array(p['polygon_source']);lo=np.floor(poly.min(0)).astype(int);hi=np.ceil(poly.max(0)).astype(int);a=arr[lo[1]:hi[1],lo[0]:hi[0]]
        h,w=a.shape[:2];crop=a[int(h*.4):int(h*.6),int(w*.18):int(w*.82)]
        edges=cv2.Canny(cv2.cvtColor(crop,cv2.COLOR_RGB2GRAY),40,100)
        lines=cv2.HoughLinesP(edges,1,np.pi/1800,threshold=70,minLineLength=w*.35,maxLineGap=30)
        candidates=[]
        if lines is not None:
            for x1,y1,x2,y2 in lines.reshape(-1,4):
                ang=math.degrees(math.atan2(y2-y1,x2-x1));ang=(ang+90)%180-90
                if abs(ang)<20:candidates.append(ang)
        if candidates:angle=float(np.median(candidates))
        preview(n,src,poly,angle,f'_{p["index"]}')
        print('base angle',p['index'],angle,candidates,flush=True)
    angles.append(angle)
fixes.append(dict(name=r['name'],polygons_source=[p['polygon_source'] for p in r['pieces']],angles_ccw=angles,holes_source=[],notes=['2026-12-23 visual audit: bases leveled by the physical slot, preserving circle and all four pieces; absolute total rotations.']))
(HERE/'small_fixes.json').write_text(json.dumps(fixes,ensure_ascii=False,indent=2),encoding='utf-8')
