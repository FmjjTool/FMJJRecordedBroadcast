from pathlib import Path
import json,sys,math
import numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE/'stitch'))
import native_stitch as ns
from batch_pipeline import level_angle,render,flatten
POLYS={
86:[[[108,265],[913,267],[914,1073],[110,1071]]],
88:[[[128,321],[903,335],[889,1113],[114,1098]]],
213:[[[712,164],[787,208],[160,1207],[86,1160]]],
218:[[[219,0],[691,0],[715,1099],[243,1107]]],
219:[[[271,0],[746,0],[820,1046],[350,1078]]],
220:[[[275,0],[749,0],[710,1093],[237,1075]]],
221:[[[244,0],[717,0],[778,1113],[306,1138]]],
223:[[[195,109],[889,165],[853,635],[155,578]],[[148,726],[846,700],[862,1166],[167,1194]]],
224:[[[128,129],[457,124],[479,1116],[149,1122]],[[491,119],[818,105],[866,1095],[537,1108]]],
226:[[[179,473],[839,488],[849,494],[860,508],[852,936],[845,950],[829,960],[170,944],[158,938],[152,925],[160,494],[165,483]]],
227:[[[168,487],[827,522],[837,529],[845,542],[827,973],[819,986],[806,994],[145,958],[133,949],[125,937],[147,506],[154,495]]],
}
rows=[]
out=HERE/'root_boundary_review'
for n,polys in POLYS.items():
 name=f'IMG_20260729_{n:04d}.png'
 im=Image.open(Path('D:/扫描件')/name).convert('RGB')
 arr=np.asarray(im);review=Image.open(out/f'{n:04d}.jpg')
 scale=np.array(review.size)/np.array(im.size)
 refined=[];proof=[];angles=[];thumbs=[]
 for j,p in enumerate(polys):
  ns.POLYS[n]=p
  q,e=ns.refine_polygon(n,arr,scale)
  refined.append(q.tolist());proof.append(e)
  a=level_angle(q,'single_rect')
  if n==213:
   edge=q[2]-q[1];a=math.degrees(math.atan2(edge[1],edge[0]))
  if n==223:a+=180
  angles.append(a)
  extra=90 if n in (86,88,218,221,224) else 270 if n in (219,220) else 180 if n in (226,227) else 0
  preview=im.copy();preview.thumbnail((1600,1600))
  small_scale=np.array(preview.size)/np.array(im.size)
  rendered,m=render(preview,q*small_scale,a+extra,1.0)
  thumbs.append(flatten(rendered,(800,600)))
 row={'name':name,'polygons_source':refined,'angles_ccw':angles,'physical_boundary_reviewed':True,'notes':['逐张核对实体白色底面，按实物外沿保留。仅原生单位尺度旋转；扫描边缘之外的缺失不补造。','浅色纸边与阴影仍需原像素复核，未声称像素级无边。'],'boundary_refinement':proof}
 rows.append(row)
 c=Image.new('RGB',(820,620*len(thumbs)),(220,220,220))
 for j,t in enumerate(thumbs):c.paste(t,((820-t.width)//2,j*620+(620-t.height)//2))
 c.save(out/f'{n:04d}_root_preview.jpg',quality=93)
 print(n,angles,flush=True)
 im.close()
(HERE/'root_boundaries.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
p=HERE/'root_orientation.json';o=json.loads(p.read_text(encoding='utf-8-sig'))
o['IMG_20260729_0224.png']={'1':90,'2':90}
o['IMG_20260729_0226.png']={'1':180}
p.write_text(json.dumps(o,ensure_ascii=False,indent=2),encoding='utf-8')
