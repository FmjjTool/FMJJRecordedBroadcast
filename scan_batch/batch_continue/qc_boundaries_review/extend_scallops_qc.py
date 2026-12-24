import sys,json,math
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'vendor'))
import cv2,numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
path=HERE.parent/'qc_boundaries.json';data=json.loads(path.read_text(encoding='utf-8'))
base=next(x for x in data if x['name'].endswith('_0246.png'))
polys=[np.array(p,dtype=np.float32)/np.array([5104/1164,7016/1600],dtype=np.float32) for p in base['polygons_source']]
quads=[
    ([[167,143],[482,147],[478,785],[162,783]],[[203,132],[518,143],[493,782],[179,771]]),
    ([[561,131],[876,127],[885,770],[570,773]],[[598,126],[911,135],[893,772],[579,763]]),
    ([[173,835],[487,832],[493,1473],[178,1474]],[[179,860],[491,845],[524,1480],[209,1497]]),
    ([[580,825],[897,821],[908,1465],[593,1467]],[[568,823],[879,807],[919,1444],[607,1461]])]
out=[]
for p,(src,dst) in zip(polys,quads):
    m=cv2.getPerspectiveTransform(np.float32(src),np.float32(dst))
    out.append(cv2.perspectiveTransform(p.reshape(-1,1,2),m).reshape(-1,2).tolist())
circle=[[584+158*math.cos(t*2*math.pi/240),1049+158*math.sin(t*2*math.pi/240)] for t in range(240)]
data=[x for x in data if not x['name'].endswith(('_0247.png','_0248.png'))]
for n,ps in [(247,out),(248,[circle])]:
    im=Image.open(HERE/f'{n:04d}_source.jpg').convert('RGB');d=ImageDraw.Draw(im)
    for p in ps:d.line([tuple(x) for x in p]+[tuple(p[0])],fill='red',width=2)
    im.save(HERE/f'{n:04d}_manual_boundary.jpg',quality=94)
    native=[[[round(x*5104/1164),round(y*7016/1600)] for x,y in p] for p in ps]
    data.append({'name':f'IMG_20260729_{n:04d}.png','polygons_source':native,'expected_physical_count':len(ps),'notes':'手工核对完整物理外形；247为4张独立票纸，排除扫描床条；248圆形徽章按可见圆周保全浅白底，不能把背景阴影算物体。边界为缩图保守定点，原生细边仍需核验。','confidence':'medium','recommended_type':'multi_objects' if n==247 else 'single_irregular','boundary_basis':'manual 1600-high physical silhouette;247 repositions same ticket scallops by four measured physical corners;248 visible circle circumference'})
path.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8');print('added 0247 0248;',len(data),'entries')
