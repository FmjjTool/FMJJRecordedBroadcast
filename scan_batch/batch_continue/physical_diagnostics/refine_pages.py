from pathlib import Path
from PIL import Image,ImageDraw
import numpy as np,json,math
HERE=Path(__file__).resolve().parent
TARGET=HERE.parent/'physical_pages.json'
rows=json.loads(TARGET.read_text(encoding='utf-8'))
W,H=5104,7016
right_centers={161:4941,162:4955,163:4903,165:4667,166:4663,167:4944,170:4935,171:4935,172:4935,173:4944,174:4935,175:4925,176:4935,177:4935,178:4924,179:4951,180:4935,181:4919,182:4935,183:4924,184:4924,185:4929,186:4935,187:4927,188:4935,189:4924,190:4931,192:4947,193:4937,194:4924,195:4925,196:4931,197:4937,198:4934,199:4936,200:4941,202:4951,203:4929,204:4936}
white_pages={161,163,168,169,173,179,190,192,194,196,197,202}
def fit_edge(im,axis,center,lo,hi):
    # Restrict analysis to the visually verified physical perimeter only.
    if axis=='right':
        box=(max(0,center-40),lo,min(W,center+41),hi)
        a=np.asarray(im.crop(box).convert('L'),dtype=np.float32)
        g=np.abs(a[:,6:]-a[:,:-6]); pos=np.argmax(g,axis=1)+box[0]+3
        coord=np.arange(lo,hi)
    else:
        box=(lo,max(0,center-30),hi,min(H,center+31))
        a=np.asarray(im.crop(box).convert('L'),dtype=np.float32)
        g=np.abs(a[6:]-a[:-6]);pos=np.argmax(g,axis=0)+box[1]+3
        coord=np.arange(lo,hi)
    vals,counts=np.unique(pos,return_counts=True);mode=vals[np.argmax(counts)]
    good=np.abs(pos-mode)<15
    for _ in range(5):
        if good.sum()<100:return 0.,float(center),False
        c=np.polyfit(coord[good],pos[good],1);res=np.abs(pos-np.polyval(c,coord));good=res<max(3.,float(np.quantile(res[good],.75))*2.)
    slope,intercept=map(float,c)
    plausible=abs(slope)<.006 and np.median(np.abs(pos[good]-np.polyval(c,coord[good])))<4
    return slope,intercept,bool(plausible)
reports=[]
for r in rows:
    n=int(r['name'].split('_')[-1].split('.')[0])
    if n in (19,21,22):continue
    if n<100:
        r['notes']='Transparent clear-file / packaging scan, visually reviewed. Physical transparent margins, notch and backing overlap cannot yet be separated reliably. Full scan preserved deliberately; no ink contour used. This is an unresolved crop, not a finished no-border extraction.'
        r['physical_boundary_reviewed']=True;r['boundary_status']='uncertain_transparent_edges'
        continue
    if n==201:
        r['angle_ccw']=90.0;r['physical_boundary_reviewed']=True;r['boundary_status']='uncertain_textile_and_hardware'
        r['notes']='Printed textile with rolled white rod and small gold bell at upper right. Entire scan retained to protect the hardware and white fabric; source touches the left/top frame. Rotate CCW 90 degrees at unit scale. Physical right/lower fabric boundary requires separate textile review; this is not a finished no-border extraction.'
        continue
    p=Path('D:/扫描件')/r['name'];im=Image.open(p).convert('RGB')
    a,b,ok=fit_edge(im,'right',right_centers.get(n,4935),200,6700) if n not in (168,169) else (0.,5103.,False)
    if not ok:a,b=0.,float(right_centers.get(n,5103))
    # Keep the outside of the visible rim by two native pixels.
    b=min(5103.,b+2)
    top=0.;bottom=7015.;left=0.
    if n==162:top=88.;bottom=6865.
    if n==165:top=311.;bottom=6905.
    if n==166:top=247.;bottom=6835.
    if n in (168,169):left=160.
    if n not in white_pages and n not in (162,165,166):
        s,t,yes=fit_edge(im,'bottom',6992,200,4700)
        if yes:bottom=min(7015.,max(t+s*200,t+s*4700)+2)
    poly=[[left,top],[min(5103.,a*top+b),top],[min(5103.,a*bottom+b),bottom],[left,bottom]]
    r['polygons_source']=[poly]
    # Estimate tiny skew from the physical right edge, not illustration/text.
    correction=-math.degrees(math.atan(a)) if ok else 0.
    base=180. if n in (161,165,167) else (90. if n==195 else 0.)
    r['angle_ccw']=round(base+correction,4)
    r['physical_boundary_reviewed']=True
    r['boundary_status']='reviewed_partial_physical_page'
    r['notes']='Visually reviewed complete physical paper/print boundary. Remove only the verified scanner-side strip, preserving the white paper field, separate printed decorations and original signatures. Source-perimeter sides are clipped coverage, not claimed paper edges. Rotation/translation only at native pixel scale; no ink silhouette or convex hull. A faint physical rim is retained instead of shaving artwork.'
    if n in white_pages:r['notes']+=' White physical paper is intentional and remains opaque.'
    if n in (168,169):r['notes']+=' Left physical paper edge is visible; right/top/bottom remain clipped or too pale to prove, so those sides retain scan coverage.'
    reports.append({'number':n,'right_fit':[a,b,ok],'angle':r['angle_ccw'],'polygon':poly})
    s=im.copy();s.thumbnail((1164,1600));d=ImageDraw.Draw(s);q=[(x*s.width/W,y*s.height/H) for x,y in poly];d.line(q+[q[0]],fill='#00cc44',width=3);s.save(HERE/('%04d_physical_overlay.jpg'%n),quality=95)
tmp=TARGET.with_suffix('.tmp');tmp.write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8');tmp.replace(TARGET)
(HERE/'refined_edges.json').write_text(json.dumps(reports,indent=2),encoding='utf-8')
print('Updated',len(rows),'records; physical refinements',len(reports))
