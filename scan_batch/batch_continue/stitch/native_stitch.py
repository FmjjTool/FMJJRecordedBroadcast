"""Native, unit-scale scan compositing. Sources are opened read-only."""
from pathlib import Path
import argparse, hashlib, json, math, sys, time
import numpy as np
from PIL import Image
from scipy.optimize import least_squares
HERE=Path(__file__).resolve().parent
BASE=HERE.parents[1]
sys.path.insert(0,str(BASE/'vendor'))
import cv2
cv2.setNumThreads(2)
Image.MAX_IMAGE_PIXELS=None
SRC=Path('D:/扫描件')
DEST=Path('D:/扫描件处理_全量_20261222/02_互补海报合并')
GROUPS={'0019_0022':[19,21,22],'0089_0091':[89,90,91],
 '0092_0094':[92,93,94],'0095_0097':[95,96,97],
 '0098_0100':[98,99,100],'0131_0136':[131,132,133,134,135,136]}
UPRIGHT={'0019_0022':180,'0089_0091':90,'0092_0094':90,
 '0095_0097':0,'0098_0100':0,'0131_0136':180}
# Reviewed physical print boundaries in the existing 1018x1400 analysis coordinates.
# Scan-perimeter coordinates indicate clipped content, not an actual paper edge.
POLYS={
19:[[0,45],[947,53],[946,1372],[0,1367]],
21:[[84,53],[1018,72],[1018,1400],[63,1376]],
22:[[0,58],[1018,54],[1018,1380],[0,1383]],
89:[[0,0],[959,0],[952,1400],[0,1400]],
90:[[0,13],[1018,15],[1018,1400],[0,1400]],
91:[[0,6],[1018,11],[1018,1400],[0,1400]],
92:[[0,0],[979,0],[979,1392],[0,1394]],
93:[[0,0],[1018,0],[1018,1396],[0,1397]],
94:[[0,0],[1018,0],[1018,1395],[0,1393]],
95:[[0,0],[980,0],[982,1314],[0,1316]],
96:[[0,25],[1018,37],[1018,1357],[0,1346]],
97:[[33,37],[1018,56],[1018,1377],[15,1355]],
98:[[0,27],[929,32],[929,1342],[0,1345]],
99:[[0,47],[1018,56],[1018,1368],[0,1357]],
100:[[53,33],[1018,56],[1018,1370],[27,1344]],
131:[[0,0],[882,0],[870,1283],[0,1273]],
132:[[0,0],[1018,0],[1018,1263],[0,1247]],
133:[[76,0],[1018,0],[1018,1216],[81,1212]],
134:[[63,0],[1018,0],[1018,1223],[54,1211]],
135:[[0,0],[1018,0],[1018,1182],[0,1168]],
136:[[0,0],[836,0],[856,1093],[852,1113],[836,1133],[781,1146],[0,1159]],
}
# Complete faces and signatures stay with one source wherever it has real coverage.
PROTECTED={21:[[250,650,900,1100]],22:[[400,930,900,1380]],
89:[[250,430,950,1040]],93:[[600,570,1000,1000]],
95:[[100,40,950,850]],97:[[220,330,640,700]],
99:[[400,390,820,840]],100:[[70,130,900,530]],135:[[330,280,710,690]]}
SEAM_LONG_SIDE=2000
MIN_NATIVE_PATCHES=20
KNOWN_PAIR_OVERRIDE={}

def stem(n):return f'IMG_20260729_{n:04d}'
def rigid(theta,tx,ty):
 c,s=np.cos(theta),np.sin(theta)
 return np.array([[c,-s,tx],[s,c,ty],[0.,0.,1.]])
def map_points(M,p):return np.asarray(p)@M[:2,:2].T+M[:2,2]
def fit_rigid(A,B):
 ca,cb=A.mean(0),B.mean(0)
 u,s,vh=np.linalg.svd((B-cb).T@(A-ca));R=vh.T@u.T
 if np.linalg.det(R)<0:vh[-1]*=-1;R=vh.T@u.T
 return np.vstack([np.c_[R,ca-R@cb],[0.,0.,1.]])
