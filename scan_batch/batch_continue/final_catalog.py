from __future__ import annotations
import argparse,csv,hashlib,html,json,os,struct,zlib
from pathlib import Path
from PIL import Image
Image.MAX_IMAGE_PIXELS=400_000_000
HERE=Path(__file__).resolve().parent
DEST=Path('D:/扫描件处理_全量_20261222')
SOURCE=Path('D:/扫描件')
def read(p):return json.loads(p.read_text(encoding='utf-8-sig'))
def rel(p):return Path(p).relative_to(DEST).as_posix()
def esc(v):return html.escape(str(v),quote=True)
def put_json(p,v):p.write_text(json.dumps(v,ensure_ascii=False,indent=2),encoding='utf-8')
def filehash(p):
 with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def phys_chunk(p):
 with p.open('rb') as f:
  if f.read(8)!=b'\x89PNG\r\n\x1a\n':raise ValueError(p)
  while True:
   h=f.read(8)
   if not h:break
   n,kind=struct.unpack('>I4s',h);data=f.read(n);f.read(4)
   if kind==b'pHYs':return data
   if kind in (b'IDAT',b'IEND'):break
 return None
def ensure_phys(p,data):
 if not data or phys_chunk(p)==data:return False
 temp=p.with_name(p.name+'.dpi.tmp')
 with p.open('rb') as src,temp.open('wb') as dst:
  dst.write(src.read(8));inserted=False
  while True:
   h=src.read(8)
   if not h:break
   n,kind=struct.unpack('>I4s',h)
   if not inserted and kind==b'IDAT':
    dst.write(struct.pack('>I',len(data))+b'pHYs'+data+struct.pack('>I',zlib.crc32(b'pHYs'+data)&0xffffffff));inserted=True
   if kind==b'pHYs':src.seek(n+4,1);continue
   dst.write(h);remaining=n+4
   while remaining:
    block=src.read(min(4*1024*1024,remaining));dst.write(block);remaining-=len(block)
 os.replace(temp,p);return True
def metadata():
 count=0;all_files=[]
 for gd in sorted((DEST/'02_互补海报合并').iterdir()):
  paths=list(gd.glob('处理记录*.json'))
  if not paths:continue
  basis=read(paths[0]);sources=basis.get('sources',[])
  if not sources:continue
  chunk=phys_chunk(SOURCE/sources[0]['name'])
  for p in gd.glob('*原生透明保边*.png'):
   changed=ensure_phys(p,chunk);count+=int(changed)
   all_files.append({'path':str(p),'sha256':filehash(p),'bytes':p.stat().st_size,'dpi_source':sources[0]['name']})
  for record in gd.glob('处理记录*.json'):
   r=read(record);sources=r.get('sources',[])
   if not sources:continue
   chunk=phys_chunk(SOURCE/sources[0]['name'])
   candidates=[Path(r['output_file'])] if r.get('output_file') else []
   for p in candidates:
    if p.exists():
     r['output_sha256']=filehash(p);r['output_bytes']=p.stat().st_size;r['dpi_metadata_preserved_from']=sources[0]['name']
   put_json(record,r)
 put_json(DEST/'合并图原像素密度校验.json',all_files)
 print('DPI metadata repaired',count,flush=True)
