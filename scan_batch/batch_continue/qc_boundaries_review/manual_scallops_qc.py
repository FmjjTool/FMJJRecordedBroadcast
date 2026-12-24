import json,math
from pathlib import Path
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
def left_wave(y0,y1,x0,slope,centers,r=12):
    p=[]
    for y in range(y0,y1+1,2):
        delta=min(abs(y-c) for c in centers)
        depth=math.sqrt(max(0,r*r-delta*delta)) if delta<r else 0
        p.append([round(x0+slope*(y-y0)+depth,2),y])
    return p
def top_wave(x0,x1,y0,slope,centers,r=11):
    p=[]
    for x in range(x0,x1+1,2):
        delta=min(abs(x-c) for c in centers)
        depth=math.sqrt(max(0,r*r-delta*delta)) if delta<r else 0
        p.append([x,round(y0+slope*(x-x0)+depth,2)])
    return p
p244=[]
for outer,wave in [
    ([[270,149],[891,176],[902,181],[906,192],[893,485],[889,494],[880,501],[347,479],[337,476],[330,473],[323,477],[259,473],[250,469],[246,460]],left_wave(162,460,258,-.035,[176,214,252,290,328,366,405,444])),
    ([[263,530],[878,550],[890,556],[893,567],[883,858],[880,868],[872,873],[342,855],[331,851],[324,848],[316,853],[253,851],[243,847],[240,839]],left_wave(543,839,250,-.031,[555,594,632,670,709,747,785,824])),
    ([[267,907],[885,930],[897,935],[900,947],[890,1239],[887,1250],[878,1257],[342,1236],[333,1233],[327,1229],[319,1234],[253,1231],[245,1227],[242,1219]],left_wave(922,1219,253,-.034,[936,974,1012,1050,1088,1126,1165,1203]))]:
    p244.append(outer+list(reversed(wave)))
p246=[]
for left,right,y0,slope,centers,tail in [
    (176,472,143,.007,[194,232,269,306,343,380,417,454],[[480,149],[482,158],[480,210],[475,220],[480,230],[478,770],[474,779],[466,784],[175,782],[166,779],[162,771],[166,237],[173,222],[167,211],[167,155],[170,146]]),
    (570,866,131,-.014,[587,625,663,700,738,776,814,852],[[873,130],[876,138],[877,202],[872,216],[879,230],[884,754],[881,765],[873,770],[582,773],[574,769],[570,761],[563,231],[566,218],[562,204],[561,142],[564,134]]),
    (182,478,835,-.011,[200,237,275,313,351,388,426,464],[[484,835],[487,844],[487,907],[481,921],[488,936],[493,1455],[489,1466],[481,1472],[191,1473],[182,1470],[178,1462],[174,937],[181,922],[174,909],[172,849],[176,840]]),
    (589,887,825,-.012,[607,645,684,722,760,798,836,874],[[894,823],[897,832],[897,897],[891,910],[898,924],[908,1447],[904,1458],[895,1464],[605,1466],[597,1463],[593,1455],[582,935],[589,920],[582,906],[580,838],[583,830]])]:
    p246.append(top_wave(left,right,y0,slope,centers)+tail)
target=HERE.parent/'qc_boundaries.json'
data=json.loads(target.read_text(encoding='utf-8'))
data=[x for x in data if int(Path(x['name']).stem.rsplit('_',1)[1]) not in (244,246)]
for n,polys in [(244,p244),(246,p246)]:
    image=Image.open(HERE/f'{n:04d}_source.jpg').convert('RGB');d=ImageDraw.Draw(image)
    for p in polys:d.line([tuple(x) for x in p]+[tuple(p[0])],fill=(255,0,0),width=2)
    image.save(HERE/f'{n:04d}_manual_boundary.jpg',quality=94)
    source=Image.open(Path('D:/扫描件')/f'IMG_20260729_{n:04d}.png')
    w,h=source.size
    native=[[[round(x*w/image.width),round(y*h/image.height)] for x,y in p] for p in polys]
    data.append({'name':f'IMG_20260729_{n:04d}.png','polygons_source':native,'expected_physical_count':len(polys),'notes':'人工按实物整体外缘与半圆票齿定点，保留边缘白色花纹，不按彩色印花裁切。预览上的曲线在原生分辨率需继续核边，允许细小边缘误差；此轮优先纠正漏件/假件与明显背景。','confidence':'medium','recommended_type':'multi_objects','boundary_basis':'manual 1600-high source silhouette review; straight paper edges plus semicircular scallop vertices, not color segmentation'})
target.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
print('updated',len(data),'entries; added 0244 0246')
