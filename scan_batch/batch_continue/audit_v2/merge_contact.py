from pathlib import Path
from PIL import Image,ImageDraw
import json
HERE=Path(__file__).resolve().parent
ROOT=Path('D:/扫描件处理_全量_20261222')
OUT=HERE/'merges';OUT.mkdir(exist_ok=True)
summary=json.loads((ROOT/'处理总清单.json').read_text(encoding='utf-8'))
for offset in range(0,len(summary['merges']),4):
    c=Image.new('RGB',(1800,1500),'#403640');d=ImageDraw.Draw(c)
    for j,r in enumerate(summary['merges'][offset:offset+4]):
        with Image.open(ROOT/r['preview']) as im:
            im=im.convert('RGBA');im.thumbnail((875,695),Image.Resampling.LANCZOS)
            bg=Image.new('RGBA',im.size,'#403640');bg.alpha_composite(im);im=bg.convert('RGB')
        x=j%2*900;y=j//2*750;d.text((x+10,y+8),r['group']+' / '+str(r['size']),fill='white')
        c.paste(im,(x+(900-im.width)//2,y+40+(695-im.height)//2))
    c.save(OUT/f'merges_{offset//4:02d}.jpg',quality=95)
print('Merge sheets',len(list(OUT.glob('merges_*.jpg'))))
