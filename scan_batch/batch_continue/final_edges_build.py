"""Physical outlines for the last explicit review set. Original scans are read only."""
from pathlib import Path
import importlib.util, json, math, sys
import numpy as np
from PIL import Image, ImageDraw
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
import batch_pipeline as pipe
cv2=pipe.cv2
Image.MAX_IMAGE_PIXELS=None
OUT=HERE/'final_edge_diagnostics'
OUT.mkdir(exist_ok=True)
SPEC={
7:([[0,0],[884,0],[880,158],[892,161],[900,167],[902,179],[867,1198],[0,1167]],180-1.75,'uncertain_transparent_edges',['保留透明文件夹白色实体区与焊边，未沿粉色印花裁切。','顶边被衬纸覆盖，暂保留遮挡区；本张不能认定已完全去白边。','源扫描左侧截断，不补画缺失部分。']),
8:([[151,1186],[174,178],[176,169],[182,159],[191,154],[203,152],[508,159],[511,178],[519,195],[532,211],[548,223],[565,229],[580,231],[595,229],[611,222],[627,211],[638,196],[645,180],[648,164],[1017,173],[1017,1211]],180+1.58,'reviewed_partial_physical_page',['依透明外缘保留白色实体边、圆形拇指凹口与完整印花。','源扫描右侧截断；内部白色衬纸及透白实体未按颜色抠除。']),
9:([[61,1339],[64,326],[66,315],[74,306],[88,301],[394,301],[397,320],[405,337],[418,352],[435,364],[451,369],[465,371],[480,368],[496,361],[511,350],[522,335],[528,317],[532,302],[1017,302],[1017,1341]],180,'reviewed_partial_physical_page',['沿实体透明外轮廓保留上下白色实体面，去除左侧蓝垫与上方衬纸。','圆形拇指凹口依实体轮廓处理；右侧扫描截断，不补画。']),
10:([[0,103],[946,96],[952,100],[956,115],[965,1120],[960,1131],[939,1137],[938,1144],[0,1145]],-0.42,'uncertain_transparent_edges',['透明文件夹齿状焊边和白色印刷实体边均保留。','底部白色衬纸与透明实体的交界仍有不确定性，保守保边，需原物复核。','源扫描左侧截断，不补画。']),
11:([[164,51],[1017,50],[1017,1089],[177,1085],[168,1081],[165,1072]],-0.05,'reviewed_partial_physical_page',['保留实体原有白色上下边，按可见文件夹外轮廓裁掉周围衬纸。','源扫描右侧截断，未沿印花内缩。']),
151:([[0,120],[781,147],[740,1227],[0,1204]],272.0,'reviewed_partial_physical_page',['按完整实体面外边缘裁周边，保留蓝色封边和浅色图案。','左侧在源扫描中已截断；缺失部分不补画。']),
152:([[178,135],[1017,137],[1017,1221],[178,1218],[177,861],[149,860],[122,855],[96,847],[70,837],[49,828],[38,826],[26,828],[20,826],[28,824],[20,821],[28,820],[20,815],[29,818],[25,811],[34,816],[35,811],[41,818],[61,829],[88,839],[115,847],[145,853],[177,854]],270.14,'reviewed_partial_physical_page',['按完整实体面外边缘裁周边，保留蓝色封边、白色印花与左侧外伸细绳附件。','右侧在源扫描中已截断；缺失部分不补画。']),
153:([[0,136],[826,157],[801,1239],[0,1219]],271.35,'reviewed_partial_physical_page',['按完整实体面外边缘裁周边，保留蓝色封边和整片浅色图案。','左侧在源扫描中已截断，不补画。']),
154:([[0,88],[1017,88],[1017,1171],[0,1171]],270.0,'reviewed_partial_physical_page',['保留左侧白色或透明实体延边，不按黄色印刷面内缩。','白色圆扣及金属中心为实体组成，完整保留。','右侧在源扫描中已截断，不补画。'])
}

def textile(arr):
    rgb=arr.astype(np.int16)
    mask=((rgb[:,:,2]-rgb[:,:,0]>18)&(rgb[:,:,1]-rgb[:,:,0]>12)).astype(np.uint8)
    # The object is wholly inside this reviewed ROI; scanner frame pixels are excluded.
    h,w=mask.shape
    keep=np.zeros_like(mask);keep[int(h*.02):int(h*.90),int(w*.15):int(w*.75)]=1
    mask*=keep
    mask=cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((7,7),np.uint8))
    cs,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    c=max(cs,key=cv2.contourArea)
    return cv2.approxPolyDP(c,.7,True).reshape(-1,2).astype(float)

