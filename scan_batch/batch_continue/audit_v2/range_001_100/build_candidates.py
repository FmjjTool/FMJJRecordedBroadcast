from pathlib import Path
import sys,json,math
import numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parents[1]))
import batch_pipeline as bp
cv2=bp.cv2
BASE=Path('D:/扫描件处理_全量_20261222/01_逐张处理')

def robust_line(y,x):
    keep=np.ones(len(y),bool)
    for _ in range(5):
        p=np.polyfit(y[keep],x[keep],1)
        err=np.abs(x-np.polyval(p,y))
        keep=err<max(4,float(np.percentile(err,75))*1.7)
    return float(p[0])

def banners():
    fixes=[]
    for n in range(33,47):
        r=json.loads((BASE/f'IMG_20260729_{n:04d}'/'处理记录.json').read_text(encoding='utf-8'))
        src=Image.open(r['source']).convert('RGB');a=np.asarray(src)
        chroma=a.max(2).astype(np.int16)-a.min(2).astype(np.int16)
        m=(chroma>16).astype(np.uint8)
        old=np.asarray(r['pieces'][0]['polygon_source'])
        m[:,:max(0,int(old[:,0].min())-250)]=0
        m[:,min(m.shape[1],int(old[:,0].max())+250):]=0
        m=cv2.morphologyEx(m,cv2.MORPH_CLOSE,np.ones((9,9),np.uint8))
        m=cv2.morphologyEx(m,cv2.MORPH_OPEN,np.ones((3,3),np.uint8))
        cs,_=cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        c=max(cs,key=cv2.contourArea)
        m=np.zeros(m.shape,np.uint8);cv2.drawContours(m,[c],-1,1,-1)
        # Track only the two long physical sides. White print touching the
        # scan's open end must remain part of the unobserved continuation.
        valid=np.where(m.sum(1)>2800)[0]
        valid=valid[valid>40]
        xl0=np.argmax(m[valid],axis=1);xr0=m.shape[1]-1-np.argmax(m[valid,::-1],axis=1)
        cleaned=m.copy()
        for y in range(0,max(1,int(valid.max())-180)):
            l=int(round(np.interp(y,valid,xl0)));rr=int(round(np.interp(y,valid,xr0)))
            cleaned[y]=0
            cleaned[y,l:rr+1]=1
        # 2026-12-24: the previous bottom convex hull bridged the curled corner
        # and dragged a 4-15 px scanner-white sliver along the whole closed end.
        # Closing fills the narrow white crease slits while following the real edge.
        cleaned=cv2.morphologyEx(cleaned,cv2.MORPH_CLOSE,np.ones((21,21),np.uint8))
        m=cv2.dilate(cleaned,np.ones((3,3),np.uint8))
        cs,_=cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        p=cv2.approxPolyDP(max(cs,key=cv2.contourArea),.8,True).reshape(-1,2).astype(float)
        rows=np.where(m.any(1))[0];ys=rows[(rows>rows.max()*.08)&(rows<rows.max()*.92)][::6]
        xl=np.argmax(m[ys],axis=1);xr=m.shape[1]-1-np.argmax(m[ys,::-1],axis=1)
        slope=(robust_line(ys,xl)+robust_line(ys,xr))/2
        angle=90-math.degrees(math.atan(slope))
        if r['pieces'][0]['angle_ccw']<0: angle-=180
        note=['2026-12-23 second visual audit: native woven/color edge reaches the physical edge; exclude scanner bed and recover areas cut by previous four-point polygon.','2026-12-24 closer edge check: convex-hull bridge at the closed end removed; outline follows woven edge (closes only narrow white crease slits).','Native pixel scale; single overall rotation only; no geometric stretch or fabrication.']
        fixes.append(dict(name=r['name'],polygon_source=p.tolist(),angles_ccw=[angle],holes_source=[],notes=note))
        out,_=bp.render(src,p,angle,1.0)
        preview=bp.flatten(out,(1500,700));preview.save(HERE/f'banner_{n:04d}_candidate.jpg',quality=95)
        # Show source edges at native scale, with new polygon edge in green.
        evidence=Image.new('RGB',(1640,280),'#dddddd');d=ImageDraw.Draw(evidence)
        drawing=src.copy();dd=ImageDraw.Draw(drawing);dd.line([tuple(q) for q in p]+[tuple(p[0])],fill='#00b83f',width=1)
        for k,t in enumerate([.12,.38,.65,.9]):
            y=int(rows.max()*t);xs=np.where(m[y])[0]
            for side,x in enumerate([xs.min(),xs.max()]):
                crop=drawing.crop((int(x)-100,y-100,int(x)+100,y+100))
                evidence.paste(crop,(20+k*410+side*200,55));d.text((20+k*410+side*200,20),f'{n:04d} side{side} y{y}',fill='black')
        evidence.save(HERE/f'banner_{n:04d}_candidate_edges.jpg',quality=97)
        print(n,len(p),angle,flush=True)
    (HERE/'banner_fixes.json').write_text(json.dumps(fixes,ensure_ascii=False,indent=2),encoding='utf-8')

if __name__=='__main__': banners()
