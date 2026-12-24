from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter
import numpy as np
import json, math

BASE=Path(__file__).resolve().parents[1]
DIAG=Path(__file__).resolve().parent/'textiles'
SRC=Path('D:/扫描件')
SCALE=np.array([5104/1164,7016/1600])
FULL=[[0,0],[1163.77,0],[1163.77,1599.77],[0,1599.77]]
entries=[]

def add(n, poly=None, angle=0, status='reviewed_partial_physical_textile', note=''):
    p=next(SRC.glob('*_%04d.png'%n))
    if poly is None: poly=FULL
    native=[]
    for xy in poly:
        q=np.rint(np.asarray(xy)*SCALE).astype(int)
        native.append([int(np.clip(q[0],0,5103)),int(np.clip(q[1],0,7015))])
    entries.append(dict(name=p.name,polygons_source=[native],angle_ccw=float(angle),
        notes=note,source_size=[5104,7016],physical_boundary_reviewed=True,boundary_status=status))

def bottom(n, points, angle=180, note='', left=None, right=None):
    # Points follow only a visually verified exposed scanner/fabric boundary.
    # Original source-perimeter coverage is retained on all other sides.
    edge=np.asarray(points,dtype=float)
    poly=[[0,0],[1163.77,0]]
    if right: poly+=right
    poly+=edge[::-1].tolist()
    if left: poly+=left[::-1]
    add(n,poly,angle,note=('Partial garment scan: physical cloth, blank fabric, folds, seams and any labels preserved. '+
        'Only the visually verified scanner surroundings below the outer fabric edge are removed. '+
        'Source-clipped coverage is preserved and is not represented as a recovered full object. '+note))

# Bags: never replace the physical object with an ink-only silhouette.
add(27,angle=-90,status='uncertain_fabric_edges',note='White flexible bag fills scan; physical margins cannot be established on the source perimeter. Full coverage retained; unresolved crop. Artwork rotated upright without scaling.')
bottom(28,[[0,1495],[150,1497],[350,1501],[650,1505],[900,1507],[1163.77,1510]],angle=0.7,note='Black bag lower sealed physical edge is visible; upper and side coverage is source-clipped. The white printed character remains inside the black physical bag.')
for n in [29,30,31]:
    add(n,angle=0,status='uncertain_transparent_bag_edges',note='Translucent/white bag, rope handles and clear physical extensions visually reviewed. Some handles and object edges meet the scan perimeter. Full source retained because the transparent margin/scanner separation is unresolved; no claim of finished no-border extraction.')
add(32,angle=90,status='uncertain_transparent_bag_edges',note='Sideways translucent bag. Clear sealed/zip margin and pale backing preserved; physical outer edge cannot be reliably separated throughout. Full source retained; unresolved crop. Absolute CCW 90 degrees.')

# 0033-0046 deliberately omitted: preserve refined stitch_boundaries.json.
add(47,[[152,0],[958,0],[952,800],[949,1350],[948,1468],[745,1465],[500,1464],[300,1462],[141,1459],[146,650]],-90,note='Pink paper banner physical perimeter, including worn/curl rim; scanner white removed. Top edge is clipped by source. Absolute upright angle, unit scale.')
add(48,[[142,0],[950,0],[962,650],[974,1250],[982,1457],[760,1461],[540,1466],[310,1470],[175,1471],[159,800]],90,note='Pink paper banner physical perimeter retained, including white printed details at the paper rim; scanner white removed. Top edge is clipped by source. Absolute upright angle, unit scale.')

# Woven towels: these are whole pieces of scanned cloth, not cyan ink islands.
towels={
255:([[0,0],[1056,0],[1055,280],[1050,650],[1044,1050],[1035,1320],[1025,1435],[1018,1450],[1000,1457],[820,1463],[600,1465],[350,1470],[0,1471]],180),
256:([[0,0],[1163.77,0],[1163.77,1493],[1000,1486],[760,1480],[500,1467],[260,1458],[50,1453],[0,1450]],180),
257:([[0,0],[1046,0],[1039,400],[1032,800],[1027,1200],[1023,1315],[1010,1331],[960,1325],[880,1323],[820,1326],[780,1338],[758,1354],[741,1388],[729,1385],[729,1357],[650,1364],[500,1370],[300,1372],[0,1376]],0),
258:([[0,0],[1163.77,0],[1163.77,1442],[1030,1441],[850,1442],[700,1440],[550,1432],[350,1416],[160,1389],[0,1374]],0),
259:([[0,0],[1163.77,0],[1163.77,1497],[1000,1495],[700,1490],[400,1483],[100,1477],[15,1468],[13,1180],[0,1050]],180),
260:([[0,0],[1071,0],[1067,400],[1060,850],[1055,1250],[1053,1450],[1047,1473],[1028,1480],[800,1481],[500,1480],[220,1482],[0,1482]],180),
261:([[0,0],[1163.77,0],[1163.77,1564],[1000,1559],[800,1553],[620,1539],[470,1527],[330,1518],[282,1519],[274,1522],[262,1513],[247,1500],[200,1494],[100,1490],[10,1483],[9,1000],[0,600]],0),
262:([[0,0],[1058,0],[1055,350],[1048,800],[1041,1200],[1035,1410],[1029,1449],[1013,1457],[900,1474],[750,1490],[550,1502],[300,1511],[0,1518]],0),
}
for n,(poly,ang) in towels.items():
    add(n,poly,ang,note='Woven towel physical hem/border, white woven diamonds and blank cloth preserved. Only proven gray scanner around the outer hem removed. Loose white threads included where visible. Remaining source-perimeter sides are clipped coverage, not recovered complete edges. Flexible fabric shape is preserved; no perspective warp or stretch.')

