from pathlib import Path
from PIL import Image, ImageDraw
import json, math

HERE=Path(__file__).parent
BASE=HERE.parent
SOURCE=Path('D:/扫描件')
NATIVE=Path('D:/扫描件处理_全量_20261222/01_逐张处理')

def ellipse(cx,cy,rx,ry,n=360):
    return [[round(cx+rx*math.cos(2*math.pi*i/n),2),round(cy+ry*math.sin(2*math.pi*i/n),2)] for i in range(n)]

entries=json.loads((BASE/'qc_boundaries.json').read_text(encoding='utf-8'))
badge={'name':'IMG_20260729_0060.png','polygons_source':[ellipse(2360,3336,861,871)],'angles_ccw':[0],
       'recommended_type':'single_irregular','confidence':'high','boundary_basis':'Native badge rim reviewed at 1400 px ROI; circular physical black rim excluding diffuse scanner shadow',
       'notes':'沿黑色实体徽章外圈拟合椭圆，去掉外部大片灰色投影；保留黑边、人物及白色印刷内容。方向继续由root额外180度单源控制。'}
disc_record=json.loads((NATIVE/'IMG_20260729_0080'/'处理记录.json').read_text(encoding='utf-8'))
disc={'name':'IMG_20260729_0080.png','polygons_source':[disc_record['pieces'][0]['polygon_source']],
      'holes_source':[ellipse(2556,3874,176,178)],'angles_ccw':[0],
      'recommended_type':'single_irregular','confidence':'high','boundary_basis':'Native disc center aperture reviewed at 860 x 680 px; preserve physical silver and transparent plastic rim outside actual hole',
      'notes':'保持当前完整圆盘外圈，只清除真实中心通孔内扫描床，保留孔外白色/透明塑料环；额外方向由qc180度控制。'}
for entry in [badge,disc]:
    entries=[x for x in entries if x['name']!=entry['name']]+[entry]
(BASE/'qc_boundaries.json').write_text(json.dumps(entries,ensure_ascii=False,indent=2),encoding='utf-8')

directions=json.loads((BASE/'qc_orientation.json').read_text(encoding='utf-8'))
# These are additional rotations relative to the underlying rectification.
# qc values replace root values for the same piece; they are never stacked.
changes={57:{1:160,2:194},58:{1:40,2:40},59:{1:180,2:180,3:180},
         64:{1:12,2:192},65:{2:180},66:{3:90},67:{1:90},
         70:{1:90,2:90,3:90},71:{1:90,2:90},72:{1:270},
         74:{1:180,2:180,3:180,4:214},77:{1:-21.3},78:{2:180},80:{1:180}}
for sid,values in changes.items():
    name=f'IMG_20260729_{sid:04d}.png'
    directions.setdefault(name,{}).update({str(k):v for k,v in values.items()})
(BASE/'qc_orientation.json').write_text(json.dumps(directions,ensure_ascii=False,indent=2),encoding='utf-8')

root_dirs=json.loads((BASE/'root_orientation.json').read_text(encoding='utf-8'))
for entry in [badge,disc]:
    im=Image.open(SOURCE/entry['name']).convert('RGBA')
    mask=Image.new('L',im.size);draw=ImageDraw.Draw(mask)
    draw.polygon([tuple(p) for p in entry['polygons_source'][0]],fill=255)
    for p in entry.get('holes_source',[]):draw.polygon([tuple(q) for q in p],fill=0)
    im.putalpha(mask);im=im.crop(im.getbbox())
    angle=directions.get(entry['name'],{}).get('1',root_dirs.get(entry['name'],{}).get('1',0))
    im=im.rotate(angle,expand=True,resample=Image.Resampling.BICUBIC);im.thumbnail((1200,1200))
    bg=Image.new('RGBA',im.size,'#b9dcf3');bg.alpha_composite(im);bg.convert('RGB').save(HERE/(entry['name'][:20]+'_final_mask.jpg'),quality=96)
print('boundaries',len(entries),'orientation',len(directions),'refresh',list(changes),'plus badge60')
