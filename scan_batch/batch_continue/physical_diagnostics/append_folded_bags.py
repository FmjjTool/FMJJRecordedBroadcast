from pathlib import Path
from PIL import Image,ImageDraw
import json,numpy as np
BASE=Path(__file__).resolve().parents[1]
SRC=Path('D:/扫描件')
OUT=Path(__file__).resolve().parent/'textiles'
rows=json.loads((BASE/'textile_boundaries.json').read_text(encoding='utf-8'))
# Analysis coordinates reference existing 1018x1400 previews. Large white and
# transparent unfolded physical regions are intentionally retained. Only proven
# narrow scanner strips at the far lateral perimeter are excluded.
specs={
157:([[0,0],[935,0],[940,90],[949,135],[949,300],[948,650],[944,1000],[939,1300],[937,1400],[0,1400]],0),
158:([[42,0],[1018,0],[1018,1400],[14,1400],[14,1280],[20,1100],[27,850],[32,600],[37,350],[40,100]],0),
159:([[0,0],[978,0],[975,200],[969,450],[966,650],[967,900],[970,1150],[974,1400],[0,1400]],180),
160:([[36,0],[1018,0],[1018,1400],[0,1400],[0,1000],[17,850],[31,730],[38,600],[38,350]],180),
}
for n,(poly,angle) in specs.items():
 p=next(SRC.glob('*_%04d.png'%n));im=Image.open(p);w,h=im.size
 native=[[int(np.clip(round(x*w/1018),0,w-1)),int(np.clip(round(y*h/1400),0,h-1))] for x,y in poly]
 e=dict(name=p.name,polygons_source=[native],angle_ccw=angle,source_size=[w,h],physical_boundary_reviewed=True,
  boundary_status='reviewed_partial_transparent_bag_preserved',
  notes='Unfolded bag / packaging physical object, not an ink silhouette. Entire blank white and transparent extension regions are preserved, including broad white areas beyond the cyan printing, clear sealed rims and flap backing. Only visually proven narrow lateral scanner surroundings are removed. Remaining white/transparent outer separation is unresolved; original source coverage is retained and no missing shape is invented. Absolute upright angle; unit-scale rotation/translation only.')
 rows=[r for r in rows if r['name']!=p.name];rows.append(e)
 s=im.convert('RGB');s.thumbnail((1164,1600),Image.Resampling.LANCZOS)
 sx,sy=s.width/w,s.height/h;d=ImageDraw.Draw(s);coords=[(x*sx,y*sy) for x,y in native];d.line(coords+[coords[0]],fill='#e70075',width=3)
 s.save(OUT/('%04d_physical_overlay.jpg'%n),quality=96)
rows.sort(key=lambda x:x['name'])
assert len(rows)==45
(BASE/'textile_boundaries.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
print('Textile boundaries stable:',len(rows),'entries; appended157-160;201 untouched')
