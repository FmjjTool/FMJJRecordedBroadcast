from pathlib import Path
import json,sys,importlib.util
import numpy as np
from PIL import Image,ImageDraw
BASE=Path('_smoking/scan_analysis/batch_continue').resolve();OUT=BASE/'audit_v2/range_101_220';sys.path.insert(0,str(BASE.parent/'vendor'));import cv2
spec=importlib.util.spec_from_file_location('bp',BASE/'batch_pipeline.py');bp=importlib.util.module_from_spec(spec);spec.loader.exec_module(bp)
old=json.loads(Path('D:/扫描件处理_全量_20261222/01_逐张处理/IMG_20260729_0164/处理记录.json').read_text(encoding='utf-8'))['pieces'][0];image=Image.open('D:/扫描件/IMG_20260729_0164.png').convert('RGB');a=np.array(image.crop((1750,5500,2400,6250)));d=a[:,:,0].astype('float32')-a[:,:,2];d=cv2.GaussianBlur(d,(9,9),2);m=(d>-.6).astype('uint8');m=cv2.morphologyEx(m,cv2.MORPH_CLOSE,np.ones((5,5),'uint8'))
for yy in range(240):
 y=yy+5500;l=round(1843-(y-5643)*.0697)-1750;r=round(2305-(y-5675)*.0697)-1750;m[yy,:l]=0;m[yy,r+1:]=0
c=max(cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_NONE)[0],key=cv2.contourArea)[:,0];idx=np.argmin(np.linalg.norm(c-[100,0],axis=1));c=np.roll(c,-idx,axis=0)
# Draw tail with measured chromatic separation and upper band rectangle; extract their union.
mask=np.zeros((7016,5104),'uint8');cv2.fillPoly(mask,[np.asarray(old['polygon_source']).round().astype('int32')],1);cv2.fillPoly(mask,[(c+[1750,5500]).astype('int32')],1);cc=max(cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_NONE)[0],key=cv2.contourArea);cc=cv2.approxPolyDP(cc,.7,True)[:,0];entry=dict(name='IMG_20260729_0164.png',polygon_source=cc.tolist(),angles_ccw=[old['angle_ccw']],holes_source=[],notes=['原生局部确认白色撕裂粘胶尾部属于实体，沿微弱色差及可见纹理保全到约y6190；只旋转拉直，未补画或缩放；极细纤维与白台低对比位置保留最小实体边缘。'])
(OUT/'tail_164_candidate.json').write_text(json.dumps(entry,ensure_ascii=False,indent=2),encoding='utf-8');r,_=bp.render(image,np.asarray(entry['polygon_source']),entry['angles_ccw'][0],1);r.save(OUT/'candidate_164.png',compress_level=2);flat=bp.flatten(r,(950,1500));flat.save(OUT/'candidate_review_164.jpg',quality=95)
# Tail overlay at actual source pixels.
qa=np.array(image.crop((1750,5500,2400,6250)));mm=mask[5500:6250,1750:2400];qa[mm==0]=qa[mm==0]*.4+[40,90,40];Image.fromarray(qa).save(OUT/'tail_review_164.jpg',quality=95);print(len(cc),r.size)
