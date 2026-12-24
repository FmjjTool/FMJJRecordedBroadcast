import json,hashlib
from pathlib import Path
from collections import Counter
HERE=Path(__file__).resolve().parent
review=json.loads((HERE/'review.json').read_text(encoding='utf-8'))
fixes=json.loads((HERE/'fixes.json').read_text(encoding='utf-8'))
native=json.loads((HERE/'native_manifest.json').read_text(encoding='utf-8'))
native_map={(x['number'],x['index']):x['sheet'] for x in native}
fixed={x['name']:x for x in fixes}
clarified={
223:'原生中央竖字和兔标为正向，金色签名为竖式；保留当前方向和实体纸边。',
226:'原生四角已经有透明圆角，整体白底预览造成矩形错觉；实体印刷完整，未作额外内缩。',
227:'中央竖字及兔标方向正确；原生四角已经有透明圆角，保留实体白边。',
244:'DATE/TIME/NAME等票面印字正向，横卧人物属设计；保留当前方向和齿边。',
324:'主体“2024广州个唱”方向正确；包装折页反向属设计，中央兔形白区无法仅凭白扫描台确认是否开窗，不擅自挖洞。',
347:'手写拉丁签名方向不能可靠凭笔画推定；纸边完整，保留当前方向。',
371:'第1件半透明信封透出青扫描垫，属于材质内部背景混合；外缘已分离，不能宣称内部已经恢复真实半透明。',
376:'第2件半透明信封透出青扫描垫，属于材质内部背景混合；外缘已分离，不能宣称内部已经恢复真实半透明。'
}
for row in review:
    n=int(Path(row['name']).stem.rsplit('_',1)[1])
    fix=fixed.get(row['name'])
    if fix:
        row['status']='candidate_corrected_visual_reviewed'
        row['candidate_fix_path']=str(HERE/'fixes.json')
        row['findings']=['已按源实物轮廓复查并生成修正候选；实际查看候选预览，件数和主体完整。','; '.join(fix['notes'])]
        row['evidence_paths'].append(fix['candidate_preview'])
        if n in [238,249,250,251,318,362]:
            row['findings'].append('透明/半透明材料内部保留扫描透底；仅修真实外轮廓，本次不宣称已恢复内部真实透光率。')
    elif n in clarified:
        row['status']='native_reviewed_retained' if n not in [371,376] else 'material_transparency_limited'
        row['findings']=[clarified[n]]
    for p in row['pieces']:
        key=(n,p['index'])
        if key in native_map:
            p['native_edge_reviewed']=True
            p['native_evidence_path']=native_map[key]
            row['evidence_paths'].append(native_map[key])
        if fix:
            p['candidate_visual_reviewed']=True
            p['candidate_path']=str(HERE/f'candidate_{n:04d}_{p["index"]:02d}.png')
            p['finding']='已核对候选整体和实体轮廓；保持单位尺度，纸张/布料实体白边保留。'
        elif n in clarified:p['finding']=clarified[n]
    row['evidence_paths']=list(dict.fromkeys(row['evidence_paths']))
for fix in fixes:
    fix['visually_accepted']=True
    fix['clear_extra_orientation_required']=True
    fix['acceptance_scope']='candidate outline, content preservation, orientation and true exterior alpha; source-material transparency and subpixel fringes remain limited'
    fix.pop('stats',None)
fixes.sort(key=lambda x:x['name'])
(HERE/'fixes.json').write_text(json.dumps(fixes,ensure_ascii=False,indent=2),encoding='utf-8')
(HERE/'review.json').write_text(json.dumps(review,ensure_ascii=False,indent=2),encoding='utf-8')
manifest={'frozen':True,'sources_reviewed':len(review),'pieces_reviewed':sum(r['pieces_reviewed'] for r in review),'native_piece_reviews':len(native),'candidate_sources':len(fixes),'candidate_pieces':sum(len(f['polygons_source']) for f in fixes),'review_status_counts':dict(Counter(r['status'] for r in review)),'files':{},'remaining_limits':['238/249–251/318 的透明材料内部保留扫描透底，不能凭单次白底扫描恢复真实透光率','362_2/371_1/376_2 半透明信封内部青扫描垫混合未消除；不应当作漏裁继续挖空','源扫描已截断的布料/纸边不补造；亚像素边缘仍可能有轻微抗锯齿或扫描色污染','修复仅位于独占候选目录，正式成品由 root 集成后再验收']}
for name in ['fixes.json','review.json']:
    manifest['files'][name]=hashlib.sha256((HERE/name).read_bytes()).hexdigest()
(HERE/'FROZEN.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(manifest,ensure_ascii=False))
