from pathlib import Path
from PIL import Image,ImageDraw
import json
HERE=Path(__file__).resolve().parent/'textiles';HERE.mkdir(exist_ok=True)
nums=[n for n in list(range(27,49))+list(range(255,293)) if list(Path('D:/扫描件').glob('*_%04d.png'%n))]
rows=[]
for k in range(0,len(nums),15):
 group=nums[k:k+15];out=Image.new('RGB',(5*250,3*355),'#cdd5dd');d=ImageDraw.Draw(out)
 for j,n in enumerate(group):
  p=next(Path('D:/扫描件').glob('*_%04d.png'%n));im=Image.open(p).convert('RGB');s=im.copy();s.thumbnail((1200,1600),Image.Resampling.LANCZOS);s.save(HERE/('%04d_source.jpg'%n),quality=96)
  rows.append({'name':p.name,'source_size':list(im.size),'analysis_size':list(s.size)})
  s.thumbnail((244,325),Image.Resampling.LANCZOS);x=(j%5)*250+(250-s.width)//2;y=(j//5)*355+25
  out.paste(s,(x,y));d.text(((j%5)*250+8,(j//5)*355+7),'%04d'%n,fill='black')
 out.save(HERE/('contact_%02d.jpg'%(k//15+1)),quality=96)
(HERE/'sizes.json').write_text(json.dumps(rows,indent=2),encoding='utf-8')
print('Prepared',len(rows))
