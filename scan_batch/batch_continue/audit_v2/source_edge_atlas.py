from pathlib import Path
import argparse,json,sys
import numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent));import batch_pipeline as b
OUT=HERE/'source_edges';OUT.mkdir(exist_ok=True)
ap=argparse.ArgumentParser();ap.add_argument('--numbers',required=True);args=ap.parse_args()
for sn in args.numbers.split(','):
    num=int(sn);name=f'IMG_20260729_{num:04d}.png';m=b.manual_entry(name)
    polys=m.get('polygons_source') or [m['polygon_source']];p=np.array(polys[0],float)
    with Image.open(b.SOURCE/name) as im:
        c=Image.new('RGB',(1600,1230),'#333');d=ImageDraw.Draw(c);d.text((10,5),name+' source-native physical edge probes; red=current polygon',fill='white')
        for i in range(len(p)):
            a,bb=p[i],p[(i+1)%len(p)];v=bb-a
            for k,t in enumerate([.12,.5,.88]):
                q=a+t*v;x,y=q;box=(round(x)-250,round(y)-150,round(x)+250,round(y)+150)
                patch=im.crop(box).convert('RGB');pd=ImageDraw.Draw(patch)
                pd.line([tuple(a-np.array(box[:2])),tuple(bb-np.array(box[:2]))],fill='red',width=2)
                px=k*530+5;py=i*300+30;c.paste(patch,(px,py));d.text((px+3,py+3),f'edge {i}, t={t}, {x:.1f},{y:.1f}',fill='red')
        c.save(OUT/f'{num:04d}.jpg',quality=96)
    print(num,flush=True)
