from pathlib import Path
from PIL import Image,ImageDraw
import sys,json
sys.path.insert(0,str(Path(__file__).parents[2]/'vendor'))
import cv2
import numpy as np

HERE=Path(__file__).parent
DB=HERE.parent/'qc_boundaries.json'
ROOT=Path('D:/扫描件')
# Coordinates drawn at 1800 px scan height; classification remains one whole object.
spec={
81:{'bag':[(413,456),(644,427),(649,551),(657,662),(672,763),(693,824),(688,849),(680,865),(466,887),(453,871),(444,837),(436,753),(430,667),(423,568)],'bead':(521,378,564,420),'roi':(495,0,640,486),'hsv':(14,43,24),'angle':-6.7,'holes':[[(579,0),(590,0),(590,29),(584,67),(577,95),(574,116),(570,122),(568,108),(574,77),(578,40)]]},
82:{'bag':[(656,443),(886,456),(891,478),(883,565),(880,687),(879,832),(872,872),(864,890),(650,884),(639,865),(634,842),(640,792),(649,663),(657,520)],'bead':(747,390,789,432),'roi':(730,0,810,500),'hsv':(14,43,23),'angle':3.3,'holes':[[(776,0),(781,0),(781,61),(778,114),(774,144),(774,176),(778,216),(782,251),(785,289),(781,314),(780,285),(777,247),(770,211),(766,176),(765,141),(769,105),(773,59)]]},
242:{'bag':[(553,424),(646,415),(788,421),(791,446),(788,558),(795,682),(800,815),(797,840),(784,858),(563,858),(552,831),(543,798),(548,707),(553,603),(557,486)],'bead':(642,367,690,411),'roi':(365,0,700,476),'hsv':(23,53,24),'angle':-0.7},
243:{'bag':[(483,382),(713,400),(704,431),(699,528),(696,647),(690,763),(679,810),(668,835),(446,813),(438,798),(433,777),(443,706),(453,591),(468,482)],'bead':(582,342,630,388),'roi':(425,0,705,438),'hsv':(23,53,21),'angle':5.4,'holes':[[(643,112),(650,137),(653,160),(651,180),(647,198),(642,211),(647,183),(648,160),(646,136)]]},
}
entries=json.loads(DB.read_text(encoding='utf-8'))
for sid,sp in spec.items():
 im=Image.open(ROOT/f'IMG_20260729_{sid:04d}.png').convert('RGB');a=np.array(im);h,w=a.shape[:2];scale=h/1800
 def pt(p):return (round(p[0]*scale),round(p[1]*scale))
 def poly(p):return np.array([pt(x) for x in p],np.int32)
 mask=np.zeros((h,w),np.uint8)
 cv2.fillPoly(mask,[poly(sp['bag'])],255)
 x0,y0,x1,y1=[round(x*scale) for x in sp['roi']]
 hsv=cv2.cvtColor(a[y0:y1,x0:x1],cv2.COLOR_RGB2HSV);lo,hi,sat=sp['hsv']
 cord=np.uint8((hsv[:,:,0]>=lo)&(hsv[:,:,0]<=hi)&(hsv[:,:,1]>=sat))*255
 cord=cv2.morphologyEx(cord,cv2.MORPH_CLOSE,np.ones((5,5),np.uint8))
 count,lab,stats,_=cv2.connectedComponentsWithStats(cord,8)
 keep=np.zeros_like(cord)
 for n in range(1,count):
  if stats[n,cv2.CC_STAT_AREA]>=70:keep[lab==n]=255
 mask[y0:y1,x0:x1]=cv2.bitwise_or(mask[y0:y1,x0:x1],keep)
 bx0,by0,bx1,by1=sp['bead'];center=pt(((bx0+bx1)/2,(by0+by1)/2));axes=pt(((bx1-bx0)/2,(by1-by0)/2));cv2.ellipse(mask,center,axes,0,0,360,255,-1)
 # Short gaps are caused by out-of-focus cord and knots; close within 8
 # preview pixels, preserving the large transparent space between strands.
 mask=cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((31,31),np.uint8))
 contours,hy=cv2.findContours(mask,cv2.RETR_CCOMP,cv2.CHAIN_APPROX_SIMPLE)
 outer=[];holes=[]
 for i,c in enumerate(contours):
  if cv2.contourArea(c)<50:continue
  ap=cv2.approxPolyDP(c,1.1,True)[:,0,:].tolist()
  (holes if hy[0,i,3]>=0 else outer).append(ap)
 outer.sort(key=lambda p:cv2.contourArea(np.array(p,np.int32)),reverse=True)
 holes.extend([poly(p).tolist() for p in sp.get('holes',[])])
 # All visible cord should stay connected through knot, pearl and body.
 print(sid,'outer',len(outer),'areas',[round(cv2.contourArea(np.array(p,np.int32))) for p in outer[:5]],'holes',len(holes))
 e={'name':f'IMG_20260729_{sid:04d}.png','polygons_source':outer[:1],'holes_source':holes,'angles_ccw':[sp['angle']],
 'recommended_type':'single_irregular','confidence':'medium','boundary_basis':'manual full physical bag outline; native HSV cord selection and pearl ellipse; no gray shadow mask',
 'notes':'袋体按实体整袋外沿保全，黄色/绿色细绳按原图颜色分割，白珠局部椭圆补全；排除扫描床阴影及绳间空隙。细绳在扫描边界处本已出框，不能重建缺失部分；虚焦绳边需原生复核。'}
 entries=[v for v in entries if v['name']!=e['name']];entries.append(e)
 alpha=Image.new('L',im.size);dr=ImageDraw.Draw(alpha)
 for p in outer[:1]:dr.polygon([tuple(x) for x in p],fill=255)
 for p in holes:dr.polygon([tuple(x) for x in p],fill=0)
 rgba=im.convert('RGBA');rgba.putalpha(alpha);rgba=rgba.crop(rgba.getbbox());rgba.thumbnail((1000,1500));rgba=rgba.rotate(sp['angle'],expand=True,resample=Image.Resampling.BICUBIC);rgba.thumbnail((1000,1500));bg=Image.new('RGBA',rgba.size,(215,230,245,255));bg.alpha_composite(rgba);bg.convert('RGB').save(HERE/f'{sid:04d}_manual_cutout.jpg',quality=95)
DB.write_text(json.dumps(entries,ensure_ascii=False,indent=2),encoding='utf-8')
print('entries',len(entries))
