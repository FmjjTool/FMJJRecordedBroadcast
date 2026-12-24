import sys,json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'vendor'))
import cv2
import numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
OUT=[]
for num,rois in [(244,[(230,130,930,515),(225,515,910,890),(225,890,920,1270)]),(246,[(145,120,500,800),(540,110,905,790),(150,805,510,1490),(560,800,930,1485)])]:
    src=Image.open(HERE/f'{num:04d}_source.jpg').convert('RGB')
    a=np.array(src);hsv=cv2.cvtColor(a,cv2.COLOR_RGB2HSV)
    polygons=[]
    for x0,y0,x1,y1 in rois:
        m=((hsv[y0:y1,x0:x1,1]>7)&(hsv[y0:y1,x0:x1,2]<252)).astype('uint8')*255
        m=cv2.morphologyEx(m,cv2.MORPH_CLOSE,np.ones((5,5),np.uint8))
        cs,_=cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
        c=max(cs,key=cv2.contourArea)
        p=cv2.approxPolyDP(c,.85,True).reshape(-1,2)
        p+=np.array([x0,y0]);polygons.append(p.tolist())
    d=ImageDraw.Draw(src)
    for i,p in enumerate(polygons):
        d.line([tuple(x) for x in p]+[tuple(p[0])],fill=(255,0,0),width=2)
        d.text(tuple(p[0]),str(i+1),fill='red')
    src.save(HERE/f'{num:04d}_candidate.jpg',quality=94)
    OUT.append({'num':num,'polygons_preview':polygons})
(HERE/'scallop_candidates.json').write_text(json.dumps(OUT,ensure_ascii=False,indent=2),encoding='utf-8')
print([(x['num'],[len(p) for p in x['polygons_preview']]) for x in OUT])
