"""Overlap-calibrated unit-scale export, no invented or resized source content."""
from pathlib import Path
import sys,json,argparse,time,traceback,hashlib,math
import numpy as np
from PIL import Image
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/'stitch'))
import native_stitch as n
cv2=n.cv2
def calibrate(r):
 W,H=r['output_size'];s=min(1.,1600/max(W,H));w,h=round(W*s),round(H*s);S=np.diag([s,s,1]);ims=[];masks=[]
 for src in r['sources']:
  sid=src['source_id'];a=np.asarray(Image.open(n.BASE/'stitch_review'/'analysis_views'/(n.stem(sid)+'.jpg')).convert('RGB'))
  M=S@np.array(src['source_to_output'])@np.diag([src['native_size'][0]/a.shape[1],src['native_size'][1]/a.shape[0],1])
  im=cv2.warpAffine(a,M[:2],(w,h),flags=cv2.INTER_LINEAR)
  mask=np.zeros((h,w),np.uint8);p=n.map_points(S@np.array(src['source_to_output']),src['physical_outline_native']);cv2.fillPoly(mask,[np.rint(p).astype(np.int32)],255)
  mask=cv2.erode(mask,np.ones((11,11),np.uint8))>0
  gray=cv2.cvtColor(im,cv2.COLOR_RGB2GRAY).astype(np.float32);dx=cv2.Sobel(gray,cv2.CV_32F,1,0);dy=cv2.Sobel(gray,cv2.CV_32F,0,1)
  mask&=(dx*dx+dy*dy<35**2)&(im.min(2)>12)&(im.max(2)<243)
  ims.append(im.astype(np.float64));masks.append(mask)
 pairs=[]
 for i in range(len(ims)):
  for j in range(i+1,len(ims)):
   ok=masks[i]&masks[j];ys,xs=np.where(ok)
   if len(xs)<500:continue
   step=max(1,math.ceil(len(xs)/10000));ys,xs=ys[::step],xs[::step]
   pairs.append((i,j,ims[i][ys,xs],ims[j][ys,xs]))
 N=len(ims);g=np.ones((N,3));b=np.zeros((N,3));residuals=[]
 for ch in range(3):
  As=[];ys=[]
  for i,j,aa,bb in pairs:
   A=np.zeros((len(aa),2*(N-1)));target=np.zeros(len(aa))
   if i:
    A[:,2*(i-1)]=aa[:,ch];A[:,2*(i-1)+1]=100.
   else:target-=aa[:,ch]
   if j:
    A[:,2*(j-1)]-=bb[:,ch];A[:,2*(j-1)+1]-=100.
   else:target+=bb[:,ch]
   As.append(A);ys.append(target)
  if not As:continue
  A=np.concatenate(As);y=np.concatenate(ys);reg=np.eye(2*(N-1))*15.;prior=np.tile([1.,0.],N-1);x=prior.copy()
  for _ in range(8):
   e=A@x-y;ww=np.sqrt(np.minimum(1.,3./np.maximum(np.abs(e),1e-6)))
   x=np.linalg.lstsq(np.vstack([A*ww[:,None],reg]),np.r_[y*ww,reg@prior],rcond=None)[0]
  for i in range(1,N):g[i,ch]=x[2*(i-1)];b[i,ch]=x[2*(i-1)+1]*100.
  residuals.append(float(np.median(np.abs(A@x-y))))
 # Reject excessive corrections; retain the uncorrected source if scanner changes are not explained.
 accepted=bool(np.all((g>.72)&(g<1.32)) and np.all(np.abs(b)<35))
 if not accepted:g[:]=1;b[:]=0
 result={'method':'Robust global per-channel gain+bias from low-gradient true overlaps; base source unchanged; no geometry change.',
  'accepted':accepted,'overlap_pairs':len(pairs),'median_absolute_residual_RGB':residuals,
  'sources':[{'source_id':src['source_id'],'gain':g[i].tolist(),'bias':b[i].tolist()} for i,src in enumerate(r['sources'])]}
 return result,ims,masks
def low_frequency_fields(r,photo):
 W,H=r['output_size'];scale=min(1.,1800/max(W,H));w,h=round(W*scale),round(H*scale);S=np.diag([scale,scale,1]);lows=[];physical=[];weights=[];gd=n.HERE/r['group']
 for src,cor in zip(r['sources'],photo['sources']):
  sid=src['source_id'];a=np.asarray(Image.open(n.BASE/'stitch_review'/'analysis_views'/(n.stem(sid)+'.jpg')).convert('RGB'))
  M=S@np.array(src['source_to_output'])@np.diag([src['native_size'][0]/a.shape[1],src['native_size'][1]/a.shape[0],1])
  im=cv2.warpAffine(a,M[:2],(w,h),flags=cv2.INTER_LINEAR).astype(np.float32)*np.array(cor['gain'],np.float32)+np.array(cor['bias'],np.float32)
  phy=np.zeros((h,w),np.uint8);p=n.map_points(S@np.array(src['source_to_output']),src['physical_outline_native']);cv2.fillPoly(phy,[np.rint(p).astype(np.int32)],255);phy=phy.astype(np.float32)/255
  norm=cv2.GaussianBlur(phy,(0,0),8);blur=cv2.GaussianBlur(im*phy[:,:,None],(0,0),8)/np.maximum(norm[:,:,None],1e-6)
  own=np.asarray(Image.open(gd/f'seam_owner_{sid:04d}.png')).astype(np.uint8);own=cv2.resize(own,(w,h),interpolation=cv2.INTER_NEAREST)
  own=cv2.dilate(own,np.ones((101,101),np.uint8));wt=cv2.distanceTransform(own,cv2.DIST_L2,3);wt=np.minimum(wt/50,1)*phy
  lows.append(blur);physical.append(phy);weights.append(wt)
 total=np.maximum(np.sum(weights,axis=0),1e-6);target=sum(im*wt[:,:,None] for im,wt in zip(lows,weights))/total[:,:,None]
 fields=[(target-im)*phy[:,:,None] for im,phy in zip(lows,physical)]
 return fields,[w,h]