def refine_blue_quad(arr,p):
    red=arr[:,:,0].astype(np.int16)
    blue=((arr[:,:,2].astype(np.int16)-red>13)&(arr[:,:,1].astype(np.int16)-red>9)).astype(np.uint8)*255
    h,w=blue.shape
    lines=[];evidence=[]
    for i in range(4):
        a,b=p[i],p[(i+1)%4];v=b-a;u=v/np.linalg.norm(v);normal=np.array([-u[1],u[0]])
        clipped=max(a[0],b[0])<1 or min(a[0],b[0])>w-2
        found=[]
        if not clipped:
            for t in np.linspace(.06,.94,130):
                q=a+t*v;ds=np.arange(-60,61,dtype=float);xy=q+ds[:,None]*normal
                vals=cv2.remap(blue,xy[:,0].astype(np.float32)[None],xy[:,1].astype(np.float32)[None],cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)[0]>127
                stable=np.convolve(vals.astype(int),np.ones(7,dtype=int),mode='valid')>=6
                candidates=np.flatnonzero(stable)
                if len(candidates) and 2<candidates[0]<110:
                    found.append(q+ds[candidates[0]]*normal)
        if len(found)>20:
            q=np.array(found);offset=(q-a)@normal;ok=np.abs(offset-np.median(offset))<9
            if ok.sum()>20:
                q=q[ok];vx,vy,x,y=cv2.fitLine(q.astype(np.float32),cv2.DIST_HUBER,0,.01,.01).ravel();direction=np.array([vx,vy]);direction*=1 if direction@u>0 else -1
                lines.append((np.array([x,y]),direction));evidence.append({'edge':i,'native_support':len(q),'native_offset_median':float(np.median((q-a)@normal))});continue
        lines.append((a,u));evidence.append({'edge':i,'native_support':len(found),'manual_retained':True,'scan_cutoff':bool(clipped)})
    result=[]
    for i in range(4):
        a,u=lines[i-1];b,v=lines[i];q=a+np.linalg.solve(np.c_[u,-v],b-a)[0]*u
        result.append(q if np.linalg.norm(q-p[i])<85 else p[i])
    p=np.array(result);p[:,0]=np.clip(p[:,0],0,w-1);p[:,1]=np.clip(p[:,1],0,h-1)
    return p,evidence

def build():
    rows=[]
    for n in sorted([*SPEC,56]):
        with Image.open(pipe.SOURCE/f'IMG_20260729_{n:04d}.png') as im:
            native=im.convert('RGB')
        scale=np.array([1018/native.width,1399/native.height])
        if n==56:
            poly=textile(np.asarray(native))
            angle=184.60
            status='reviewed_whole_textile_outline'
            notes=['按整件蓝色织物实物轮廓透明抠图，保留白色印花、缝线和折叠。','旋转以长直侧边为依据；柔性褶皱与折叠不做拉伸、补画或展开。']
        else:
            points,angle,status,notes=SPEC[n]
            if n==7:angle=181.95
            poly=np.array(points,dtype=float)/scale
            poly[:,0]=np.clip(poly[:,0],0,native.width-1)
            poly[:,1]=np.clip(poly[:,1],0,native.height-1)
            if n in (151,153):
                poly,evidence=refine_blue_quad(np.asarray(native),poly)
                (OUT/f'{n:04d}_native_edge_evidence.json').write_text(json.dumps(evidence,indent=2),encoding='utf-8')
        row={'name':f'IMG_20260729_{n:04d}.png','polygons_source':[poly.tolist()],'angle_ccw':angle,'notes':notes,'boundary_status':status,'angle_convention':'absolute_ccw_total_including_upright_orientation'}
        rows.append(row)
        analysis=native.copy();analysis.thumbnail((1018,1399),Image.Resampling.LANCZOS)
        sf=np.array([analysis.width/native.width,analysis.height/native.height])
        rgba,_=pipe.render(analysis,poly*sf,angle,1.0)
        pipe.flatten(rgba,(1400,1400)).save(OUT/f'{n:04d}_candidate.jpg',quality=94)
        dr=ImageDraw.Draw(analysis);dr.line([tuple(p) for p in poly*sf]+[tuple(poly[0]*sf)],fill=(255,0,0),width=2)
        analysis.save(OUT/f'{n:04d}_outline.jpg',quality=94)
        native.close()
    (HERE/'final_edges.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
    print('rows',len(rows))

if __name__=='__main__':build()
