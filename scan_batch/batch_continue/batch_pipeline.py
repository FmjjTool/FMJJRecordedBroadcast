from __future__ import annotations
import argparse, hashlib, json, math, sys, time, traceback
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'vendor'))
import cv2
cv2.setNumThreads(2)
SOURCE = Path('D:/扫描件')
DEST = Path('D:/扫描件处理_全量_20261222')
REVISION=4

def manual_entry(name):
    manual={}
    for path in (HERE/'stitch_boundaries.json',HERE/'textile_boundaries.json',HERE/'physical_pages.json',HERE/'manual_boundaries.json',HERE/'qc_boundaries.json',HERE/'root_boundaries.json',HERE/'final_edges.json',HERE/'audit_boundaries.json'):
        if not path.exists():
            continue
        values=json.loads(path.read_text(encoding='utf-8-sig'))
        if isinstance(values,dict):
            values=values.get('entries',values.get('files',values))
        if isinstance(values,list):
            found=next((v for v in values if v.get('name')==name),{})
        elif isinstance(values,dict):
            found=values.get(name,{})
        else:
            found={}
        if found:
            manual=found
    return manual

def boundary_fingerprint(name,row):
    payload={'revision':REVISION,'classification':row,'manual':manual_entry(name),'orientation':orientation_entry(name)}
    return hashlib.sha256(json.dumps(payload,ensure_ascii=False,sort_keys=True).encode('utf-8')).hexdigest()

def orientation_entry(name):
    result={}
    for path in (HERE/'root_orientation.json',HERE/'qc_orientation.json',HERE/'audit_orientation.json'):
        if path.exists():
            values=json.loads(path.read_text(encoding='utf-8-sig'))
            result.update(values.get(name,{}))
    return result

def records():
    result = {}
    for p in sorted(HERE.glob('classify_*half.json')):
        value = json.loads(p.read_text(encoding='utf-8-sig'))
        if isinstance(value, dict):
            for key in ('files','items','classifications','rows','entries'):
                if key in value:
                    value = value[key]
                    break
        if isinstance(value, dict):
            value = [dict(v, name=k) for k,v in value.items()]
        for row in value:
            row = dict(row)
            row['name'] = row.get('name', row.get('file'))
            row['object_count_hint'] = row.get('object_count_hint', row.get('object_count_expected', 1))
            result[row['name']] = row
    return result

def edge_connected(mask, band=1):
    n, lab = cv2.connectedComponents(mask.astype(np.uint8), 8)
    seeds = np.unique(np.concatenate((lab[:band].ravel(),lab[-band:].ravel(),lab[:,:band].ravel(),lab[:,-band:].ravel())))
    seeds = seeds[seeds != 0]
    lut = np.zeros(n,np.uint8)
    lut[seeds] = 1
    return lut[lab].astype(bool)

def fill_holes(mask):
    return ~edge_connected(~mask)

def background_model(arr):
    h,w = arr.shape[:2]
    m0,m1 = max(3,round(min(w,h)*.018)),max(10,round(min(w,h)*.08))
    band = np.zeros((h,w),bool)
    band[m0:h-m0,m0:w-m0] = True
    band[m1:h-m1,m1:w-m1] = False
    yy,xx = np.where(band)
    stride = max(1,len(xx)//18000)
    xx,yy = xx[::stride]/w,yy[::stride]/h
    c = arr[np.round(yy*h).astype(int),np.round(xx*w).astype(int)].astype(float)
    sat = (c.max(1)-c.min(1))/np.maximum(c.max(1),1)
    if np.median(c)<115 or np.median(sat)>.14:
        return None
    X = np.column_stack((np.ones(len(xx)),xx,yy,xx*yy,xx*xx,yy*yy))
    for _ in range(4):
        coef = np.linalg.lstsq(X,c,rcond=None)[0]
        residual = np.linalg.norm(c-X@coef,axis=1)
        keep = residual<=max(np.percentile(residual,80),1.0)
        X,c = X[keep],c[keep]
    if np.median(np.linalg.norm(c-X@coef,axis=1))>15:
        return None
    return coef

def predict(coef,w,h):
    y,x = np.mgrid[:h,:w].astype(np.float32)
    x/=w
    y/=h
    return (coef[0]+x[...,None]*coef[1]+y[...,None]*coef[2]+(x*y)[...,None]*coef[3]+(x*x)[...,None]*coef[4]+(y*y)[...,None]*coef[5]).astype(np.float32)

def foreground(arr):
    f = arr.astype(np.float32)
    h,w = arr.shape[:2]
    r,g,b = f.transpose(2,0,1)
    sat = (f.max(2)-f.min(2))/np.maximum(f.max(2),1)
    blue = (b-r>35)&(g-r>25)&(sat>.30)
    white = (f.max(2)>235)&(sat<.065)
    border = np.concatenate((blue[0],blue[-1],blue[:,0],blue[:,-1]))
    if border.mean()>.22 or blue.mean()>.45:
        bg = edge_connected(blue,max(1,round(min(w,h)*.01)))
        bg |= edge_connected(white,max(1,round(min(w,h)*.008)))
        mask,kind = ~bg,'cyan_mat'
    else:
        coef = background_model(arr)
        if coef is not None:
            diff = np.linalg.norm(f-predict(coef,w,h),axis=2)
            mask,kind = diff>19,'paper_polynomial'
        else:
            mask,kind = ~edge_connected(white,max(1,round(min(w,h)*.008))),'edge_white'
    mask = cv2.morphologyEx(mask.astype(np.uint8),cv2.MORPH_OPEN,np.ones((3,3),np.uint8))
    mask = cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((5,5),np.uint8)).astype(bool)
    return fill_holes(mask),kind