def export(r):
 group=r['group'];W,H=r['output_size'];gd=n.HERE/group;out=n.DEST/group;out.mkdir(parents=True,exist_ok=True)
 photo,_,_=calibrate(r);r['photometric_correction']=photo
 fields,field_size=low_frequency_fields(r,photo)
 acc=np.memmap(gd/'root_accumulator.tmp',dtype=np.float32,mode='w+',shape=(H,W,3));acc[:]=0
 ws=np.memmap(gd/'root_weights.tmp',dtype=np.float32,mode='w+',shape=(H,W));ws[:]=0
 for src,cor,field in zip(r['sources'],photo['sources'],fields):
  sid=src['source_id'];M=np.array(src['source_to_output']);poly=n.map_points(M,src['physical_outline_native']);lo=np.maximum(np.floor(poly.min(0)).astype(int)-2,0);hi=np.minimum(np.ceil(poly.max(0)).astype(int)+3,[W,H]);bw,bh=(hi-lo).tolist()
  local=n.rigid(0,-lo[0],-lo[1])@M;a=n.native(sid);rgb=cv2.warpAffine(a,local[:2],(bw,bh),flags=cv2.INTER_CUBIC,borderMode=cv2.BORDER_REPLICATE);del a
  phy=np.zeros((bh,bw),np.uint8);cv2.fillPoly(phy,[np.rint((poly-lo)*256).astype(np.int32)],255,lineType=cv2.LINE_AA,shift=8)
  own=np.asarray(Image.open(gd/f'seam_owner_{sid:04d}.png')).astype(np.uint8);oh,ow=own.shape
  N=np.array([[W/ow,0,-lo[0]],[0,H/oh,-lo[1]]],float);own=cv2.warpAffine(own,N,(bw,bh),flags=cv2.INTER_NEAREST);own=cv2.dilate(own,np.ones((81,81),np.uint8))
  wt=cv2.distanceTransform(own,cv2.DIST_L2,3);wt=np.minimum(wt/40,1)*(phy.astype(np.float32)/255)
  gain=np.array(cor['gain'],np.float32);bias=np.array(cor['bias'],np.float32)
  for yy in range(0,bh,256):
   end=min(bh,yy+256);region=np.s_[lo[1]+yy:lo[1]+end,lo[0]:hi[0]]
   gy,gx=np.mgrid[lo[1]+yy:lo[1]+end,lo[0]:hi[0]]
   correction=cv2.remap(field,(gx*field_size[0]/W).astype(np.float32),(gy*field_size[1]/H).astype(np.float32),cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
   block=np.clip(rgb[yy:end].astype(np.float32)*gain+bias+correction,0,255);acc[region]+=block*wt[yy:end,:,None];ws[region]+=wt[yy:end]
  del rgb,phy,own,wt,block;print(group,'calibrated source',sid,flush=True)
 rgba=np.memmap(gd/'root_rgba.tmp',dtype=np.uint8,mode='w+',shape=(H,W,4));rgba[:]=0
 for yy in range(0,H,256):
  end=min(H,yy+256);wt=np.asarray(ws[yy:end]);ok=wt>1e-5;block=np.asarray(acc[yy:end]).copy();block[ok]/=wt[ok,None]
  rgba[yy:end,:,:3]=np.clip(np.rint(block),0,255).astype(np.uint8);rgba[yy:end,:,3]=ok.astype(np.uint8)*255
 dest=out/f'{group}_原生透明保边_接缝校正.png';Image.fromarray(rgba).save(dest,compress_level=2)
 with Image.open(dest) as im:im.thumbnail((1600,1600));im.save(gd/'calibrated_export_preview.png')
 r.update(output_file=str(dest),output_bytes=dest.stat().st_size,output_sha256=hashlib.file_digest(dest.open('rb'),'sha256').hexdigest(),native_source_rgb_warps_each=1,photometric_feather_native_px=40,low_frequency_overlap_blend={'field_size':field_size,'gaussian_sigma_analysis':8,'blend_width_analysis':50,'method':'Low-frequency overlap luminance/chroma blend; high-frequency detail retains one native warp. Source-only regions keep their source appearance.'},status='photometric_export_completed_pending_visual_review')
 (gd/'photometric_geometry.json').write_text(json.dumps(r,ensure_ascii=False,indent=2),encoding='utf-8')
 (out/'处理记录_接缝校正.json').write_text(json.dumps(r,ensure_ascii=False,indent=2),encoding='utf-8')
 del block,wt
 for mm in [acc,ws,rgba]:mm.flush();mm._mmap.close()
 del acc,ws,rgba,mm
 for name in ['root_accumulator.tmp','root_weights.tmp','root_rgba.tmp']:(gd/name).unlink()
 return r
def main():
 p=argparse.ArgumentParser();p.add_argument('--groups',required=True);p.add_argument('--calibration-only',action='store_true');args=p.parse_args()
 for group in args.groups.split(','):
  path=n.HERE/group/'geometry.json';r=json.loads(path.read_text(encoding='utf-8'))
  if args.calibration_only:
   photo,_,_=calibrate(r);(n.HERE/group/'photometric_analysis.json').write_text(json.dumps(photo,indent=2),encoding='utf-8');print(group,photo,flush=True)
  else:export(r)
if __name__=='__main__':main()
