import json,sys,math
from pathlib import Path
import numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
BASE=HERE.parents[1]
sys.path.insert(0,str(BASE))
import batch_pipeline as bp
cv2=bp.cv2
DEST=Path('D:/扫描件处理_全量_20261222/01_逐张处理')
SOURCE=Path('D:/扫描件')
def record(n):
    return json.loads((DEST/f'IMG_20260729_{n:04d}'/'处理记录.json').read_text(encoding='utf-8-sig'))
def grid(n):
    for p in record(n)['pieces']:
        im=Image.open(p['path']).convert('RGBA');im.thumbnail((800,1100))
        bg=Image.new('RGB',im.size,(90,90,90));bg.paste(im,mask=im.getchannel('A'));d=ImageDraw.Draw(bg);f=p['size'][0]/im.width
        for x in range(0,p['size'][0],100):
            d.line((x/f,0,x/f,im.height),fill=(255,0,0),width=1);d.text((x/f+2,0),str(x),fill=(255,0,0))
        for y in range(0,p['size'][1],100):
            d.line((0,y/f,im.width,y/f),fill=(255,0,0),width=1);d.text((0,y/f+1),str(y),fill=(255,0,0))
        bg.save(HERE/f'grid_{n:04d}_{p["index"]:02d}.jpg',quality=94)

def inverse(p,pts):
    mat=np.asarray(p['source_to_output']);pts=np.asarray(pts,dtype=float)
    return ((pts-mat[:,2])@np.linalg.inv(mat[:,:2]).T).tolist()

def rounded(x0,y0,x1,y1,r):
    out=[]
    for cx,cy,start in [(x1-r,y0+r,-90),(x1-r,y1-r,0),(x0+r,y1-r,90),(x0+r,y0+r,180)]:
        for a in np.linspace(start,start+90,25):out.append([cx+r*math.cos(math.radians(a)),cy+r*math.sin(math.radians(a))])
    return out

def contours(mask):
    cc,h=cv2.findContours(mask.astype(np.uint8),cv2.RETR_CCOMP,cv2.CHAIN_APPROX_SIMPLE)
    j=max([i for i in range(len(cc)) if h[0,i,3]<0],key=lambda i:cv2.contourArea(cc[i]))
    poly=cv2.approxPolyDP(cc[j],.5,True).reshape(-1,2)
    holes=[cv2.approxPolyDP(c,.5,True).reshape(-1,2) for i,c in enumerate(cc) if h[0,i,3]==j and cv2.contourArea(c)>3]
    return poly,holes

def clean_cyan(p,wide=False):
    arr=np.asarray(Image.open(p['path']).convert('RGBA'));rgb=arr[:,:,:3].astype(np.int16);alpha=arr[:,:,3]>127
    r,g,b=rgb.transpose(2,0,1);h,w=alpha.shape
    dist=cv2.distanceTransform(np.pad(alpha.astype(np.uint8),1),cv2.DIST_L2,3)[1:-1,1:-1]
    band=dist<(220 if wide else 40)
    cyan=(b-r>45)&(g-r>25)&(r<140)&band
    if wide:
        # Only the scanned mat connected to the image perimeter is removed.
        # The white photo border isolates green/blue colors within the photograph.
        cyan=bp.edge_connected(cyan|~alpha,band=2)&cyan
    removed=cv2.dilate(cyan.astype(np.uint8),np.ones((3,3),np.uint8)).astype(bool)&band
    mask=alpha&~removed
    mask=cv2.morphologyEx(mask.astype(np.uint8),cv2.MORPH_CLOSE,np.ones((3,3),np.uint8))
    # Printed cards have an intact white material border separating the cyan mat from artwork.
    poly,holes=contours(mask)
    # These physical pieces are convex cards. Recover their continuous exterior
    # across blue artwork touching an edge instead of punching colored notches.
    # Close narrow accidental artwork notches without expanding the scan mat
    # back along the entire side of the card.
    ext=np.zeros_like(mask);cv2.fillPoly(ext,[poly.astype(np.int32)],1)
    ext=cv2.morphologyEx(np.pad(ext,100),cv2.MORPH_CLOSE,np.ones((91,91),np.uint8))[100:-100,100:-100]
    poly,_=contours(ext)
    return inverse(p,poly),[inverse(p,hole) for hole in holes],int((alpha&~mask.astype(bool)).sum())