def verify():
 import batch_pipeline as b
 import numpy as np
 inventory=read(HERE.parent/'inventory.json');classes=b.records();issues=[];checked=[]
 for k,row in enumerate(inventory,1):
  p=SOURCE/row['name'];r=read(DEST/'01_逐张处理'/p.stem/'处理记录.json')
  h=filehash(p);problems=[]
  if h!=row['sha256'] or r['sha256']!=h:problems.append('source_hash_changed')
  if r.get('preview_only'):problems.append('preview_used_as_native_output')
  if r['boundary_fingerprint']!=b.boundary_fingerprint(p.name,classes[p.name]):problems.append('stale_boundary_fingerprint')
  for piece in r['pieces']:
   q=Path(piece['path'])
   try:
    with Image.open(q) as im:
     if im.mode!='RGBA' or list(im.size)!=piece['size']:problems.append('mode_or_size:'+q.name)
     im.load()
     if im.getchannel('A').getbbox() is None:problems.append('empty_alpha:'+q.name)
    if phys_chunk(q)!=phys_chunk(p):problems.append('dpi_metadata_mismatch:'+q.name)
   except Exception as e:problems.append('decode:'+q.name+':'+str(e))
   if not piece['unit_scale']:problems.append('non_unit_scale:'+q.name)
   matrix=np.asarray(piece['source_to_output'],dtype=float)[:2,:2]
   if not np.allclose(np.linalg.svd(matrix,compute_uv=False),[1,1],atol=1e-7) or not np.isclose(np.linalg.det(matrix),1,atol=1e-7):problems.append('matrix_not_unit_rotation:'+q.name)
  checked.append({'name':p.name,'source_sha256':h,'source_unchanged':h==row['sha256'],'pieces':len(r['pieces']),'problems':problems})
  if problems:issues.append(checked[-1])
  if k%30==0:print('Verified',k,'of',len(inventory),flush=True)
 merge_checks=[]
 for record in sorted((DEST/'02_互补海报合并').glob('*/处理记录*.json')):
  r=read(record);q=Path(r.get('output_file',''));problems=[]
  if not q.is_file():problems.append('missing_output')
  else:
   try:
    with Image.open(q) as im:
     if im.mode!='RGBA' or list(im.size)!=r['output_size']:problems.append('mode_or_size')
     im.load()
    if phys_chunk(q)!=phys_chunk(SOURCE/r['sources'][0]['name']):problems.append('dpi_metadata_mismatch')
    if filehash(q)!=r.get('output_sha256'):problems.append('output_hash_mismatch')
   except Exception as e:problems.append('decode:'+str(e))
   for source in r['sources']:
    matrix=np.asarray(source['source_to_output'],dtype=float)[:2,:2]
    if not np.allclose(np.linalg.svd(matrix,compute_uv=False),[1,1],atol=1e-7):problems.append('source_matrix_not_unit_scale:'+source['name'])
  merge_checks.append({'record':str(record),'output':str(q),'problems':problems})
  if problems:issues.append(merge_checks[-1])
 merge_files=[];metadata_by_path={str(Path(r['path']).resolve()):r for r in read(DEST/'合并图原像素密度校验.json')}
 decoded={str(Path(r['output']).resolve()) for r in merge_checks}
 for q in sorted((DEST/'02_互补海报合并').glob('*/*原生透明保边*.png')):
  problems=[];meta=metadata_by_path.get(str(q.resolve()))
  try:
   if str(q.resolve()) not in decoded:
    with Image.open(q) as im:im.load()
   if not meta or filehash(q)!=meta['sha256']:problems.append('metadata_manifest_hash_mismatch')
   if meta and phys_chunk(q)!=phys_chunk(SOURCE/meta['dpi_source']):problems.append('dpi_metadata_mismatch')
  except Exception as e:problems.append('decode:'+str(e))
  merge_files.append({'file':str(q),'problems':problems})
  if problems:issues.append(merge_files[-1])
 kept_checks=[]
 for row in read(DEST/'03_已认可结果与239修订/保留与修订清单.json'):
  q=Path(row['path']);problems=[]
  if not q.is_file() or filehash(q)!=row['sha256']:problems.append('preserved_hash_mismatch')
  else:
   with Image.open(q) as im:im.load()
  kept_checks.append({'file':str(q),'problems':problems})
  if problems:issues.append(kept_checks[-1])
 put_json(DEST/'校验结果.json',{'checked_sources':len(checked),'checked_pieces':sum(r['pieces'] for r in checked),'checked_merge_records':len(merge_checks),'checked_merge_files':len(merge_files),'checked_preserved_files':len(kept_checks),'decode_method':'Pillow load: complete pixel decode, not header-only verification','unit_scale_check':'singular values 1,1; no resize/stretch/perspective','issues':issues,'records':checked,'merges':merge_checks,'merge_files':merge_files,'preserved':kept_checks})
 print('Verification issues',len(issues),flush=True)
 if issues:raise SystemExit(1)
