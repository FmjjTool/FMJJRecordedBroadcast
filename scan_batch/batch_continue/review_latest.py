from pathlib import Path
from PIL import Image, ImageDraw
import argparse,json
ROOT=Path('D:/扫描件处理_全量_20261222/01_逐张处理')
OUT=Path(__file__).resolve().parent/'root_diagnostics'
p=argparse.ArgumentParser();p.add_argument('--numbers',default='');p.add_argument('--name',default='latest');a=p.parse_args()
nums=[int(n) for n in a.numbers.split(',') if n] if a.numbers else list(range(1,373))
items=[]
for n in nums:
 d=ROOT/f'IMG_20260729_{n:04d}'
 if not d.exists():continue
 r=json.loads((d/'处理记录.json').read_text(encoding='utf-8'))
 for piece in r['pieces']:
  thumb=Image.open(d/(Path(piece['path']).stem+'_预览.jpg')).convert('RGB')
  thumb.thumbnail((310,340))
  items.append((f'{n:04d} / {piece["index"]} / {piece["angle_ccw"]:.2f}',thumb))
OUT.mkdir(exist_ok=True)
for off in range(0,len(items),32):
 subset=items[off:off+32];cols=4;rows=(len(subset)+cols-1)//cols
 canvas=Image.new('RGB',(cols*330,rows*370),'#cccccc');draw=ImageDraw.Draw(canvas)
 for i,(label,im) in enumerate(subset):
  x=(i%cols)*330;y=(i//cols)*370
  draw.text((x+5,y+3),label,fill='black');canvas.paste(im,(x+(330-im.width)//2,y+24+(340-im.height)//2))
 canvas.save(OUT/f'{a.name}_{off//32:02d}.jpg',quality=92)
 print(OUT/f'{a.name}_{off//32:02d}.jpg')
