from pathlib import Path
import json,sys,math
import numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parents[1]));import batch_pipeline as bp
cv2=bp.cv2
BASE=Path('D:/扫描件处理_全量_20261222/01_逐张处理')

def fit_border(arr,p0,p1):
    v=p1-p0;length=np.linalg.norm(v);u=v/length;n=np.array([-u[1],u[0]])
    ts=np.linspace(.04,.96,350);ds=np.arange(-200,201,.5)
    centers=p0+ts[:,None]*v
    coords=centers[:,None,:]+ds[None,:,None]*n
    vals=cv2.remap(cv2.GaussianBlur(arr.astype(np.float32),(0,0),1.2),coords[:,:,0].astype(np.float32),coords[:,:,1].astype(np.float32),cv2.INTER_LINEAR)
    grad=np.linalg.norm(np.gradient(vals,axis=1),axis=2)
    # Scanner to photo boundary is the brightest broad rise in texture/color.
    mx=grad.max(1);pts=coords[np.arange(len(ts)),grad.argmax(1)]
    k=mx>4
    pts=pts[k]
    for _ in range(6):
        vx,vy,x0,y0=cv2.fitLine(pts.astype(np.float32),cv2.DIST_HUBER,0,.01,.01).ravel()
        err=np.abs((pts[:,0]-x0)*vy-(pts[:,1]-y0)*vx)
        pts=pts[err<max(3,np.percentile(err,70)*1.8)]
    return np.array([x0,y0]),np.array([vx,vy]),pts

def inter(l1,l2):
    a,v,_=l1;b,w,_=l2
    t=np.linalg.solve(np.column_stack((v,-w)),b-a)[0]
    return a+t*v

fixes=[]
for n in [84,85]:
    r=json.loads((BASE/f'IMG_20260729_{n:04d}'/'处理记录.json').read_text(encoding='utf-8'));src=Image.open(r['source']).convert('RGB');arr=np.asarray(src)
    old=np.array(r['pieces'][0]['polygon_source']);p0,p1,p2,p3=old
    top=fit_border(arr,p0,p1);bottom=fit_border(arr,p3,p2)
    if n==84:
        right=fit_border(arr,p1,p2);left=(np.array([0.,0.]),np.array([0.,1.]),None)
    else:
        left=fit_border(arr,p0,p3);right=(np.array([src.width-1.,0.]),np.array([0.,1.]),None)
    p=np.array([inter(top,left),inter(top,right),inter(bottom,right),inter(bottom,left)])
    p[:,0]=p[:,0].clip(0,src.width-1);p[:,1]=p[:,1].clip(0,src.height-1)
    angle=r['pieces'][0]['angle_ccw']
    out,_=bp.render(src,p,angle,1.0);out.save(HERE/f'photo_{n:04d}_candidate.png',compress_level=2);bp.flatten(out,(1200,1100)).save(HERE/f'photo_{n:04d}_candidate.jpg',quality=95)
    overlay=src.copy();d=ImageDraw.Draw(overlay);d.line([tuple(q) for q in p]+[tuple(p[0])],fill='#00cc40',width=2)
    ev=Image.new('RGB',(1800,1200),'#ddd');dd=ImageDraw.Draw(ev)
    thumb=overlay.copy();thumb.thumbnail((650,1100));ev.paste(thumb,(10,40))
    for j,(x,y) in enumerate(p):
        cr=overlay.crop((int(x)-260,int(y)-250,int(x)+260,int(y)+250));ev.paste(cr,(680+(j%2)*550,40+(j//2)*550));dd.text((680+(j%2)*550,15+(j//2)*550),str(j),fill='black')
    ev.save(HERE/f'photo_{n:04d}_candidate_edges.jpg',quality=97)
    fixes.append(dict(name=r['name'],polygon_source=p.tolist(),angles_ccw=[angle],holes_source=[],notes=['2026-12-23 audit: source photographic paper edges fitted at native resolution; scanner bed removed without changing image scale or clipped scan edge.']))
    print(n,p.tolist(),flush=True)
(HERE/'photo_fixes.json').write_text(json.dumps(fixes,ensure_ascii=False,indent=2),encoding='utf-8')
