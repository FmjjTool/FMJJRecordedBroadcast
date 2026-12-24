import json
from pathlib import Path
from PIL import Image, ImageDraw
HERE=Path(__file__).resolve().parent
DEST=Path('D:/扫描件处理_全量_20261222/01_逐张处理')
manifest=json.loads((HERE/'sheet_manifest.json').read_text(encoding='utf-8'))
index=json.loads((HERE/'records_index.json').read_text(encoding='utf-8'))
suspects={223:'第一件签名/标识方向需原生辨读',225:'两件人物倒置，需旋转180度',226:'圆角外矩形扫描底需原生复核',227:'圆角外矩形灰底及方向需原生复核',238:'异形透明尺内部底色需精修，矩形小卡总体完整',243:'御守绳间残灰需精修',244:'第一件方向需辨读；齿边完整',249:'透明包装周边厚灰边需区分实体和扫描底',250:'两件透明包装周边厚灰边需区分实体和扫描底',251:'透明包装周边厚灰边需区分实体和扫描底',254:'圆角卡外扫描灰边需精修',264:'圆角卡矩形扫描白底/阴影需精修',297:'顶部细青边需原生核查',318:'第一件圆角透明卡边需原生核查',319:'第一件书签圆角/吊孔边残底需原生核查',324:'中央兔形可能为实体白印刷或通孔，需原生核查；展开盒上下折页文字方向不同属设计',325:'上沿细青边需原生核查',326:'上沿细青边需原生核查',331:'下沿细青边需原生核查',332:'四周细青边需原生核查',339:'两件圆角卡边扫描底需原生核查',340:'第2件酒店卡圆角扫描底需原生核查',347:'两张手写拉丁签名卡方向不能仅据笔画推定，纸边保留',349:'两件邮卡四边细青边需原生核查',350:'下沿细青/黑条需原生核查',355:'两件邮卡细青边需原生核查',357:'两件卡片细青边需原生核查',360:'两件卡片细青边需原生核查',362:'第1件照片细青边需原生核查；第2件透明信封内青色为扫描透底需说明',369:'第2件照片左侧明显整条青色扫描底残留',370:'卡片白边为实体，圆角/细青边需原生核查',371:'第1件透明信封内青色为扫描透底需说明',373:'两卡左侧细青线需原生核查',376:'第2件透明信封内青色为扫描透底需说明',377:'两卡四周细青线需原生核查',378:'第2件下沿细青线需原生核查',380:'第1件上沿细青线需原生核查'}
textiles=set(range(255,263))|set(range(268,293))
source_clip={221,255,256,257,258,259,260,261,262,265}|textiles
review=[]
for row in index:
    name=row['name']; n=int(Path(name).stem.rsplit('_',1)[1]); folder=DEST/Path(name).stem
    record=json.loads((folder/'处理记录.json').read_text(encoding='utf-8-sig'))
    sheet=next(s['sheet'] for s in manifest if name in s['names'])
    findings=[]
    if n in suspects: findings.append(suspects[n])
    elif n in textiles: findings.append('逐件目视源与输出：保留布料实体白边、缝线和褶皱；印刷被源扫描截断处不补造。未见新增大块漏裁或漏件。')
    elif n in range(234,238): findings.append('两张完整贴纸底纸属实物，保留整张白底；各印花自身朝向不同，未因局部印花改整纸方向。')
    else: findings.append('已实际目视全部分件与源图对照；件数及可见实体轮廓对应，未见明显漏件、大块残底或误裁。')
    if n in source_clip and n not in textiles: findings.append('源扫描存在边缘截断，输出保留源中可见部分，不以裁切补造缺失内容。')
    pieces=[{'index':p['index'],'path':p['path'],'overview_visual_reviewed':True,'native_edge_reviewed':False,'finding':suspects.get(n,'与源图逐件目视对应；边缘细节以整体和可见轮廓复核为准。')} for p in record['pieces']]
    review.append({'name':name,'pieces_reviewed':len(pieces),'status':'needs_native_review' if n in suspects else ('source_clipped_reviewed' if n in source_clip else 'overview_reviewed_no_major_issue'),'findings':findings,'evidence_paths':[sheet,str(folder/'源图与处理对照.jpg')],'pieces':pieces})
(HERE/'review.json').write_text(json.dumps(review,ensure_ascii=False,indent=2),encoding='utf-8')
cases={223:[1],225:[1,2],226:[1],227:[1],238:[1],243:[1],244:[1],249:[1],250:[1,2],251:[1],254:[1],264:[1],297:[1],318:[1],319:[1],324:[1],325:[1],326:[1],331:[1],332:[1],339:[1,2],340:[2],347:[1,2],349:[1,2],350:[1,2],355:[1,2],357:[1,2],360:[1,2],362:[1],369:[1,2],370:[1,2],373:[1,2],377:[1,2],378:[2],380:[1]}
native_manifest=[]
for n,indices in cases.items():
    folder=DEST/f'IMG_20260729_{n:04d}'
    rec=json.loads((folder/'处理记录.json').read_text(encoding='utf-8-sig'))
    for idx in indices:
        piece=rec['pieces'][idx-1]
        im=Image.open(piece['path']).convert('RGBA'); w,h=im.size
        canvas=Image.new('RGB',(1440,1120),(165,165,165)); draw=ImageDraw.Draw(canvas)
        draw.text((12,10),f'{n:04d} piece {idx} / {w}x{h} / corners and edge midpoints at native pixels',fill='black')
        thumb=im.copy(); thumb.thumbnail((660,1040),Image.Resampling.LANCZOS)
        back=Image.new('RGB',thumb.size,(110,110,110)); back.paste(thumb,mask=thumb.getchannel('A')); canvas.paste(back,(10,60))
        points=[('TL',0,0),('TM',(w-220)//2,0),('TR',w-220,0),('LM',0,(h-220)//2),('RM',w-220,(h-220)//2),('BL',0,h-220),('BM',(w-220)//2,h-220),('BR',w-220,h-220)]
        for j,(label,x,y) in enumerate(points):
            x=max(0,x);y=max(0,y);crop=im.crop((x,y,min(w,x+220),min(h,y+220)))
            tile=Image.new('RGB',crop.size,(80,80,80));tile.paste(crop,mask=crop.getchannel('A'))
            xx=720+(j%3)*238;yy=65+(j//3)*343
            canvas.paste(tile,(xx,yy));draw.text((xx,yy-20),f'{label} ({x},{y})',fill='black')
        out=HERE/f'native_{n:04d}_{idx:02d}.jpg';canvas.save(out,quality=95)
        native_manifest.append({'number':n,'index':idx,'sheet':str(out),'path':piece['path']})
(HERE/'native_manifest.json').write_text(json.dumps(native_manifest,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({'sources':len(review),'pieces':sum(x['pieces_reviewed'] for x in review),'native_cases':len(native_manifest)},ensure_ascii=False))
