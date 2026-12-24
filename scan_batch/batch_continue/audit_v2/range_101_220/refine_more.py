from pathlib import Path
import json,sys,importlib.util
import numpy as np
from PIL import Image,ImageDraw
BASE=Path('_smoking/scan_analysis/batch_continue').resolve();OUT=BASE/'audit_v2/range_101_220';sys.path.insert(0,str(BASE.parent/'vendor'));import cv2
spec=importlib.util.spec_from_file_location('bp',BASE/'batch_pipeline.py');bp=importlib.util.module_from_spec(spec);spec.loader.exec_module(bp)
fixes=json.loads((OUT/'fixes.json').read_text(encoding='utf-8'))
def rec(n):return json.loads(Path(f'D:/扫描件处理_全量_20261222/01_逐张处理/IMG_20260729_{n:04d}/处理记录.json').read_text(encoding='utf-8'))['pieces'][0]
def add(n,p,notes):
 old=rec(n);fixes.append(dict(name=f'IMG_20260729_{n:04d}.png',polygon_source=np.asarray(p).round(3).tolist(),angles_ccw=[old['angle_ccw']],holes_source=[],notes=notes))
def bottom_trace(n,knots,xlo,xhi):
 a=np.array(Image.open(f'D:/扫描件/IMG_20260729_{n:04d}.png').convert('RGB'));g=cv2.GaussianBlur(a.mean(2).astype('float32'),(9,9),2);out=[];k=np.array(knots)
 for x in range(xlo,xhi+1,15):
  yy=int(np.interp(x,k[:,0],k[:,1]));col=g[:,max(0,x-10):x+11].mean(1);gr=np.gradient(col);lo=max(0,yy-30);hi=min(len(gr),yy+31);y=int(np.argmax(gr[lo:hi])+lo)+2;out.append([x,y])
 out=np.asarray(out,float);out[:,1]=cv2.GaussianBlur(out[:,1,None],(1,9),2)[:,0];return out.tolist()
# Physical bag source bottom edges are now explicitly visible in native patches.
b=bottom_trace(157,[[0,6823],[4100,6894],[4550,6902],[4690,6860]],0,4650);add(157,[[0,0],[4688,0],[4705,450],[4758,677],[4758,1503],[4753,3257],[4733,5011],[4710,6500],[4702,6820],[4694,6860],[4678,6887]]+b[::-1],['原生局部确认底封边以下是光滑扫描台，本轮只清底部扫描台；保留上方纸纹白色背片、透明封边及实体面。'])
b=bottom_trace(158,[[160,6420],[5103,6537]],170,5103);add(158,[[211,0],[5103,0],[5103,6540]]+b[::-1]+[[155,6422],[132,6385],[140,5513],[160,4260],[185,3007],[201,1754],[211,501]],['原生局部确认底封边以下为扫描台，沿底封口裁除；保留完整袋面、透明封边和源顶部全部覆盖。'])
b=bottom_trace(159,[[0,4250],[500,4445],[950,4524],[1250,4498],[1500,4420],[2000,4240],[3000,3885],[4000,3525],[4500,3344],[4620,3290],[4700,3230]],0,4700);add(159,[[0,0],[4903,0],[4888,1002],[4858,2255],[4840,3000],[4825,3110],[4790,3190],[4750,3250]]+b[::-1],['原生局部确认蓝色斜边和圆弧为物理袋面外沿，白色外侧无袋纹为扫描台；保留全部透明封口与圆扣，不沿内部折痕裁切。'])
b=bottom_trace(160,[[250,3560],[400,3720],[600,3796],[1100,3992],[1600,4185],[2100,4375],[2600,4569],[3100,4768],[3500,4920],[3900,5024],[4100,5045],[4400,4970],[4600,4903],[5103,4710]],250,5103);add(160,[[180,0],[5103,0],[5103,4710]]+b[::-1]+[[220,3520],[208,3460],[205,3400],[205,3007],[191,1754]],['原生局部确认斜边与圆弧实体袋面外沿，清除其外侧扫描台；保留内部透明封口、折痕和实物圆扣。'])
(OUT/'fixes.json').write_text(json.dumps(fixes,ensure_ascii=False,indent=2),encoding='utf-8')
for e in fixes[-4:]:
 n=int(Path(e['name']).stem.rsplit('_',1)[1]);im=Image.open(Path('D:/扫描件')/e['name']).convert('RGB');im.thumbnail((1500,1500));sc=np.array([im.width/5104,im.height/7016]);poly=np.asarray(e['polygon_source'])*sc;r,_=bp.render(im,poly,e['angles_ccw'][0],1);r.save(OUT/f'candidate_{n:03d}.png');flat=bp.flatten(r,(950,1150));source=im.copy();source.thumbnail((830,1150));d=ImageDraw.Draw(source);d.line([tuple(v*[source.width/im.width,source.height/im.height]) for v in poly]+[tuple(poly[0]*[source.width/im.width,source.height/im.height])],fill='red',width=2);out=Image.new('RGB',(1850,1200),(180,180,180));out.paste(source,(0,35));out.paste(flat,(870,35));ImageDraw.Draw(out).text((20,10),e['name']+' source boundary | candidate RGBA',fill='black');out.save(OUT/f'candidate_review_{n:03d}.jpg',quality=91)
print('saved',len(fixes))