def quality_status(r,manual,groups):
 n=int(Path(r['name']).stem.rsplit('_',1)[-1]);unresolved=[];limitations=[]
 boundary=manual.get('boundary_status','')
 uncertain={
  'uncertain_transparent_edges':'透明文件夹边缘与衬纸重叠，部分外缘仍需精抠',
  'uncertain_transparent_bag_edges':'透明袋封边/提绳与扫描背景难以完全区分，已保留可见覆盖',
  'uncertain_fabric_edges':'白色柔性袋实物边界不清，保留完整覆盖，仍待裁净',
  'uncertain_textile_and_hardware':'布面、横杆和铃铛已保留，局部外缘仍需精修',
 }
 if boundary.startswith('uncertain'):unresolved.append(uncertain.get(boundary,'实物边界仍有不确定部分，保守保留'))
 if boundary=='reviewed_board_wire_tips_need_refinement':unresolved.append('笔记本外围扫描台已去除；线圈虚焦末端与灰影交界仍待像素级精修')
 if not manual and r['background'] in ('whole_textile','whole_print'):unresolved.append('尚未可靠分离完整实物外缘，保留原扫描覆盖')
 expected=r['classification'].get('object_count_hint',r['classification'].get('object_count_expected',1))
 if isinstance(expected,int) and len(r['pieces'])!=expected:unresolved.append('物件数需复核：提示%d，输出%d'%(expected,len(r['pieces'])))
 if boundary=='reviewed_transparent_folder_limited':limitations.append('透明文件夹与白色衬纸重叠，外轮廓沿可见实体边界保守保留')
 if boundary=='reviewed_white_bag_full_coverage_limited':limitations.append('白色柔性袋覆盖整幅扫描、源边无扫描台余量，保留完整覆盖')
 if boundary=='reviewed_transparent_bag_full_coverage_limited':limitations.append('透明袋薄膜/封边/挂绳延伸至源图边界，保留全幅覆盖')
 if boundary=='reviewed_board_wire_tips_native_limited':limitations.append('线圈双线臂按金属亮边逐臂保留，末端虚焦属源扫描景深')
 if n==238:limitations.append('透明异形尺外轮廓与印刷件保留完整；透明材质内部保留扫描底色')
 # 2026-12-24: 57/58/64/65, 319/340, 157-160, 243, 249-251 were re-outlined against
 # native pixels in audit v2 and are no longer listed as unresolved; keep material notes.
 if n in (57,58,64,65):limitations.append('金属外沿已按原生像素重定边界，保留金属反光边')
 if n in (319,340):limitations.append('印刷白色实体边框保留，外围青色扫描底已清除')
 if n in (157,158,159,160):limitations.append('半透明袋面、透明封边与圆扣按原生边界保留')
 if n==243:limitations.append('珠绳及绳间已按原生边界清理并保留绳珠')
 if n in (249,250,251):limitations.append('亚克力外缘已去除外侧投影；内部白色开口保留待材质确认')
 notes=manual.get('notes','');notes=' '.join(notes) if isinstance(notes,list) else notes
 if 'partial' in boundary or 'clipped' in boundary or 'clipped' in notes.lower() or '截断' in notes:limitations.append('源扫描有截断；仅保留原图可见实物，不补造缺失部分')
 if r['classification']['primary_type']=='textile':limitations.append('保留实体布面、折痕与局部变形')
 if n in (81,82,242,243):limitations.append('保留绳珠、挂绳和绳孔；源边虚焦或截断的绳头按可见范围处理')
 if groups:limitations.append('有互补合并版本，见下方链接')
 return unresolved,limitations