def external_components(mask):
    h,w = mask.shape
    contours,_ = cv2.findContours(mask.astype(np.uint8),cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    out=[]
    for c in contours:
        x,y,cw,ch = cv2.boundingRect(c)
        area = cv2.contourArea(c)
        if area<w*h*.0012 or cw<9 or ch<9:
            continue
        touches = x<4 or y<4 or x+cw>w-4 or y+ch>h-4
        if touches and (cw<w*.025 or ch<h*.02 or area<w*h*.006):
            continue
        out.append(c.reshape(-1,2))
    return sorted(out,key=lambda c:(int(c[:,1].min()//max(20,h*.07)),int(c[:,0].min())))

def detect(arr,row):
    mask,background = foreground(arr)
    typ = row.get('primary_type','single_rect')
    h,w=arr.shape[:2]
    number=int(row['name'].rsplit('_',1)[-1].split('.')[0])
    if typ=='textile' or 27<=number<=32 or (255<=number<=262) or (268<=number<=292):
        return [np.array([[0,0],[w-1,0],[w-1,h-1],[0,h-1]])],'whole_textile',['保留整幅布面扫描，不按印花抠像；柔性变形待人工复核']
    if typ=='full_bleed':
        return [np.array([[0,0],[w-1,0],[w-1,h-1],[0,h-1]])],'whole_print',['完整印刷面保全：未确认的纸边暂保留，不按浅色图案抠像；边界待复核']
    contours = external_components(mask)
    expected = row.get('object_count_hint',1)
    if not isinstance(expected,int):
        expected=1
    warnings=[]
    if not contours:
        contours=[np.array([[0,0],[w-1,0],[w-1,h-1],[0,h-1]])]
        warnings.append('未可靠检出外边缘，保留整幅待复核')
    if typ in ('textile','full_bleed','single_rect','single_irregular') and len(contours)>1:
        biggest=max(contours,key=cv2.contourArea)
        if typ in ('single_irregular','textile') or cv2.contourArea(biggest)>w*h*.4:
            contours=[biggest]
        else:
            contours=[cv2.convexHull(np.concatenate(contours)).reshape(-1,2)]
            warnings.append('整张浅色印刷页边缘不确定，保留图案整体外包范围')
    if typ=='multi_objects' and expected and len(contours)!=expected:
        warnings.append('物件数量待核对：分类提示%d，自动检出%d'%(expected,len(contours)))
    return contours,background,warnings

def level_angle(poly,typ):
    box=cv2.boxPoints(cv2.minAreaRect(poly.astype(np.float32)))
    edges=np.roll(box,-1,axis=0)-box
    e=edges[np.argmax(np.linalg.norm(edges,axis=1))]
    angle=(math.degrees(math.atan2(float(e[1]),float(e[0])))+45)%90-45
    if typ=='textile' or abs(angle)>18:
        return 0.0
    return float(angle) if abs(angle)>=.04 else 0.0

def render(image,poly,angle,scale,holes=None):
    p=poly.astype(np.float64)/scale
    iw,ih=image.size
    lo=np.maximum(np.floor(p.min(0)).astype(int)-5,0)
    hi=np.minimum(np.ceil(p.max(0)).astype(int)+6,[iw,ih])
    x0,y0=map(int,lo)
    x1,y1=map(int,hi)
    crop=np.array(image.crop((x0,y0,x1,y1)).convert('RGB'))
    local=p-[x0,y0]
    mask=np.zeros(crop.shape[:2],np.uint8)
    cv2.fillPoly(mask,[np.round(local*16).astype(np.int32)],255,lineType=cv2.LINE_AA,shift=4)
    for hole in holes or []:
        local_hole=np.asarray(hole,dtype=np.float64)/scale-[x0,y0]
        cv2.fillPoly(mask,[np.round(local_hole*16).astype(np.int32)],0,lineType=cv2.LINE_AA,shift=4)
    mat=cv2.getRotationMatrix2D((0,0),angle,1.0)
    bounds=np.array([[0,0],[crop.shape[1],0],[crop.shape[1],crop.shape[0]],[0,crop.shape[0]]])
    mapped=bounds@mat[:,:2].T+mat[:,2]
    mn=mapped.min(0)
    mat[:,2]-=mn
    dims=tuple(np.ceil(mapped.max(0)-mn).astype(int))
    if abs(angle)>=.001:
        a=cv2.warpAffine(mask,mat,dims,flags=cv2.INTER_LINEAR)
        rgbp=crop.astype(np.float32)*(mask[...,None].astype(np.float32)/np.float32(255))
        rgbp=cv2.warpAffine(rgbp,mat,dims,flags=cv2.INTER_CUBIC)
        rgb=np.clip(rgbp*255/np.maximum(a[...,None],1),0,255).astype(np.uint8)
    else:
        a,rgb=mask,crop
    yy,xx=np.where(a>0)
    l,t,r,b=int(xx.min()),int(yy.min()),int(xx.max())+1,int(yy.max())+1
    result=Image.fromarray(np.dstack((rgb[t:b,l:r],a[t:b,l:r])))
    mat[:,2]-=[l,t]
    mat[:,2]-=mat[:,:2]@np.array([x0,y0])
    return result,mat

def flatten(im,size=(650,850)):
    im=im.copy()
    im.thumbnail(size,Image.Resampling.LANCZOS)
    yy,xx=np.mgrid[:im.height,:im.width]
    check=np.where(((xx//12+yy//12)%2)[...,None],222,242).astype(np.uint8)
    bg=Image.fromarray(np.repeat(check,3,axis=2))
    bg.paste(im,mask=im.getchannel('A') if im.mode=='RGBA' else None)
    return bg

def process(path,row,preview_only=False):
    tic=time.time()
    before=path.stat()
    sha=hashlib.sha256(path.read_bytes()).hexdigest()
    with Image.open(path) as opened:
        opened.load()
        dpi=opened.info.get('dpi')
        image=opened.convert('RGB')
    analysis=image.copy()
    analysis.thumbnail((1600,1600),Image.Resampling.LANCZOS)
    scale=np.array([analysis.width/image.width,analysis.height/image.height],dtype=np.float64)
    polygons,bg,warnings=detect(np.array(analysis),row)
    if bg in ('whole_textile','whole_print'):
        polygons=[np.array([[0,0],[image.width-1,0],[image.width-1,image.height-1],[0,image.height-1]],dtype=np.float64)*scale]
    manual=manual_entry(path.name)
    fingerprint=boundary_fingerprint(path.name,row)
    orientation=orientation_entry(path.name)
    if manual:
        warnings=[s for s in warnings if not s.startswith(('完整印刷面保全','整张浅色印刷页','物件数量待核对','未可靠检出外边缘','保留整幅布面扫描'))]
    if manual.get('polygon_source'):
        polygons=[np.array(manual['polygon_source'],np.float32)*scale]
        warnings.append('已采用逐件复核边界')
    elif manual.get('polygons_source'):
        polygons=[np.array(p,np.float32)*scale for p in manual['polygons_source']]
        warnings.append('已采用逐件复核边界')
    typ=row.get('primary_type','single_rect')
    result=dict(name=path.name,source=str(path),source_size=list(image.size),sha256=sha,classification=row,warnings=warnings,pieces=[],background=bg,analysis_size=list(analysis.size),preview_only=preview_only,pipeline_revision=REVISION,boundary_fingerprint=fingerprint,manual_boundary=bool(manual),review_notes=manual.get('notes',[]))
    output_dir=DEST/('00_预检样张' if preview_only else '01_逐张处理')/path.stem
    output_dir.mkdir(parents=True,exist_ok=True)
    thumbs=[]
    overlay=analysis.copy()
    draw=ImageDraw.Draw(overlay)
    for j,poly in enumerate(polygons,1):
        poly=poly.astype(np.float32)
        rect=cv2.minAreaRect(poly)
        fill=cv2.contourArea(poly)/max(1,rect[1][0]*rect[1][1])
        number=int(path.stem.rsplit('_',1)[-1])
        rectangular_multi=(number in (1,2,3,4,12,13,70,71,87,211,212,222,223,224,225,234,235,236,237,238,239,240)) or number>=293
        if not manual and (typ in ('single_rect','full_bleed') or (typ=='multi_objects' and rectangular_multi)):
            poly=cv2.boxPoints(cv2.minAreaRect(poly)).reshape(-1,2)
            poly[:,0]=np.clip(poly[:,0],0,analysis.width-1)
            poly[:,1]=np.clip(poly[:,1],0,analysis.height-1)
        angle=manual.get('angle_ccw',0.0 if bg in ('whole_textile','whole_print') else level_angle(poly/scale,typ))
        if manual.get('angles_ccw'):
            angle=manual['angles_ccw'][j-1]
        angle+=orientation.get(str(j),0.0)
        holes=[np.asarray(p,dtype=np.float64)*scale for p in manual.get('holes_source',[])]
        im,matrix=render(analysis if preview_only else image,poly,angle,1.0 if preview_only else scale,holes=holes)
        output=output_dir/('%s__%02d.png'%(path.stem,j))
        im.save(output,compress_level=2,**({'dpi':dpi} if dpi else {}))
        thumb=flatten(im)
        thumbs.append(thumb)
        thumb.save(output_dir/('%s__%02d_预览.jpg'%(path.stem,j)),quality=90)
        draw.line([tuple(x) for x in poly]+[tuple(poly[0])],fill='#e62626',width=3)
        result['pieces'].append(dict(index=j,path=str(output),size=list(im.size),angle_ccw=angle,source_to_output=matrix.tolist(),polygon_source=(poly/scale).tolist(),holes_source=manual.get('holes_source',[]),fill_ratio=fill,unit_scale=bool(np.allclose(np.linalg.svd(matrix[:,:2],compute_uv=False),[1,1]))))
        im.close()
    canvas=Image.new('RGB',(1400,1000),'white')
    left=flatten(analysis,(690,930))
    canvas.paste(left,((700-left.width)//2,35))
    n=len(thumbs)
    cols=max(1,math.ceil(math.sqrt(n*.8)))
    rows=math.ceil(n/cols)
    for j,thumb in enumerate(thumbs):
        thumb.thumbnail((680//cols-8,920//rows-8),Image.Resampling.LANCZOS)
        x=705+(j%cols)*(680//cols)+(680//cols-thumb.width)//2
        y=35+(j//cols)*(920//rows)+(920//rows-thumb.height)//2
        canvas.paste(thumb,(x,y))
    d=ImageDraw.Draw(canvas)
    d.text((10,8),path.name+' / source',fill='black')
    d.text((710,8),'%s / %d pieces'%(typ,n),fill='black')
    canvas.save(output_dir/'源图与处理对照.jpg',quality=90)
    overlay.thumbnail((850,1100),Image.Resampling.LANCZOS)
    overlay.save(output_dir/'边界定位.jpg',quality=90)
    now=path.stat()
    if (now.st_size,now.st_mtime_ns)!=(before.st_size,before.st_mtime_ns):
        raise RuntimeError('Source changed during read-only processing')
    result.update(seconds=round(time.time()-tic,2),source_unchanged=True)
    (output_dir/'处理记录.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    return result

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--preview-only',action='store_true')
    parser.add_argument('--numbers',default='')
    parser.add_argument('--worker',type=int,default=0)
    parser.add_argument('--workers',type=int,default=1)
    parser.add_argument('--resume',action='store_true')
    parser.add_argument('--refresh',action='store_true')
    args=parser.parse_args()
    classes=records()
    selected={int(x) for x in args.numbers.split(',') if x}
    result_path=HERE/('%s_worker_%d.json'%('preview' if args.preview_only else 'native',args.worker))
    rows=[]
    for idx,p in enumerate(sorted(SOURCE.glob('*.png'))):
        number=int(p.stem.rsplit('_',1)[-1])
        if (selected and number not in selected) or idx%args.workers!=args.worker:
            continue
        try:
            if p.name not in classes:
                raise RuntimeError('Missing manual classification: '+p.name)
            existing=DEST/('00_预检样张' if args.preview_only else '01_逐张处理')/p.stem/'处理记录.json'
            saved=json.loads(existing.read_text(encoding='utf-8')) if existing.exists() else None
            if saved and ((args.resume and not args.refresh) or (args.refresh and saved.get('boundary_fingerprint')==boundary_fingerprint(p.name,classes[p.name]))):
                result=saved
                result['resumed']=True
            else:
                result=process(p,classes[p.name],args.preview_only)
            print(json.dumps(dict(index=idx+1,name=p.name,pieces=len(result['pieces']),seconds=result['seconds'],warnings=result['warnings']),ensure_ascii=False),flush=True)
        except Exception as exc:
            result=dict(name=p.name,error=repr(exc),traceback=traceback.format_exc(limit=4))
            print(json.dumps(result,ensure_ascii=False),flush=True)
        rows.append(result)
        result_path.write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')

if __name__=='__main__':
    main()
