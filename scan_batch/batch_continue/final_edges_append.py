"""Append six material outlines; keep the previous ten reviewed entries unchanged."""
from pathlib import Path
import json,sys,hashlib
import numpy as np
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
import batch_pipeline as pipe
cv2=pipe.cv2
Image.MAX_IMAGE_PIXELS=None
OUT=HERE/'final_edge_diagnostics'

def contour_mask(a,n):
    rgb=a.astype(np.int16);r,g,b=rgb.transpose(2,0,1)
    if n in (52,53,54):
        mask=((b-g>7)&((r-g>3)|(b-r>10))).astype(np.uint8)
        keep=np.zeros_like(mask);keep[100:6900,700:3800]=1;mask*=keep
    else:
        mask=((r-g>24)&(r-b>23)).astype(np.uint8)
    mask=cv2.morphologyEx(mask,cv2.MORPH_CLOSE,np.ones((13,13),np.uint8))
    if n in (52,53,54):
        # Light hair and green print can meet the material edge. Keep their
        # full physical outline instead of treating open print areas as holes.
        physical={
            52:[[222,211],[262,134],[307,119],[351,107],[403,99],[454,99],[506,103],[556,115],[604,134],[645,155],[658,205],[674,285],[688,367],[697,450],[704,551],[704,638],[699,738],[689,847],[678,969],[663,1093],[645,1174],[619,1277],[561,1280],[485,1282],[402,1281],[320,1281],[239,1279],[234,1124],[229,965],[222,803],[218,637],[218,474],[220,311]],
            53:[[225,269],[243,209],[264,147],[281,117],[310,95],[357,81],[407,69],[454,65],[509,66],[562,74],[609,87],[657,109],[678,151],[695,180],[694,276],[688,390],[682,503],[675,622],[666,745],[656,871],[645,998],[632,1123],[618,1254],[541,1252],[464,1249],[391,1245],[317,1239],[245,1231],[228,1146],[216,1058],[208,957],[201,853],[197,745],[196,635],[199,520],[207,403]],
            54:[[218,537],[239,475],[260,407],[281,343],[309,307],[339,272],[371,257],[406,231],[443,211],[483,193],[501,204],[521,205],[550,240],[584,281],[619,316],[638,365],[653,406],[668,444],[670,580],[670,721],[672,863],[674,1008],[678,1154],[681,1308],[602,1313],[523,1318],[443,1324],[363,1327],[249,1331],[240,1233],[232,1126],[224,1008],[219,887],[215,772],[215,653]]
        }[n]
        pp=np.array(physical,dtype=float)*np.array([a.shape[1]/1018,a.shape[0]/1399])
        # These reviewed material envelopes are the physical edge reference.
        return pp
    if n==143:
        # The pale character reaches the clipped left boundary. Bridge its
        # open color contour through the retained physical bag interior.
        mask[round(a.shape[0]*.04):round(a.shape[0]*.96),:round(a.shape[1]*.50)]=1
    if n==144:
        # Same protection at the right scanner cutoff, retaining the bag print.
        mask[round(a.shape[0]*.055):round(a.shape[0]*.96),round(a.shape[1]*.40):]=1
    cs,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
    c=max(cs,key=cv2.contourArea)
    return cv2.approxPolyDP(c,.65,True).reshape(-1,2).astype(float)

def white_banner_poly(size):
    # Source extends beyond the scanner at the top/left. The bell also meets
    # the source top border; tracing the actual perimeter retains both.
    points=[[0,0],[955,0],[956,8],[954,18],[950,27],[941,33],[932,32],[925,28],[922,20],[915,20],[913,61],[914,267],[912,684],[915,1160],[917,1368],[790,1374],[530,1376],[258,1375],[0,1369]]
    return np.array(points,dtype=float)*np.array([size[0]/1018,size[1]/1399])

def main():
    path=HERE/'final_edges.json';rows=json.loads(path.read_text(encoding='utf-8'))
    immutable={x['name']:hashlib.sha256(json.dumps(x,ensure_ascii=False,sort_keys=True).encode()).hexdigest() for x in rows if int(x['name'].split('_')[-1].split('.')[0]) not in (52,53,54,143,144,201)}
    rows=[x for x in rows if int(x['name'].split('_')[-1].split('.')[0]) not in (52,53,54,143,144,201)]
    angles={52:179.7,53:183.6,54:176.95,143:269.6,144:271.0,201:90.0}
    for n in (52,53,54,143,144,201):
        with Image.open(pipe.SOURCE/f'IMG_20260729_{n:04d}.png') as opened:im=opened.convert('RGB')
        poly=white_banner_poly(im.size) if n==201 else contour_mask(np.asarray(im),n)
        poly[:,0]=np.clip(poly[:,0],0,im.width-1);poly[:,1]=np.clip(poly[:,1],0,im.height-1)
        if n in (52,53,54):
            notes=['保留整件粉色布体外轮廓、浅色印花与缝线，周围纸张去除。','柔性褶皱及折叠按原扫描保留，不按印花裁，不展开补画，不强行拼接。']
            status='reviewed_whole_textile_outline'
        elif n in (143,144):
            notes=['依完整红色袋体实物外缘透明抠图，保留印花、缝边及扫描中可见袋带。','源扫描在左侧截断（143）或左右袋带/右侧截断（144），不补画缺失部位，不强行拼接。']
            status='reviewed_partial_textile_with_straps'
        else:
            notes=['保留整片白色布幅、白色横杆套及右上方金色铃铛，未按文字或人物印花内缩。','顶部和左侧源扫描截断；铃铛连接区在扫描边缘，保守保留可见附件，不补画、不强拼。']
            status='reviewed_partial_white_textile_with_bell'
        row={'name':f'IMG_20260729_{n:04d}.png','polygons_source':[poly.tolist()],'angle_ccw':angles[n],'notes':notes,'boundary_status':status,'angle_convention':'absolute_ccw_total_including_upright_orientation'}
        rows.append(row)
        analysis=im.copy();analysis.thumbnail((1018,1399),Image.Resampling.LANCZOS);sf=np.array([analysis.width/im.width,analysis.height/im.height])
        rgba,_=pipe.render(analysis,poly*sf,angles[n],1.0);pipe.flatten(rgba,(1500,1500)).save(OUT/f'{n:04d}_candidate.jpg',quality=94)
        d=ImageDraw.Draw(analysis);d.line([tuple(q) for q in poly*sf]+[tuple(poly[0]*sf)],fill=(0,255,0),width=2);analysis.save(OUT/f'{n:04d}_outline.jpg',quality=94)
        print(n,len(poly),flush=True)
        im.close()
    assert all(hashlib.sha256(json.dumps(next(r for r in rows if r['name']==name),ensure_ascii=False,sort_keys=True).encode()).hexdigest()==h for name,h in immutable.items())
    path.write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
    print('rows',len(rows),'sha256',hashlib.sha256(path.read_bytes()).hexdigest())

if __name__=='__main__':main()