# Clothing: use physical cloth perimeter only.
add(268,angle=180,status='source_clipped_textile',note='White garment entirely fills source coverage; full fabric and printed decorations preserved. No proven scanner surround to remove; source-clipped partial object.')
bottom(269,[[0,1552],[200,1547],[450,1546],[700,1546],[960,1544],[1080,1538],[1163.77,1527]])
bottom(270,[[0,1524],[240,1515],[500,1512],[750,1514],[850,1500],[955,1491],[1002,1480],[999,1458],[1040,1442],[1078,1448],[1163.77,1458]],right=[[1108,0],[1101,120],[1088,280],[1072,407],[1067,425],[1110,469],[1163.77,504]])
bottom(271,[[0,1572],[250,1568],[500,1564],[750,1560],[1000,1553],[1163.77,1549]])
bottom(272,[[0,1565],[250,1557],[500,1548],[750,1540],[1000,1530],[1163.77,1520]],note='Right-hand gray-looking folds remain physical white cloth and are preserved.')
bottom(273,[[0,1538],[150,1561],[290,1579],[500,1580],[750,1578],[1000,1572],[1163.77,1565]])
bottom(274,[[0,1029],[150,1028],[350,1033],[600,1042],[850,1048],[1050,1049],[1163.77,1049]])
bottom(275,[[0,1114],[180,1141],[400,1166],[650,1190],[900,1217],[1080,1233],[1163.77,1238]],angle=0)
bottom(276,[[0,1599.77],[700,1599.77],[800,1589],[855,1585],[900,1596],[945,1594],[1050,1583],[1163.77,1576]],note='All white clothing labels and the complete black neck/hem structure are preserved.')
bottom(277,[[0,1555],[250,1553],[500,1550],[750,1546],[1000,1541],[1163.77,1535]])
bottom(278,[[0,0],[1163.77,0]],note='placeholder')
entries.pop()
add(278,[[0,0],[1163.77,0],[1163.77,1552],[900,1553],[650,1551],[400,1549],[180,1547],[52,1544],[46,1390],[37,1190],[28,1090],[0,1000]],180,note='Black garment physical left and bottom outer edges reviewed; all print and black fabric preserved. Only exposed pale scanner outside those edges removed. Other sides are source-clipped.')
add(279,[[0,0],[1163.77,0],[1163.77,1527],[1000,1543],[944,1599.77],[64,1599.77],[63,1575],[66,1560],[67,1450],[64,1420],[49,1424],[30,1401],[0,1335]],90,note='Sideways black garment outer boundary including folded layers and hem retained. Only verified pale scanner corners removed. Partial source-clipped scan, absolute CCW 90 degrees.')
bottom(280,[[0,1444],[250,1452],[500,1464],[750,1471],[1000,1477],[1163.77,1482]])
bottom(281,[[0,1484],[250,1481],[500,1479],[750,1474],[1000,1470],[1163.77,1467]])
bottom(282,[[0,1599.77],[850,1599.77],[938,1598],[1000,1571],[1080,1537],[1163.77,1496]],note='Lower fabric layer retained; darker internal folded-cloth regions are not treated as scanner holes.')
bottom(283,[[0,1434],[100,1477],[220,1523],[330,1565],[440,1578],[580,1588],[700,1599.77],[1163.77,1599.77]])
bottom(284,[[0,1387],[200,1402],[400,1415],[650,1422],[900,1425],[1163.77,1427]])
bottom(285,[[0,1500],[250,1496],[500,1496],[750,1492],[950,1480],[1060,1466],[1130,1448],[1163.77,1429]])
bottom(286,[[0,1465],[250,1451],[500,1444],[750,1436],[1000,1427],[1163.77,1422]])
bottom(287,[[0,1382],[200,1388],[400,1395],[650,1397],[900,1395],[1163.77,1388]])
add(288,[[0,0],[1163.77,0],[1163.77,1599.77],[112,1599.77],[65,1563],[25,1528],[0,1500]],180,note='Black garment retained, including the white clothing tag clipped at lower right. Only proven scanner triangle at lower left removed. Remaining object outline clipped by source.')
for n in [289,290]:
    add(n,angle=180,status='source_clipped_textile',note='Black garment fills original scan. Full black fabric and artwork retained; no reliable scanner region to remove. Source-clipped partial object.')
bottom(291,[[0,1498],[250,1525],[500,1546],[750,1564],[1000,1586],[1163.77,1591]])
bottom(292,[[0,1564],[250,1550],[500,1540],[750,1528],[1000,1511],[1163.77,1506]])

assert len(entries)==41, len(entries)
for e in entries:
    for poly in e['polygons_source']:
        assert all(0<=x<5104 and 0<=y<7016 for x,y in poly)
    n=int(Path(e['name']).stem.rsplit('_',1)[1])
    im=Image.open(DIAG/('%04d_source.jpg'%n)).convert('RGB')
    poly=[tuple(np.asarray(xy)/SCALE) for xy in e['polygons_source'][0]]
    dr=ImageDraw.Draw(im);dr.line(poly+[poly[0]],fill='#e70075',width=3)
    dr.text((20,20),'%04d | %s'%(n,e['boundary_status']),fill='#e70075')
    im.save(DIAG/('%04d_physical_overlay.jpg'%n),quality=95)
(BASE/'textile_boundaries.json').write_text(json.dumps(entries,ensure_ascii=False,indent=2),encoding='utf-8')
print('Wrote',len(entries),'physical textile/bag boundaries')
