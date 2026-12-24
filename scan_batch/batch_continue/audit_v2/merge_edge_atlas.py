from pathlib import Path
import json,argparse
import numpy as np
from PIL import Image, ImageDraw
Image.MAX_IMAGE_PIXELS=400_000_000
HERE=Path(__file__).resolve().parent
ap=argparse.ArgumentParser();ap.add_argument('--candidates',action='store_true');args=ap.parse_args()
ROOT=HERE/'merge_candidates' if args.candidates else Path('D:/扫描件处理_全量_20261222/02_互补海报合并')
OUT=HERE/('merge_candidate_edges' if args.candidates else 'merge_edges');OUT.mkdir(exist_ok=True)
records=[]
for gd in sorted(ROOT.iterdir()):
    p=gd/'处理记录_接缝校正.json'
    if not p.exists():continue
    r=json.loads(p.read_text(encoding='utf-8-sig'))
    with Image.open(r['output_file']) as im:
        a=np.asarray(im.getchannel('A'))
        yy,xx=np.where(a>127);x0,x1=int(xx.min()),int(xx.max());y0,y1=int(yy.min()),int(yy.max())
        points=[]
        for side in ['top','right','bottom','left']:
            for t in [.12,.5,.88]:
                if side in ('top','bottom'):
                    x=round(x0+(x1-x0)*t);ys=np.flatnonzero(a[:,x]>127)
                    if not len(ys):continue
                    y=int(ys[0] if side=='top' else ys[-1])
                else:
                    y=round(y0+(y1-y0)*t);xs=np.flatnonzero(a[y,:]>127)
                    if not len(xs):continue
                    x=int(xs[0] if side=='left' else xs[-1])
                points.append((side,t,x,y))
        c=Image.new('RGB',(1440,630),'#3c3440');d=ImageDraw.Draw(c)
        d.text((10,5),gd.name+' native edge crops, 1 image pixel = 1 display pixel',fill='white')
        for j,(side,t,x,y) in enumerate(points):
            patch=im.crop((x-170,y-82,x+170,y+82)).convert('RGBA')
            bg=Image.new('RGBA',patch.size,'#514154');bg.alpha_composite(patch)
            col=j%4;row=j//4;px=col*360+10;py=row*200+40
            c.paste(bg.convert('RGB'),(px,py));d.text((px,py-18),f'{side} {t}: {x},{y}',fill='white')
        c.save(OUT/(gd.name+'.jpg'),quality=96)
    records.append({'group':gd.name,'points':points,'atlas':str(OUT/(gd.name+'.jpg'))})
    print(gd.name,flush=True)
(OUT/'index.json').write_text(json.dumps(records,ensure_ascii=False,indent=2),encoding='utf-8')
