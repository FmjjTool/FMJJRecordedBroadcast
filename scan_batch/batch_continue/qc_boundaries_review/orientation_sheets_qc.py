from pathlib import Path
from PIL import Image, ImageDraw, ImageOps
import json

ROOT = Path('D:/扫描件处理_全量_20261222/01_逐张处理')
OUT = Path(__file__).parent / 'orientation_sheets'
OUT.mkdir(exist_ok=True)
items=[]
for rp in sorted(ROOT.glob('*/处理记录.json')):
    sid=int(rp.parent.name.rsplit('_',1)[-1])
    if not 246 <= sid <= 380:
        continue
    d=json.loads(rp.read_text(encoding='utf-8'))
    for piece in d.get('pieces',[]):
        items.append((sid,piece['index'],Path(piece['path']),piece.get('angle_ccw')))

manifest=[]
W,H,COLS,ROWS=440,490,4,4
for offset in range(0,len(items),COLS*ROWS):
    batch=items[offset:offset+COLS*ROWS]
    sheet=Image.new('RGB',(W*COLS,H*ROWS),(230,230,230))
    dr=ImageDraw.Draw(sheet)
    for k,(sid,idx,path,angle) in enumerate(batch):
        im=Image.open(path).convert('RGBA')
        im.thumbnail((W-20,H-55))
        bg=Image.new('RGBA',im.size,'white'); bg.alpha_composite(im)
        x=(k%COLS)*W+(W-im.width)//2
        y=(k//COLS)*H+42+(H-55-im.height)//2
        sheet.paste(bg.convert('RGB'),(x,y))
        dr.text(((k%COLS)*W+12,(k//COLS)*H+10),f'{sid:04d} piece {idx}  applied {angle:.1f}',fill='black')
    path=OUT/f'orientation_{offset//16+1:02d}.jpg'
    sheet.save(path,quality=92)
    manifest.append({'sheet':str(path),'items':[{'id':s,'piece':i,'path':str(p),'applied_angle_ccw':a} for s,i,p,a in batch]})
(OUT/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
print(len(items),'pieces',len(manifest),'sheets',str(OUT))
