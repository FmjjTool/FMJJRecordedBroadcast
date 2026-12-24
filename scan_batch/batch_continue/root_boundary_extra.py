from pathlib import Path
import json,sys,numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
from batch_pipeline import render,flatten
POLYS={51:[[0,0],[985,2],[983,1322],[0,1318]],241:[[124,275],[394,278],[397,271],[398,175],[400,161],[407,147],[417,135],[432,127],[449,124],[463,126],[480,135],[490,146],[498,162],[502,179],[502,275],[507,279],[768,282],[780,286],[792,297],[797,312],[797,1243],[791,1259],[780,1271],[767,1276],[119,1270],[106,1266],[96,1256],[92,1243],[93,820],[98,809],[107,802],[121,798],[201,798],[203,753],[122,751],[110,747],[100,737],[95,724],[95,307],[98,294],[109,281]]}
path=HERE/'root_boundaries.json';rows=json.loads(path.read_text(encoding='utf-8'))
for n,p in POLYS.items():
 name=f'IMG_20260729_{n:04d}.png';im=Image.open(Path('D:/扫描件')/name).convert('RGB');review=Image.open(HERE/'root_boundary_review'/f'{n:04d}.jpg');scale=np.array(review.size)/np.array(im.size)
 q=np.array(p,dtype=float)/scale;angle=90.05 if n==51 else 90.2
 row={'name':name,'polygons_source':[q.tolist()],'angle_ccw':angle,'physical_boundary_reviewed':True,'notes':['按整件实体外轮廓去除扫描床与灰色阴影，保留白纸、透明插舌和连接书脊；未重画物件。','边缘细节为人工定位，透明材质内部保留真实扫描外观。']}
 rows=[r for r in rows if r['name']!=name]+[row]
 preview=im.copy();preview.thumbnail((1600,1600));s=np.array(preview.size)/np.array(im.size);result,m=render(preview,q*s,angle,1.0);flatten(result,(1400,1400)).save(HERE/'root_boundary_review'/f'{n:04d}_extra_preview.jpg',quality=95)
path.write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