def angle(M):return float(np.arctan2(M[1,0],M[0,0]))
def native(n):
 with Image.open(SRC/(stem(n)+'.png')) as im:return np.asarray(im.convert('RGB')).copy()

def refine_polygon(n,arr,scale):
 p=np.array(POLYS[n],float)/scale
 h,w=arr.shape[:2];gray=cv2.cvtColor(arr,cv2.COLOR_RGB2GRAY).astype(np.float32)
 lines=[];evidence=[]
 for i in range(len(p)):
  a,b=p[i],p[(i+1)%len(p)];v=b-a;length=np.linalg.norm(v);u=v/length;normal=np.array([-u[1],u[0]])
  clipped=(max(a[0],b[0])<1 or max(a[1],b[1])<1 or min(a[0],b[0])>w-2 or min(a[1],b[1])>h-2)
  accepted=[]
  if not clipped and length>300:
   for t in np.linspace(.08,.92,min(160,max(20,int(length/30)))):
    q=a+t*v;ds=np.arange(-30,31,dtype=float);coords=q+ds[:,None]*normal
    values=cv2.remap(gray,coords[:,0].astype(np.float32)[None],coords[:,1].astype(np.float32)[None],cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)[0]
    drop=values[:-4]-values[4:];k=int(np.argmax(drop));d=float(ds[k]+2)
    if drop[k]>22 and values[k]>205:accepted.append(q+d*normal)
  if len(accepted)>=12:
   q=np.array(accepted);dist=(q-a)@normal;med=np.median(dist);ok=np.abs(dist-med)<7
   if ok.sum()>=10:
    q=q[ok];vx,vy,x,y=cv2.fitLine(q.astype(np.float32),cv2.DIST_HUBER,0,.01,.01).ravel()
    direction=np.array([vx,vy]);direction*=1 if direction@u>=0 else -1
    lines.append((np.array([x,y],float),direction));evidence.append({'edge':i,'accepted':int(len(q)),'normal_offset_native_px':float(np.median((q-a)@normal))});continue
  lines.append((a,u));evidence.append({'edge':i,'accepted':len(accepted),'manual_boundary_retained':True,'clipped_source_perimeter':bool(clipped)})
 refined=[]
 for i in range(len(p)):
  a,u=lines[i-1];b,v=lines[i];mat=np.c_[u,-v]
  if abs(np.linalg.det(mat))<.01:refined.append(p[i]);continue
  q=a+np.linalg.solve(mat,b-a)[0]*u
  refined.append(q if np.linalg.norm(q-p[i])<80 else p[i])
 out=np.array(refined);out[:,0]=np.clip(out[:,0],0,w-1);out[:,1]=np.clip(out[:,1],0,h-1)
 center=out.mean(0);direc=center-out;out+=.6*direc/np.maximum(np.linalg.norm(direc,axis=1)[:,None],1)
 return out,evidence

def get_features(ids):
 result={};sift=cv2.SIFT_create(nfeatures=10000,contrastThreshold=.018,edgeThreshold=12)
 for n in ids:
  path=BASE/'stitch_review'/'analysis_views'/(stem(n)+'.jpg')
  a=np.asarray(Image.open(path).convert('RGB'));meta=json.loads(path.with_suffix('.json').read_text())
  scale=np.array([meta['scale_x'],meta['scale_y']]);poly=np.array(POLYS[n],float)
  mask=np.zeros(a.shape[:2],np.uint8);cv2.fillPoly(mask,[np.round(poly).astype(np.int32)],255);mask=cv2.erode(mask,np.ones((13,13),np.uint8))
  k,d=sift.detectAndCompute(cv2.cvtColor(a,cv2.COLOR_RGB2GRAY),mask)
  result[n]={'array':a,'meta':meta,'scale':scale,'keypoints':k,'descriptors':d}
 return result