def clean_254(p):
    return inverse(p,rounded(21,19,1162,2155,61)),[]

def full_bleed_edge(p):
    a=np.asarray(Image.open(p['path']).convert('RGBA'));rgb=a[:,:,:3].astype(np.int16);r,g,b=rgb.transpose(2,0,1)
    bg=(r<135)&(g-r>35)&(b-r>60)
    valid=(a[:,:,3]>200)&~bg;h,w=valid.shape
    # Fit the physical rectangular paper from many samples, independent of artwork.
    yy=np.arange(45,h-45,7);xx=np.arange(45,w-45,7)
    left=np.argmax(valid[yy,:35],axis=1);right=34-np.argmax(valid[yy,-35:][:,::-1],axis=1)
    top=np.argmax(valid[:35,xx],axis=0);bottom=34-np.argmax(valid[-35:,xx][::-1],axis=0)
    l=float(np.percentile(left,85));rr=w-35+float(np.percentile(right,15))
    t=float(np.percentile(top,85));bb=h-35+float(np.percentile(bottom,15))
    return inverse(p,rounded(l,t,rr,bb,5)),[]

def clean_243(p):
    arr=np.asarray(Image.open(p['path']).convert('RGBA'));rgb=arr[:,:,:3].astype(np.int16);mask=(arr[:,:,3]>127).astype(np.uint8)
    r,g,b=rgb.transpose(2,0,1)
    rope=(r-b>12)&(g-b>7)
    rope=cv2.morphologyEx(rope.astype(np.uint8),cv2.MORPH_CLOSE,np.ones((7,7),np.uint8))
    mask[:1290]&=rope[:1290]
    # The textile bag is tan; trace only its exterior and fill all printed whites.
    body=mask[1490:]&rope[1490:]
    body=cv2.morphologyEx(body,cv2.MORPH_CLOSE,np.ones((5,5),np.uint8))
    bc,_=cv2.findContours(body,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    body[:]=0
    cv2.drawContours(body,[max(bc,key=cv2.contourArea)],-1,1,cv2.FILLED)
    mask[1490:]=body
    cc,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    outer=cv2.convexHull(np.concatenate(cc)).reshape(-1,2)
    full=np.zeros_like(mask);cv2.fillPoly(full,[outer],1)
    residual=full&~mask
    holes,_=cv2.findContours(residual,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    holes=[cv2.approxPolyDP(c,.45,True).reshape(-1,2) for c in holes if cv2.contourArea(c)>2]
    return inverse(p,outer),[inverse(p,hole) for hole in holes]

def shape_pack(p,n,idx):
    w,h=p['size']
    specs={(249,1):(65,1520,12,1903,450,1110,420,70),(250,1):(48,1465,0,2001,450,1045,430,85),(250,2):(52,1515,0,1906,433,1130,418,70),(251,1):(49,1466,0,2015,452,1047,453,86)}
    l,r,t,b,tl,tr,dy,rad=specs[n,idx]
    pts=[[tl,t],[tr,t],[r,dy],[r,b-rad]]
    for a in np.linspace(0,90,20):pts.append([r-rad+rad*math.cos(math.radians(a)),b-rad+rad*math.sin(math.radians(a))])
    pts.append([l+rad,b])
    for a in np.linspace(90,180,20):pts.append([l+rad+rad*math.cos(math.radians(a)),b-rad+rad*math.sin(math.radians(a))])
    pts.extend([[l,dy]])
    return inverse(p,pts),[]

def previews(n,ims):
    canvas=Image.new('RGB',(1200,760),(105,105,105));draw=ImageDraw.Draw(canvas)
    draw.text((10,8),f'{n:04d} candidate / white material retained / actual alpha on checker',fill='white')
    width=1200//len(ims)
    for i,im in enumerate(ims):
        im=im.copy();im.thumbnail((width-18,710))
        yy,xx=np.mgrid[:im.height,:im.width];check=np.where(((xx//15+yy//15)%2)[...,None],130,190).astype(np.uint8)
        bg=Image.fromarray(np.repeat(check,3,axis=2));bg.paste(im,mask=im.getchannel('A'));canvas.paste(bg,(i*width+9,40))
    canvas.save(HERE/f'candidate_{n:04d}.jpg',quality=94)

def run():
    orientation={225:180,235:180,236:-90,238:-90}
    cyan={297:[1],319:[1,2],325:[1],326:[1],331:[1],332:[1],339:[1,2],340:[2],349:[1,2],350:[1,2],355:[1,2],357:[1,2],360:[1,2],362:[1],369:[1,2],370:[1,2],373:[1,2],377:[1,2],378:[2],380:[1]}
    ns=sorted(set(orientation)|set(cyan)|{243,249,250,251,254,264,318})
    if len(sys.argv)>1:ns=[int(v) for v in sys.argv[1:]]
    allfix=json.loads((HERE/'fixes.json').read_text(encoding='utf-8')) if len(sys.argv)>1 else []
    for n in ns:
        rec=record(n);polys=[];angles=[];holes=[];notes=[];ims=[];stats=[]
        for p in rec['pieces']:
            idx=p['index'];poly=p['polygon_source'];ph=p.get('holes_source',[]);angle=p['angle_ccw']+orientation.get(n,0)
            if n==238 and idx==2:angle=p['angle_ccw']+90
            if idx in cyan.get(n,[]):
                poly,ph,removed=clean_cyan(p,wide=n==369 and idx==2);stats.append({'piece':idx,'removed_cyan_pixels':removed});notes.append(f'piece {idx}: edge-only cyan mat removal, preserves printed white material border')
            if n==350:
                poly,ph=full_bleed_edge(p);notes.append('full bleed photograph: physical straight edge fit, preserve all image colors')
            if n==362 and idx==1:
                poly,ph=full_bleed_edge(p);notes.append('full bleed photograph: physical straight edge fit, preserve all image colors')
            if n==254:poly,ph=clean_254(p);notes.append('trace black rounded physical card outer border; exclude scanner rectangle')
            if n==264:poly=inverse(p,rounded(22,32,1301,2049,103));ph=[];notes.append('rounded material edge, excludes scanner white and cast shadow')
            if n==318 and idx==1:poly=inverse(p,rounded(8,7,2386,3677,42));ph=[];notes.append('preserve transparent card thickness, remove scanner corners only')
            if n in [249,250,251]:poly,ph=shape_pack(p,n,idx);notes.append('outer acrylic perimeter excludes surrounding cast shadow; internal white opening retained pending material confirmation')
            if n==243:poly,ph=clean_243(p);notes.append('remove neutral scanner residue between colored cord strands; retain cord and bead')
            polys.append(poly);angles.append(angle);holes.extend(ph)
        source=Image.open(SOURCE/rec['name']).convert('RGB')
        for i,(poly,angle) in enumerate(zip(polys,angles)):
            im,mat=bp.render(source,np.asarray(poly),angle,np.array([1.,1.]),holes=holes)
            im.save(HERE/f'candidate_{n:04d}_{i+1:02d}.png');ims.append(im)
            assert np.allclose(np.linalg.svd(mat[:,:2],compute_uv=False),[1,1])
        if n in orientation:notes.append('upright correction verified from printed lettering and character head direction')
        previews(n,ims)
        allfix=[f for f in allfix if f['name']!=rec['name']]
        allfix.append({'name':rec['name'],'polygons_source':polys,'angles_ccw':angles,'holes_source':holes,'angle_convention':'absolute_ccw_total_including_upright_orientation','notes':notes,'stats':stats,'candidate_preview':str(HERE/f'candidate_{n:04d}.jpg'),'visually_accepted':False})
        (HERE/'fixes.json').write_text(json.dumps(allfix,ensure_ascii=False,indent=2),encoding='utf-8')
        print(n,flush=True)
if __name__=='__main__':
    run()
