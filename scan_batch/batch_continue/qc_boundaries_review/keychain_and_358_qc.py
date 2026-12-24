from pathlib import Path
from PIL import Image,ImageDraw
import sys,json,math
sys.path.insert(0,str(Path(__file__).parents[2]/'vendor'))
import cv2
import numpy as np

HERE=Path(__file__).parent
DB=HERE.parent/'qc_boundaries.json'
ROOT=Path('D:/扫描件')

def ellipse(box,n=100):
 x0,y0,x1,y1=box;cx=(x0+x1)/2;cy=(y0+y1)/2
 return [[cx+(x1-x0)/2*math.cos(i*2*math.pi/n),cy+(y1-y0)/2*math.sin(i*2*math.pi/n)] for i in range(n)]

spec={
252:{'roi':(1500,2080,3800,4440),'size':(1462,1500),'angle':39.5,
'parts':[
[(201,551),(697,382),(1095,728),(998,1245),(500,1417),(104,1070)],
ellipse((849,339,1043,524)),
[(875,552),(945,498),(955,510),(899,567)],
[(950,379),(1008,350),(1043,373),(1007,414),(965,433),(944,404)],
[(1040,366),(1053,352),(1065,310),(1061,276),(1064,236),(1073,194),(1090,159),(1115,136),(1143,117),(1176,107),(1208,108),(1238,119),(1261,136),(1276,158),(1286,183),(1285,205),(1272,232),(1265,244),(1294,251),(1320,268),(1341,294),(1354,324),(1361,352),(1356,378),(1343,405),(1323,423),(1301,435),(1270,445),(1235,444),(1230,435),(1248,428),(1270,424),(1258,422),(1090,381),(1074,380),(1068,372),(1045,383),(1029,380),(1020,366)],
[(1034,262),(1065,267),(1069,300),(1051,296)]
],
'holes':[
[(879,474),(867,446),(868,418),(881,390),(904,370),(932,358),(956,358),(951,376),(938,389),(946,407),(955,428),(969,431),(978,421),(985,428),(996,438),(1011,443),(1019,439),(1017,467),(1002,489),(979,502),(951,508),(932,500),(916,511)],
[(1103,350),(1100,329),(1102,288),(1100,252),(1108,211),(1124,181),(1144,157),(1175,135),(1202,131),(1231,139),(1257,158),(1268,179),(1270,201),(1260,223),(1248,229),(1226,216),(1209,215),(1195,225),(1195,240),(1209,254),(1226,264),(1245,270),(1237,279),(1228,276),(1226,291),(1235,305),(1254,310),(1273,302),(1276,284),(1293,278),(1311,292),(1327,315),(1334,341),(1330,369),(1318,391),(1296,407),(1273,415),(1103,370)]
]},
253:{'roi':(1580,2250,3920,4280),'size':(1500,1301),'angle':90,
'parts':[
[(107,368),(570,110),(1022,381),(1018,890),(557,1173),(100,902)],
ellipse((1056,560,1242,742)),
[(1004,634),(1096,608),(1100,624),(1020,667)],
[(1124,684),(1199,681),(1203,730),(1186,745),(1197,776),(1197,806),(1165,823),(1137,807),(1144,772),(1136,753),(1124,740)],
[(1148,775),(1130,803),(1109,832),(1084,854),(1061,881),(1044,912),(1038,950),(1044,994),(1065,1037),(1093,1070),(1122,1086),(1150,1092),(1180,1085),(1206,1070),(1222,1049),(1231,1032),(1242,1038),(1260,1047),(1285,1053),(1310,1048),(1335,1037),(1357,1019),(1377,994),(1386,969),(1391,942),(1391,912),(1383,883),(1365,864),(1352,865),(1347,877),(1353,885),(1363,893),(1365,903),(1196,805),(1205,793),(1195,781),(1179,764)]
],
'holes':[
[(1080,626),(1094,602),(1114,583),(1141,578),(1167,581),(1193,593),(1211,615),(1222,641),(1223,668),(1216,684),(1200,687),(1200,676),(1174,665),(1147,668),(1132,676),(1126,692),(1134,708),(1099,705),(1082,685),(1079,663)],
[(1173,830),(1148,860),(1115,881),(1091,905),(1077,932),(1069,961),(1072,990),(1084,1020),(1107,1046),(1136,1064),(1162,1064),(1188,1055),(1204,1037),(1208,1018),(1196,1017),(1181,1019),(1171,1010),(1169,996),(1174,982),(1186,976),(1203,976),(1217,983),(1229,979),(1242,961),(1257,957),(1271,966),(1278,979),(1276,992),(1266,1000),(1251,1008),(1243,1005),(1259,1020),(1280,1027),(1304,1026),(1329,1013),(1349,993),(1365,969),(1371,941),(1372,913),(1186,817)]
]}}

entries=json.loads(DB.read_text(encoding='utf-8'))
for sid,sp in spec.items():
 mask=np.zeros((sp['size'][1],sp['size'][0]),np.uint8)
 for p in sp['parts']:cv2.fillPoly(mask,[np.rint(p).astype(np.int32)],255)
 contours,_=cv2.findContours(mask,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE)
 contour=max(contours,key=cv2.contourArea)[:,0,:]
 x0,y0,x1,y1=sp['roi'];sx=(x1-x0)/sp['size'][0];sy=(y1-y0)/sp['size'][1]
 def native(p):return [[round(x0+x*sx),round(y0+y*sy)] for x,y in p]
 e={'name':f'IMG_20260729_{sid:04d}.png','polygons_source':[native(contour)],'holes_source':[native(p) for p in sp['holes']],'angles_ccw':[sp['angle']],
 'recommended_type':'single_irregular','confidence':'medium','boundary_basis':'manual native ROI outline with original pixel coordinates; includes metal clasp and two transparent apertures',
 'notes':'按实体六角挂件、连接环及心形金属扣整件勾边，去除大片扫描床与环内背景；外轮廓来自原生ROI放大复核，细金属边缘仍需最终原生像素验收。'}
 entries=[x for x in entries if x['name']!=e['name']];entries.append(e)
 im=Image.open(ROOT/e['name']).convert('RGBA');alpha=Image.new('L',im.size);dr=ImageDraw.Draw(alpha);dr.polygon([tuple(x) for x in e['polygons_source'][0]],fill=255)
 for p in e['holes_source']:dr.polygon([tuple(x) for x in p],fill=0)
 im.putalpha(alpha);im=im.crop(im.getbbox());im.thumbnail((1200,1200));im=im.rotate(sp['angle'],expand=True,resample=Image.Resampling.BICUBIC);im.thumbnail((1200,1200))
 bg=Image.new('RGBA',im.size,(225,235,245,255));bg.alpha_composite(im);bg.convert('RGB').save(HERE/f'{sid:04d}_manual_cutout.jpg',quality=95)

sid=358;scale=7016/1800
e={'name':'IMG_20260729_0358.png','polygons_source':[[[round(x*scale),round(y*scale)] for x,y in [(276,330),(1101,684),(863,1242),(38,887)]]],
'angles_ccw':[203.2],'recommended_type':'single_rect','confidence':'high',
'boundary_basis':'manual four physical card corners from 1800-high scan preview',
'notes':'只保留实体矩形卡纸四角，完整保留印刷白色纸边，排除蓝色扫描垫及扫描床；CCW203.2度将纸边拉平并使文字人物正向。'}
entries=[x for x in entries if x['name']!=e['name']];entries.append(e)
DB.write_text(json.dumps(entries,ensure_ascii=False,indent=2),encoding='utf-8')
print('Added/updated252,253,358; entries',len(entries))