def refine_matches(A,B,ga,gb,R):
 chosen=[];occupied=set()
 for i,p in enumerate(A):
  cell=tuple((p/280).astype(int))
  if cell not in occupied:chosen.append(i);occupied.add(cell)
  if len(chosen)>=250:break
 aa=[];bb=[];ncc=[];R=R[:2,:2];center=np.array([46.,46.]);W=np.c_[R,center-R@center]
 for i in chosen:
  pa,pb=A[i],B[i]
  if min(*pa,*pb)<65 or pa[0]>ga.shape[1]-65 or pa[1]>ga.shape[0]-65 or pb[0]>gb.shape[1]-65 or pb[1]>gb.shape[0]-65:continue
  template=cv2.getRectSubPix(ga,(49,49),tuple(pa.astype(float)))
  if template.std()<7:continue
  search=cv2.getRectSubPix(gb,(93,93),tuple(pb.astype(float)))
  search=cv2.warpAffine(search,W,(93,93),flags=cv2.INTER_LINEAR)[8:-8,8:-8]
  score=cv2.matchTemplate(search,template,cv2.TM_CCOEFF_NORMED);_,v,_,loc=cv2.minMaxLoc(score);x,y=loc
  if v<.78 or min(x,y)<2 or x>=score.shape[1]-2 or y>=score.shape[0]-2:continue
  dx=dy=0.
  for axis in [0,1]:
   v0=score[y,x];vm=score[y-int(axis==1),x-int(axis==0)];vp=score[y+int(axis==1),x+int(axis==0)];den=float(vm-2*v0+vp)
   delta=float(.5*(vm-vp)/den) if abs(den)>1e-8 else 0.
   if axis==0:dx=np.clip(delta,-1,1)
   else:dy=np.clip(delta,-1,1)
  offset=np.array([x+dx-(score.shape[1]-1)/2,y+dy-(score.shape[0]-1)/2])
  aa.append(pa);bb.append(pb+R.T@offset);ncc.append(float(v))
 return np.array(aa),np.array(bb),ncc

