from pathlib import Path
import json, sys
import numpy as np
from PIL import Image, ImageDraw

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent))
import batch_pipeline as b
Image.MAX_IMAGE_PIXELS=400_000_000
OUT=HERE/'native_edge_stats'
OUT.mkdir(exist_ok=True)
rows=[]
for idx,rp in enumerate(sorted((b.DEST/'01_逐张处理').glob('*/处理记录.json')),1):
    record=json.loads(rp.read_text(encoding='utf-8'))
    for piece in record['pieces']:
        q=Path(piece['path'])
        with Image.open(q) as im:
            native_size=im.size
            im.thumbnail((1300,1300),Image.Resampling.LANCZOS)
            rgba=np.asarray(im.convert('RGBA'))
        rgb=rgba[:,:,:3].astype(np.int16)
        mask=(rgba[:,:,3]>127).astype(np.uint8)
        ring=mask-b.cv2.erode(mask,np.ones((9,9),np.uint8))
        edge=ring>0
        cyan=(rgb[:,:,0]<170)&(rgb[:,:,1]>120)&(rgb[:,:,2]>170)&(rgb[:,:,1]-rgb[:,:,0]>30)&(rgb[:,:,2]-rgb[:,:,0]>55)
        gray=(rgb.max(2)-rgb.min(2)<20)&(rgb.mean(2)>110)&(rgb.mean(2)<245)
        denom=max(1,int(edge.sum()))
        rows.append({'name':record['name'],'piece':piece['index'],'path':str(q),'native_size':native_size,'background':record['background'],'cyan_edge_pixels':int((cyan&edge).sum()),'cyan_edge_ratio':float((cyan&edge).sum()/denom),'neutral_edge_ratio':float((gray&edge).sum()/denom),'alpha_zero_pixels_analysis':int((rgba[:,:,3]==0).sum())})
    if idx%50==0:print('Edge audit',idx,flush=True)
(OUT/'metrics.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
ranked=sorted(rows,key=lambda r:r['cyan_edge_ratio'],reverse=True)
(OUT/'cyan_ranked.json').write_text(json.dumps(ranked,ensure_ascii=False,indent=2),encoding='utf-8')
print('Pieces analyzed',len(rows),'cyan candidates',sum(r['cyan_edge_ratio']>.03 for r in rows),flush=True)
for offset in range(0,min(len(ranked),120),16):
    canvas=Image.new('RGB',(1680,1800),'#4a4a4a');d=ImageDraw.Draw(canvas)
    for j,row in enumerate(ranked[offset:offset+16]):
        with Image.open(row['path']) as im:
            im.thumbnail((400,405),Image.Resampling.LANCZOS)
            bg=Image.new('RGB',im.size,'#452c44');bg.paste(im,mask=im.getchannel('A'))
        x=j%4*420;y=j//4*450
        d.text((x+4,y+4),row['name'][-8:]+f' / {row["piece"]} cyan {row["cyan_edge_ratio"]:.1%}',fill='white')
        canvas.paste(bg,(x+(420-bg.width)//2,y+32+(405-bg.height)//2))
    canvas.save(OUT/f'cyan_top_{offset//16:02d}.jpg',quality=94)
