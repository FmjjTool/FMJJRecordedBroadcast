from pathlib import Path
from PIL import Image
import numpy as np,json
HERE=Path(__file__).resolve().parent
nums=[n for n in range(161,205) if n not in (164,191)]
def peaks(v,offset,count=5,dist=8):
    out=[];z=v.copy()
    for _ in range(count):
        i=int(np.argmax(z));out.append([i+offset,round(float(z[i]),4)]);z[max(0,i-dist):i+dist+1]=0
    return out
rows=[]
for n in nums:
    p=next(Path('D:/扫描件').glob('*_%04d.png'%n))
    im=Image.open(p).convert('RGB')
    # Native scanner-side strip only. Physical full-page edges; never the ink contour.
    a=np.asarray(im.crop((4500,150,5060,6800)),dtype=np.float32)
    g=np.linalg.norm(a[:,4:]-a[:,:-4],axis=2)
    # Pixel-to-pixel line is stable through mostly all rows on an actual paper edge.
    score=np.quantile(g,.35,axis=0)
    b=np.asarray(im.crop((150,6820,4800,7016)),dtype=np.float32)
    q=np.linalg.norm(b[4:]-b[:-4],axis=2)
    bot=np.quantile(q,.35,axis=1)
    rows.append({'number':n,'right_x_peaks':peaks(score,4502),'bottom_y_peaks':peaks(bot,6822)})
    print(n,rows[-1]['right_x_peaks'][:3],rows[-1]['bottom_y_peaks'][:3],flush=True)
(HERE/'edge_measurements.json').write_text(json.dumps(rows,indent=2),encoding='utf-8')