def calculate(group):
 ids=GROUPS[group];f=get_features(ids);old=json.loads((BASE/'stitch_review'/'geometry_report.json').read_text())
 if group in KNOWN_PAIR_OVERRIDE:
  g={'pairs':KNOWN_PAIR_OVERRIDE[group]}
 elif group in [g['group'] for g in old['groups']]:
  g=next(g for g in old['groups'] if g['group']==group)
 else:
  g={'pairs':[p for gg in old['groups'] for p in gg['pairs'] if p['a'] in ids and p['b'] in ids]}
 pairs=[]
 native_polys={};boundary_evidence={};source_meta={}
 for n in ids:
  arr=native(n);poly,evidence=refine_polygon(n,arr,f[n]['scale']);native_polys[n]=poly;boundary_evidence[n]=evidence
  source_meta[n]={'name':stem(n)+'.png','native_size':[arr.shape[1],arr.shape[0]],'sha256':hashlib.file_digest((SRC/(stem(n)+'.png')).open('rb'),'sha256').hexdigest()};del arr
 for p in g['pairs']:
  if not p['status'].startswith('reliable'):continue
  a,b=p['a'],p['b'];fa,fb=f[a],f[b]
  matches=cv2.BFMatcher(cv2.NORM_L2).knnMatch(fb['descriptors'],fa['descriptors'],k=2);good=[m for m,n in matches if m.distance<.7*n.distance]
  A=np.float32([fa['keypoints'][m.trainIdx].pt for m in good]);B=np.float32([fb['keypoints'][m.queryIdx].pt for m in good])
  H,im=cv2.findHomography(B,A,cv2.RANSAC,2.5,maxIters=7000,confidence=.999)
  valid=im.ravel().astype(bool);A=A[valid]/fa['scale'];B=B[valid]/fb['scale'];M=fit_rigid(A,B)
  ga=cv2.cvtColor(native(a),cv2.COLOR_RGB2GRAY);gb=cv2.cvtColor(native(b),cv2.COLOR_RGB2GRAY)
  AA,BB,ncc=refine_matches(A,B,ga,gb,M);del ga,gb
  if len(AA)<MIN_NATIVE_PATCHES:raise ValueError(f'Native patch support too small: {a}/{b}: {len(AA)}')
  M=fit_rigid(AA,BB)
  for _ in range(3):
   error=np.linalg.norm(map_points(M,BB)-AA,axis=1);ok=error<max(4.,np.median(error)*3.5);AA,BB=AA[ok],BB[ok];M=fit_rigid(AA,BB)
  error=np.linalg.norm(map_points(M,BB)-AA,axis=1)
  scale=float(np.sum((AA-AA.mean(0))*((BB-BB.mean(0))@M[:2,:2].T))/np.sum((BB-BB.mean(0))**2))
  pairs.append({'a':a,'b':b,'A':AA,'B':BB,'M':M,'native_patch_count':len(AA),'median_ncc':float(np.median(ncc)),
   'native_rigid_median_px':float(np.median(error)),'native_rigid_p90_px':float(np.percentile(error,90)),'similarity_scale_diagnostic_only':scale})
  print(group,a,b,'native',len(AA),'median',round(float(np.median(error)),3),flush=True)
 transforms={ids[0]:np.eye(3)}
 while len(transforms)<len(ids):
  best=None
  for p in pairs:
   if (p['a'] in transforms)==(p['b'] in transforms):continue
   a,b=p['a'],p['b'];M=p['M']
   if b in transforms:a,b=b,a;M=np.linalg.inv(M)
   cand=(p['native_patch_count'],b,transforms[a]@M)
   if best is None or cand[0]>best[0]:best=cand
  if best is None:raise ValueError('Disconnected rigid graph')
  transforms[best[1]]=best[2]
 x0=np.array([z for n in ids[1:] for z in [angle(transforms[n]),*transforms[n][:2,2]]])
 def unpack(x):return {ids[0]:np.eye(3)}|{n:rigid(*x[i*3:i*3+3]) for i,n in enumerate(ids[1:])}
 def residual(x):
  T=unpack(x)
  return np.concatenate([(map_points(T[p['a']],p['A'])-map_points(T[p['b']],p['B'])).ravel() for p in pairs])
 opt=least_squares(residual,x0,loss='soft_l1',f_scale=1.5,max_nfev=200,x_scale='jac');transforms=unpack(opt.x)
 angles=[];weights=[]
 for n in ids:
  pp=map_points(transforms[n],native_polys[n]);sp=native_polys[n];w,h=source_meta[n]['native_size']
  for i in range(len(pp)):
   j=(i+1)%len(pp);v=pp[j]-pp[i];length=np.linalg.norm(v)
   clip=(max(sp[i][0],sp[j][0])<2 or min(sp[i][0],sp[j][0])>w-3 or max(sp[i][1],sp[j][1])<2 or min(sp[i][1],sp[j][1])>h-3)
   if clip or length<600:continue
   angles.append(math.atan2(v[1],v[0]));weights.append(min(length,450))
 theta=.25*math.atan2(float(np.sum(np.sin(4*np.array(angles))*weights)),float(np.sum(np.cos(4*np.array(angles))*weights)))
 Q=rigid(-theta-math.radians(UPRIGHT[group]),0,0);T={n:Q@transforms[n] for n in ids}
 points=np.concatenate([map_points(T[n],native_polys[n]) for n in ids]);lo=np.floor(points.min(0)).astype(int);hi=np.ceil(points.max(0)).astype(int)
 shift=rigid(0,-lo[0],-lo[1]);T={n:shift@T[n] for n in ids};size=(hi-lo+1).tolist();pair_report=[]
 for p in pairs:
  err=np.linalg.norm(map_points(T[p['a']],p['A'])-map_points(T[p['b']],p['B']),axis=1)
  pair_report.append({k:v for k,v in p.items() if k not in ['A','B','M']}|{'matrix_b_to_a_native':p['M'].tolist(),'global_median_px':float(np.median(err)),'global_p90_px':float(np.percentile(err,90))})
 result={'group':group,'source_ids':ids,'output_size':size,'leveling_ccw_degrees':math.degrees(theta),'upright_ccw_degrees':UPRIGHT[group],
  'pixel_coordinate_convention':'OpenCV pixel centers, source-native -> final output-native; no scale/shear/perspective',
  'sources':[{**source_meta[n],'source_id':n,'source_to_output':T[n].tolist(),'physical_outline_native':native_polys[n].tolist(),
   'boundary_refinement':boundary_evidence[n],'unit_scale_singular_values':np.linalg.svd(T[n][:2,:2],compute_uv=False).tolist()} for n in ids],
  'pairs':pair_report,'limitations':['Rigid alignment retains scanner-local deformation and original folds/scratches.','No invented pixels, no missing-area fill, no inner-rectangle crop.','Outer boundary uses manually reviewed print edges refined from native scan gradients.'],
  'status':'native_candidate_requires_visual_review'}
 gd=HERE/group;gd.mkdir(exist_ok=True);(gd/'geometry.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8');return result

