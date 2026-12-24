from pathlib import Path
import sys,json,math
import numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parents[1]));import batch_pipeline as bp
cv2=bp.cv2
BASE=Path('D:/扫描件处理_全量_20261222/01_逐张处理')
fixes=[]
for n in [57,58,64,65]:
    r=json.loads((BASE/f'IMG_20260729_{n:04d}'/'处理记录.json').read_text(encoding='utf-8'))
    src=Image.open(r['source']).convert('RGB');im=np.asarray(src);polys=[]
    e_gold=None
    for p in reversed(r['pieces']):
        v=np.asarray(p['polygon_source']);lo=np.floor(v.min(0)-35).astype(int);hi=np.ceil(v.max(0)+35).astype(int);a=im[lo[1]:hi[1],lo[0]:hi[0]]
        if p['index']==2:
            sat=(a.max(2).astype(float)-a.min(2))/np.maximum(a.max(2),1)
            mask=cv2.morphologyEx((sat>.20).astype(np.uint8),cv2.MORPH_CLOSE,np.ones((9,9),np.uint8))
            cs,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_NONE);c=max(cs,key=cv2.contourArea)
            ce,wh,deg=cv2.fitEllipse(c);ce=np.asarray(ce)+lo;wh=np.asarray(wh)+2
            e_gold=wh.mean()/2
        else:
            center=(v.min(0)+v.max(0))/2+[0,18]
            gray=cv2.GaussianBlur(cv2.cvtColor(im,cv2.COLOR_RGB2GRAY).astype(np.float32),(0,0),1.4)
            theta=np.linspace(0,2*np.pi,720,endpoint=False)
            rr=np.arange(e_gold-16,e_gold+22,.5)
            xx=center[0]+np.cos(theta)[:,None]*rr;yy=center[1]+np.sin(theta)[:,None]*rr
            vals=cv2.remap(gray,xx.astype(np.float32),yy.astype(np.float32),cv2.INTER_LINEAR)
            grad=np.abs(np.gradient(vals,axis=1))
            score=grad*np.exp(-((rr-e_gold)/22)**2)[None,:]
            radii=rr[np.argmax(score,axis=1)]
            pts=np.column_stack((center[0]+np.cos(theta)*radii,center[1]+np.sin(theta)*radii)).astype(np.float32)
            for _ in range(5):
                ce,wh,deg=cv2.fitEllipse(pts.reshape(-1,1,2));ce=np.asarray(ce);wh=np.asarray(wh)
                ang=np.radians(deg);rot=np.array([[np.cos(ang),np.sin(ang)],[-np.sin(ang),np.cos(ang)]])
                q=(pts-ce)@rot.T/(wh/2);err=np.abs(np.linalg.norm(q,axis=1)-1)*e_gold
                pts=pts[err<max(3,float(np.percentile(err,75))*1.5)]
            wh+=2
            if n==64:
                wh+=5
            if n==65:
                # The low contrast reflected left rim was missed by the
                # gradient. The top, bottom and right physical rim support
                # a circle of the gold partner's native diameter.
                wh[:]=2*e_gold
        t=np.linspace(0,2*np.pi,720,endpoint=False);ang=np.radians(deg)
        xy=np.column_stack((np.cos(t)*wh[0]/2,np.sin(t)*wh[1]/2))
        rot=np.array([[np.cos(ang),-np.sin(ang)],[np.sin(ang),np.cos(ang)]])
        poly=xy@rot.T+ce
        polys.insert(0,poly.tolist())
        idx=p['index']
        output,_=bp.render(src,poly,p['angle_ccw'],1.0)
        output.save(HERE/f'coin_{n:04d}_{idx:02d}_candidate.png',compress_level=2)
        bp.flatten(output,(1000,1000)).save(HERE/f'coin_{n:04d}_{idx:02d}_candidate.jpg',quality=95)
        evidence=src.copy();d=ImageDraw.Draw(evidence);d.line([tuple(q) for q in poly]+[tuple(poly[0])],fill='#00d740',width=2)
        ev=Image.new('RGB',(1600,650),'#ddd');dd=ImageDraw.Draw(ev)
        whole=evidence.crop((lo[0],lo[1],hi[0],hi[1]));whole.thumbnail((600,600));ev.paste(whole,(10,40))
        for j,q in enumerate([poly[np.argmin(poly[:,1])],poly[np.argmax(poly[:,0])],poly[np.argmax(poly[:,1])],poly[np.argmin(poly[:,0])]]):
            x,y=np.round(q).astype(int);cr=evidence.crop((x-150,y-140,x+150,y+140));ev.paste(cr,(620+(j%2)*480,40+(j//2)*300))
        dd.text((10,10),f'{n:04d} piece {idx} physical metal perimeter candidate',fill='black')
        ev.save(HERE/f'coin_{n:04d}_{idx:02d}_candidate_edges.jpg',quality=96)
        print(n,idx,ce,wh,deg,flush=True)
    fixes.append(dict(name=r['name'],polygons_source=polys,angles_ccw=[p['angle_ccw'] for p in r['pieces']],holes_source=[],notes=['2026-12-23 visual audit: remove the scanner shadow outside the outer metal rim. Retain the reflective silver/gold physical rim, rather than using the printed circle.','Absolute total rotation; native unit scale.']))
(HERE/'coin_fixes.json').write_text(json.dumps(fixes,ensure_ascii=False,indent=2),encoding='utf-8')
