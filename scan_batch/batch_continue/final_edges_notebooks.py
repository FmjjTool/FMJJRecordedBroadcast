"""Trace the real notebook boards and visible wire, excluding the scanner halo."""
from pathlib import Path
import json,sys,hashlib
import numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent;sys.path.insert(0,str(HERE))
import batch_pipeline as pipe
cv2=pipe.cv2;Image.MAX_IMAGE_PIXELS=None
OUT=HERE/'final_edge_diagnostics'
BOARD={49:[[172,124],[824,125],[829,130],[837,1117],[833,1122],[174,1127],[172,1114],[165,1114],[162,139],[171,137]],50:[[194,173],[856,206],[812,1198],[808,1201],[153,1167],[149,1163]]}
ANG={49:179.22018216690265,50:183.24804707001692}

def notebook(a,n):
    h,w=a.shape[:2];sf=np.array([w/1018,h/1399]);p=np.array(BOARD[n],float)*sf
    mask=np.zeros((h,w),np.uint8);cv2.fillPoly(mask,[np.round(p).astype(np.int32)],255)
    gray=cv2.cvtColor(a,cv2.COLOR_RGB2GRAY).astype(np.float32)
    if n==49:ys=np.linspace(187,1067,23)
    else:ys=np.linspace(228,1110,23)
    evidence=[]
    for py in ys:
        if n==49:
            cover_x=825+(py-130)*(837-825)/(1117-130)
            box=(cover_x-4,py-14,cover_x+29,py+15)
        else:
            cover_x=194+(py-173)*(149-194)/(1163-173)
            box=(cover_x-30,py-15,cover_x+4,py+15)
        x0,y0,x1,y1=np.round(np.array(box)*np.r_[sf,sf]).astype(int)
        local=gray[y0:y1,x0:x1]
        # A vertical robust baseline is the actual adjacent scanner glass,
        # not the darker cast shadow of the board. White wire exceeds it.
        if n==49:background=np.median(gray[y0:y1,x1+20:x1+70],axis=1)
        else:background=np.median(gray[y0:y1,max(0,x0-70):x0-20],axis=1)
        delta=local-background[:,None]
        metal=((delta>11)&(local>150)).astype(np.uint8)
        metal=cv2.morphologyEx(metal,cv2.MORPH_CLOSE,np.ones((3,3),np.uint8))
        metal=cv2.dilate(metal,np.ones((5,5),np.uint8))*255
        # The outside ROI contains only the protruding two wire arms.
        mask[y0:y1,x0:x1]|=metal
        evidence.append({'wire_center_preview_y':float(py),'cover_x_preview':float(cover_x),'bright_wire_pixels':int((metal>0).sum())})
    mask=cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((3,3),np.uint8))
    cs,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    c=max(cs,key=cv2.contourArea);poly=cv2.approxPolyDP(c,.55,True).reshape(-1,2).astype(float)
    return poly,evidence,mask

def main():
    path=HERE/'final_edges.json';rows=json.loads(path.read_text(encoding='utf-8'));old={x['name']:hashlib.sha256(json.dumps(x,ensure_ascii=False,sort_keys=True).encode()).hexdigest() for x in rows if x['name'] not in ('IMG_20260729_0049.png','IMG_20260729_0050.png')}
    rows=[x for x in rows if x['name'] not in ('IMG_20260729_0049.png','IMG_20260729_0050.png')]
    for n in (49,50):
        with Image.open(pipe.SOURCE/f'IMG_20260729_{n:04d}.png') as opened:im=opened.convert('RGB')
        poly,evidence,mask=notebook(np.asarray(im),n)
        notes=['按盖板与后页实体外缘裁掉外围灰色扫描台，保留浅色印刷和白色书页。','金属线圈突出盖板部分依原生亮度差分分离，保留双线臂；线圈末端扫描虚焦和灰影交界仍待像素级精修。','保持上一版已确认的文字正向与总旋转角，不补画、不缩放。']
        rows.append({'name':f'IMG_20260729_{n:04d}.png','polygons_source':[poly.tolist()],'angle_ccw':ANG[n],'notes':notes,'boundary_status':'reviewed_board_wire_tips_need_refinement','angle_convention':'absolute_ccw_total_including_upright_orientation'})
        analysis=im.copy();analysis.thumbnail((1018,1399),Image.Resampling.LANCZOS);s=np.array([analysis.width/im.width,analysis.height/im.height]);rgba,_=pipe.render(analysis,poly*s,ANG[n],1.0)
        pipe.flatten(rgba,(1500,1500)).save(OUT/f'{n:04d}_candidate.jpg',quality=95)
        d=ImageDraw.Draw(analysis);d.line([tuple(q) for q in poly*s]+[tuple(poly[0]*s)],fill=(0,255,0),width=1);analysis.save(OUT/f'{n:04d}_outline.jpg',quality=95)
        (OUT/f'{n:04d}_wire_evidence.json').write_text(json.dumps(evidence,indent=2),encoding='utf-8')
        print(n,len(poly))
    assert all(hashlib.sha256(json.dumps(next(r for r in rows if r['name']==name),ensure_ascii=False,sort_keys=True).encode()).hexdigest()==h for name,h in old.items())
    path.write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8');print('rows',len(rows),'sha256',hashlib.sha256(path.read_bytes()).hexdigest())

if __name__=='__main__':main()