def make_seams(report):
 group=report['group'];W,H=report['output_size'];scale=min(1.,SEAM_LONG_SIDE/max(W,H));w,h=int(round(W*scale)),int(round(H*scale));S=np.diag([scale,scale,1.]);images=[];masks=[];physical=[]
 for s in report['sources']:
  n=s['source_id'];a=np.asarray(Image.open(BASE/'stitch_review'/'analysis_views'/(stem(n)+'.jpg')).convert('RGB'));sh,sw=a.shape[:2];nw,nh=s['native_size']
  N=np.diag([nw/sw,nh/sh,1.]);M=S@np.array(s['source_to_output'])@N;rgb=cv2.warpAffine(a,M[:2],(w,h),flags=cv2.INTER_LINEAR)
  mask=np.zeros((h,w),np.uint8);poly=map_points(S@np.array(s['source_to_output']),s['physical_outline_native']);cv2.fillPoly(mask,[np.round(poly).astype(np.int32)],255)
  images.append(rgb.astype(np.float32));masks.append(mask.copy());physical.append(mask)
 finder=cv2.detail_GraphCutSeamFinder('COST_COLOR_GRAD');um=[cv2.UMat(m) for m in masks];finder.find(images,[(0,0)]*len(images),um);masks=[u.get() for u in um]
 for i,s in enumerate(report['sources']):
  for box in PROTECTED.get(s['source_id'],[]):
   x0,y0,x1,y1=box;pp=np.array([[x0,y0],[x1,y0],[x1,y1],[x0,y1]],float);nw,nh=s['native_size'];pp*=np.array([nw/1018,nh/1400]);pp=map_points(S@np.array(s['source_to_output']),pp)
   roi=np.zeros((h,w),np.uint8);cv2.fillPoly(roi,[np.round(pp).astype(np.int32)],255);roi=cv2.erode(roi,np.ones((3,3),np.uint8));roi&=physical[i]
   for j in range(len(masks)):
    if j!=i:masks[j][roi>0]=0
   masks[i][roi>0]=255
 union=np.any(np.array(physical)>0,axis=0);owned=np.any(np.array(masks)>0,axis=0)
 for i in range(len(masks)):
  missing=union&~owned&(physical[i]>0);masks[i][missing]=255;owned|=missing
 masks=[cv2.bitwise_and(m,p) for m,p in zip(masks,physical)];composite=np.zeros((h,w,4),np.uint8);overlay=np.zeros((h,w,3),np.uint8)
 colors=np.array([[255,60,30],[30,230,30],[40,80,255],[220,40,220],[0,230,230],[230,190,10]])
 for i,(im,m) in enumerate(zip(images,masks)):
  sel=m>0;composite[sel,:3]=im[sel];composite[sel,3]=255;overlay[sel]=(im[sel]*.7+colors[i]*.3).astype(np.uint8)
 gd=HERE/group
 for i,m in enumerate(masks):Image.fromarray(m).save(gd/f'seam_owner_{report["sources"][i]["source_id"]:04d}.png')
 Image.fromarray(composite).save(gd/'native_candidate_preview.png');Image.fromarray(overlay).save(gd/'source_ownership_preview.jpg',quality=95)
 report['seam_analysis_size']=[w,h];report['seam_analysis_scale']=scale;report['seam_method']='OpenCV graph-cut COLOR_GRAD, complete-face/signature source ownership, 10-native-pixel local feather.'
 (gd/'geometry.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8');return report