def catalog():
 import batch_pipeline as b
 records=[read(p) for p in sorted((DEST/'01_逐张处理').glob('*/处理记录.json'))]
 merges=[];source_groups={}
 for gd in sorted((DEST/'02_互补海报合并').iterdir()):
  record=gd/'处理记录_接缝校正.json'
  if not record.exists():continue
  r=read(record);p=Path(r.get('output_file',''))
  if not p.is_file():continue
  preview=HERE/'stitch'/gd.name/'calibrated_export_preview.png';rebuild_preview=HERE/'audit_v2'/'merge_candidates'/gd.name/'合并预览.png';target=gd/'合并预览.png'
  if rebuild_preview.exists():target.write_bytes(rebuild_preview.read_bytes())
  elif preview.exists():target.write_bytes(preview.read_bytes())
  limitation='接缝校色后仍保留细节折痕、少量接缝或细灰边'
  if gd.name in ('0145_0147','0148_0150'):limitation+='；扫描覆盖不齐，外缘有台阶/缺角，未强裁成矩形'
  merges.append({'group':gd.name,'file':rel(p),'preview':rel(target),'size':r['output_size'],'sources':[x['name'] for x in r['sources']],'limitations':limitation})
  for s in r['sources']:source_groups.setdefault(s['name'],[]).append(gd.name)
 cards=[];rows=[];pending=[];limited=[]
 for r in records:
  n=int(Path(r['name']).stem.rsplit('_',1)[-1]);manual=b.manual_entry(r['name']);typ=r['classification']['primary_type']
  groups=source_groups.get(r['name'],[])
  unresolved,limitations=quality_status(r,manual,groups)
  status='待精修' if unresolved else '已处理'
  if unresolved:pending.append({'file':r['name'],'reasons':unresolved})
  if limitations:limited.append({'file':r['name'],'notes':limitations})
  links=' '.join('<a href="'+esc(rel(p['path']))+'">第'+str(p['index'])+'件 PNG</a>' for p in r['pieces'])
  compare=rel(DEST/'01_逐张处理'/Path(r['name']).stem/'源图与处理对照.jpg')
  detail='；'.join(unresolved+limitations) or '原像素密度；透明空角；保留实体白色底面'
  group_links=' '.join('<a href="#merge-'+g+'">合并 '+g+'</a>' for g in groups)
  cards.append('<article data-pending="'+str(bool(unresolved)).lower()+'" data-name="'+r['name']+'"><div class="label"><b>'+r['name']+'</b><span class="'+('pending' if unresolved else 'done')+'">'+status+'</span></div><a href="'+esc(compare)+'"><img loading="lazy" src="'+esc(compare)+'" alt="原图与处理对照"></a><p>'+esc(detail)+'</p><div class="links">'+links+'</div><div class="links">'+group_links+'</div></article>')
  rows.append({'源文件':r['name'],'输出件数':len(r['pieces']),'状态':status,'待复核说明':detail,'合并组':','.join(groups),'原生PNG':';'.join(p['path'] for p in r['pieces'])})
 merge_html=[]
 for m in merges:merge_html.append('<article id="merge-'+m['group']+'"><div class="label"><b>'+m['group']+'</b><span>互补扫描合并 · 接缝校正版</span></div><a href="'+esc(m['file'])+'"><img loading="lazy" src="'+esc(m['preview'])+'" alt="海报合并预览"></a><p>'+str(m['size'][0])+' × '+str(m['size'][1])+' px；'+str(len(m['sources']))+'张原扫描，保持像素密度。'+esc(m['limitations'])+'</p><div class="links"><a href="'+esc(m['file'])+'">打开原分辨率 PNG</a></div></article>')
 summary={'source_count':len(records),'piece_count':sum(len(r['pieces']) for r in records),'merged_groups':len(merges),'pending_source_count':len(pending),'source_with_limitations_count':len(limited),'pending':pending,'source_limitations':limited,'merges':merges,'principle':'保持实物比例与原像素密度；仅旋转/平移；原图只读。合并校色版会调整低频明暗；同目录如有基础保边版亦保留。','not_complete':'全量处理导出不等于逐像素无白边验收；透明材料残留底色、不确定边界和接缝限制已标注。'}
 put_json(DEST/'处理总清单.json',summary)
 with (DEST/'逐张处理清单.csv').open('w',encoding='utf-8-sig',newline='') as f:
  writer=csv.DictWriter(f,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
 intro=f'<h1>扫描件处理总览</h1><p class="intro">{len(records)} 张源扫描 · {summary["piece_count"]} 件逐张输出 · {len(merges)} 组合并 · {len(pending)} 张列有待精修项</p><p>保持实物比例与原像素密度，成品为透明 PNG。点击对照图可放大，点击 PNG 可查看原分辨率。原扫描未覆盖。实物原有白纸边保留，旋转空角透明。<strong>部分透明边缘仍有底色、合并外缘仍可能有细灰条；不能视为全量逐像素无白边验收通过。</strong></p>'
 kept='<p><a href="03_已认可结果与239修订/img239_右侧保留_原分辨率_透明边.png">239右侧保留修订</a> · <a href="03_已认可结果与239修订/右侧对照_原图_旧矩形_旧透明_修订.jpg">239修订对照</a> · <a href="03_已认可结果与239修订/0026_第3件_保留认可版.png">0026第三件认可版</a> · <a href="03_已认可结果与239修订/0089_保留认可版.png">0089认可版</a> · <a href="逐张处理清单.csv">CSV清单</a> · <a href="校验结果.json">原图与输出校验</a></p>'
 doc='''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>扫描件处理总览</title><style>body{font:16px/1.6 system-ui,"Microsoft YaHei",sans-serif;background:#f3f5f7;color:#17212d;margin:0;padding:28px;max-width:1800px}h1{margin-bottom:6px}.intro{font-size:20px}strong{color:#8a3c09}a{color:#1858a0;text-underline-offset:3px}.toolbar{position:sticky;top:0;background:#f3f5f7;padding:14px 0;z-index:2;display:flex;gap:20px;align-items:center}input[type=search]{font:inherit;width:300px;padding:8px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(440px,1fr));gap:20px}article{background:white;border:1px solid #d5dce3;border-radius:8px;padding:16px;scroll-margin-top:90px}article img{width:100%;height:360px;object-fit:contain;background:repeating-conic-gradient(#ddd 0 25%,#eee 0 50%) 50%/20px 20px}.label{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px}.label span{font-size:14px}.pending{color:#8a3c09}.done{color:#245748}article p{font-size:14px;min-height:44px}.links{display:flex;gap:15px;flex-wrap:wrap;margin-top:8px}[hidden]{display:none!important}section{margin-top:32px}@media(max-width:650px){body{padding:14px}.grid{grid-template-columns:1fr}article img{height:300px}.toolbar{flex-wrap:wrap}}</style><body>'''+intro+kept+'<div class="toolbar"><input id="search" type="search" placeholder="输入编号，例如 0239"><label><input id="pending" type="checkbox"> 只看待精修</label><a href="#merged">海报合并</a><a href="#single">逐张对照</a></div><section id="merged"><h2>互补扫描合并</h2><p>仅合并有真实重叠支持的同一实物扫描。折痕、局部变形和少量接缝仍保留；原扫描截断而无互补覆盖的内容不补造。</p><div class="grid">'+''.join(merge_html)+'</div></section><section id="single"><h2>逐张对照</h2><div class="grid" id="cards">'+''.join(cards)+'''</div></section><script>const search=document.getElementById("search"),pending=document.getElementById("pending");function filter(){for(const card of document.querySelectorAll("#cards article"))card.hidden=!card.dataset.name.includes(search.value.trim())||(pending.checked&&card.dataset.pending!=="true")}search.addEventListener("input",filter);pending.addEventListener("change",filter)</script></body></html>'''
 (DEST/'开始查看.html').write_text(doc,encoding='utf-8')
 print(json.dumps({k:v for k,v in summary.items() if k.endswith('count') or k=='merged_groups'},ensure_ascii=False),flush=True)
def links():
 from html.parser import HTMLParser
 from urllib.parse import unquote,urlsplit
 class LocalLinks(HTMLParser):
  def __init__(self):super().__init__();self.targets=[];self.ids=set()
  def handle_starttag(self,tag,attrs):
   values=dict(attrs)
   if values.get('id'):self.ids.add(values['id'])
   for key in ('href','src'):
    if values.get(key):self.targets.append(values[key])
 parser=LocalLinks();parser.feed((DEST/'开始查看.html').read_text(encoding='utf-8'));missing=[]
 for value in parser.targets:
  parts=urlsplit(value)
  if parts.scheme or parts.netloc:missing.append({'target':value,'problem':'unexpected_external_link'});continue
  if parts.fragment and parts.fragment not in parser.ids:missing.append({'target':value,'problem':'missing_anchor'})
  if parts.path and not (DEST/unquote(parts.path)).is_file():missing.append({'target':value,'problem':'missing_file'})
 put_json(DEST/'总览链接校验.json',{'checked_links':len(parser.targets),'issues':missing})
 print('Catalog links',len(parser.targets),'issues',len(missing),flush=True)
 if missing:raise SystemExit(1)
if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--metadata',action='store_true');p.add_argument('--verify',action='store_true');p.add_argument('--catalog',action='store_true');p.add_argument('--links',action='store_true');a=p.parse_args()
 if a.metadata:metadata()
 if a.verify:verify()
 if a.catalog:catalog()
 if a.links:links()
