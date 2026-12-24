from pathlib import Path
import sys,json
from PIL import Image, ImageDraw, ImageFont
HERE=Path(__file__).resolve().parent
OUT=HERE/'manual_diagnostics';OUT.mkdir(exist_ok=True)
for number in [55,206,207,208,324]:
 p=next(Path('D:/扫描件').glob('*_%04d.png'%number));im=Image.open(p).convert('RGB')
 s=im.copy();s.thumbnail((1600,1600),Image.Resampling.LANCZOS)
 s.save(OUT/('%04d_source_1600.jpg'%number),quality=97)
 grid=s.copy();d=ImageDraw.Draw(grid)
 for x in range(0,s.width,100):
  d.line((x,0,x,s.height),fill='#ee4444',width=1);d.text((x+2,2),str(x),fill='black',stroke_width=1,stroke_fill='white')
 for y in range(0,s.height,100):
  d.line((0,y,s.width,y),fill='#ee4444',width=1);d.text((2,y+2),str(y),fill='black',stroke_width=1,stroke_fill='white')
 grid.save(OUT/('%04d_grid.jpg'%number),quality=97)
 print(json.dumps({'name':p.name,'source_size':im.size,'analysis_size':s.size,'scale':s.width/im.width}))