def export(report):
 group=report['group'];W,H=report['output_size'];gd=HERE/group;out=DEST/group;out.mkdir(parents=True,exist_ok=True)
 acc=np.memmap(gd/'accumulator.tmp',dtype=np.float32,mode='w+',shape=(H,W,3));acc[:]=0
 ws=np.memmap(gd/'weights.tmp',dtype=np.float32,mode='w+',shape=(H,W));ws[:]=0
 for s in report['sources']:
  n=s['source_id'];M=np.array(s['source_to_output']);poly=map_points(M,s['physical_outline_native']);lo=np.maximum(np.floor(poly.min(0)).astype(int)-2,0);hi=np.minimum(np.ceil(poly.max(0)).astype(int)+3,[W,H]);bw,bh=(hi-lo).tolist()
  local=rigid(0,-lo[0],-lo[1])@M;a=native(n)
  # Exactly one interpolating RGB warp, from original pixels to final output coordinates.
  rgb=cv2.warpAffine(a,local[:2],(bw,bh),flags=cv2.INTER_CUBIC,borderMode=cv2.BORDER_REPLICATE);del a
  phy=np.zeros((bh,bw),np.uint8);pp=(poly-lo)*256;cv2.fillPoly(phy,[np.round(pp).astype(np.int32)],255,lineType=cv2.LINE_AA,shift=8)
  own=np.asarray(Image.open(gd/f'seam_owner_{n:04d}.png')).astype(np.uint8);ow,oh=own.shape[1],own.shape[0]
  N=np.array([[W/ow,0,-lo[0]],[0,H/oh,-lo[1]]],float);own=cv2.warpAffine(own,N,(bw,bh),flags=cv2.INTER_NEAREST)
  own=cv2.dilate(own,np.ones((21,21),np.uint8));weight=cv2.distanceTransform(own,cv2.DIST_L2,3);weight=np.minimum(weight/10,1)*(phy.astype(np.float32)/255)
  region=np.s_[lo[1]:hi[1],lo[0]:hi[0]];acc[region]+=rgb.astype(np.float32)*weight[:,:,None];ws[region]+=weight
  del rgb,phy,own,weight
  print(group,'warped native source',n,flush=True)
 rgba=np.memmap(gd/'rgba.tmp',dtype=np.uint8,mode='w+',shape=(H,W,4));rgba[:]=0
 for y in range(0,H,256):
  stop=min(H,y+256);weight=np.asarray(ws[y:stop]);valid=weight>1e-5;row=np.zeros((stop-y,W,4),np.uint8);rgb=np.asarray(acc[y:stop]).copy();rgb[valid]/=weight[valid,None]
  row[:,:,:3]=np.clip(np.rint(rgb),0,255).astype(np.uint8);row[:,:,3]=valid.astype(np.uint8)*255;rgba[y:stop]=row
 destination=out/f'{group}_原生透明保边.png';Image.fromarray(rgba).save(destination,compress_level=6)
 with Image.open(destination) as im:im.thumbnail((1600,1600));im.save(gd/'export_preview.png')
 report['output_file']=str(destination);report['output_bytes']=destination.stat().st_size;report['output_sha256']=hashlib.file_digest(destination.open('rb'),'sha256').hexdigest();report['native_source_rgb_warps_each']=1;report['status']='native_export_completed_pending_visual_review'
 (gd/'geometry.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
 del weight,row,rgb
 for a in [acc,ws,rgba]:a.flush();a._mmap.close()
 del a,acc,ws,rgba
 for name in ['accumulator.tmp','weights.tmp','rgba.tmp']:(gd/name).unlink()
 return report

def main():
 parser=argparse.ArgumentParser();parser.add_argument('--group',choices=list(GROUPS));parser.add_argument('--stage',choices=['geometry','seams','export','all'],default='all');args=parser.parse_args()
 for group in ([args.group] if args.group else GROUPS):
  start=time.time();path=HERE/group/'geometry.json'
  if args.stage in ['geometry','all']:report=calculate(group)
  else:report=json.loads(path.read_text(encoding='utf-8'))
  if args.stage in ['seams','all']:report=make_seams(report)
  if args.stage in ['export','all']:report=export(report)
  print(group,args.stage,'done',round(time.time()-start,1),'seconds',flush=True)
if __name__=='__main__':main()
