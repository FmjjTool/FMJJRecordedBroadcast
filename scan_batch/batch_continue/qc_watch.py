from __future__ import annotations
import argparse,json,math,time
from pathlib import Path
from datetime import datetime,timezone
from PIL import Image,ImageDraw
HERE=Path(__file__).resolve().parent
SOURCE_INDEX=HERE.parent/'inventory.json'
DEST=Path('D:/扫描件处理_全量_20261222')
QC=HERE/'qc_tables'
FINDINGS=HERE/'qc_findings.json'
STATE=HERE/'qc_watch_state.json'
FAINT={17,77,191,227,264}

def now():return datetime.now(timezone.utc).isoformat()
def read(path):
    try:return json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError,ValueError):return None

def risk(record):
    c=record.get('classification',{})
    typ=c.get('primary_type','unknown')
    expected=c.get('object_count_hint',c.get('object_count_expected',1))
    actual=len(record.get('pieces',[]))
    n=int(Path(record['name']).stem.rsplit('_',1)[1])
    flags=[]
    if isinstance(expected,int) and actual!=expected:
        flags.append({'code':'object_count_mismatch','expected':expected,'actual':actual})
    w,h=record.get('source_size',[1,1])
    ratios=[round(p['size'][0]*p['size'][1]/max(1,w*h),4) for p in record.get('pieces',[]) if p.get('size')]
    if typ in ('single_rect','full_bleed') and ratios and max(ratios)<.06:
        flags.append({'code':'small_print_extent_possible_inner_crop','max_output_bbox_source_fraction':max(ratios)})
    if n in FAINT:flags.append({'code':'faint_white_card_boundary_review','detail':'Do not crop the card to its printed lettering.'})
    for warning in record.get('warnings',[]):flags.append({'code':'pipeline_warning','detail':warning})
    return {'source':record.get('source'),'file':record['name'],'type':typ,'expected_count':expected,'actual_count':actual,'piece_sizes':[p.get('size') for p in record.get('pieces',[])],'automatic_flags':flags,'automatic_flags_are_visual_failures':False}

def build_tables(records,inventory,state):
    QC.mkdir(parents=True,exist_ok=True)
    created=[]
    for start in range(0,len(inventory),40):
        batch=inventory[start:start+40]
        available=[r['name'] for r in batch if r['name'] in records]
        if not available:continue
        number=start//40+1
        signature='|'.join(name+':'+str(records[name]['mtime']) for name in available)
        key=str(number)
        if state.get(key)==signature:continue
        cellw,cellh,cols=1050,780,4
        rows=math.ceil(len(batch)/cols)
        table=Image.new('RGB',(cellw*cols,cellh*rows),(240,240,240))
        for k,item in enumerate(batch):
            x,y=(k%cols)*cellw,(k//cols)*cellh
            d=ImageDraw.Draw(table)
            name=item['name']
            if name not in records:
                d.text((x+10,y+12),name+' / pending',fill='gray');continue
            entry=records[name]
            rr=risk(entry['record'])
            flag=' / FLAG' if rr['automatic_flags'] else ''
            d.text((x+10,y+5),name+' / '+rr['type']+' / '+str(rr['actual_count'])+'/'+str(rr['expected_count'])+flag,fill='red' if flag else 'black')
            try:
                with Image.open(entry['compare']) as opened:
                    thumb=opened.convert('RGB');thumb.thumbnail((cellw-10,cellh-40),Image.Resampling.LANCZOS)
                table.paste(thumb,(x+(cellw-thumb.width)//2,y+30+(cellh-40-thumb.height)//2))
            except (OSError,ValueError):d.text((x+10,y+50),'comparison pending or unreadable',fill='red')
        path=QC/('qc_%02d_%03d_of_%03d.jpg'%(number,len(available),len(batch)))
        table.save(path,quality=90)
        for row in range(rows):
            row_names=[v['name'] for v in batch[row*cols:row*cols+cols]]
            if not any(n in records for n in row_names):continue
            table.crop((0,row*cellh,cellw*cols,(row+1)*cellh)).save(QC/('qc_%02d_row_%02d.jpg'%(number,row+1)),quality=91)
        state[key]=signature
        created.append(str(path))
    return created

def scan():
    inventory=read(SOURCE_INDEX)
    if not isinstance(inventory,list):raise RuntimeError('Missing inventory')
    records={}
    for p in sorted((DEST/'01_逐张处理').glob('*/处理记录.json')):
        value=read(p)
        compare=p.parent/'源图与处理对照.jpg'
        if not value or not compare.exists():continue
        records[value['name']]={'record':value,'compare':compare,'mtime':p.stat().st_mtime_ns}
    state=read(STATE) or {}
    created=build_tables(records,inventory,state)
    STATE.write_text(json.dumps(state,ensure_ascii=False,indent=2),encoding='utf-8')
    previous=read(FINDINGS) or {}
    manual=previous.get('visual_findings',[])
    reviewed=previous.get('visually_reviewed_files',[])
    payload={'updated_utc':now(),'completed_native_records':len(records),'total_expected':len(inventory),'review_basis':'Read-only completed processing records and JPEG comparisons; no output PNG or original changes.','visually_reviewed_files':reviewed,'visual_findings':manual,'automatic_review_queue':[risk(v['record']) for v in records.values() if risk(v['record'])['automatic_flags']],'all_completed_counts':[{'file':r['record']['name'],'actual_count':len(r['record'].get('pieces',[])),'type':r['record'].get('classification',{}).get('primary_type')} for r in records.values()],'latest_tables':created}
    FINDINGS.write_text(json.dumps(payload,ensure_ascii=False,indent=2),encoding='utf-8')
    return {'completed':len(records),'total':len(inventory),'new_tables':created,'auto_review_queue':len(payload['automatic_review_queue'])}

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--watch-seconds',type=int,default=0);parser.add_argument('--poll',type=int,default=15)
    args=parser.parse_args();deadline=time.monotonic()+args.watch_seconds
    while True:
        status=scan();print(json.dumps(status,ensure_ascii=False),flush=True)
        if status['completed']>=status['total'] or time.monotonic()>=deadline:break
        time.sleep(min(args.poll,max(0,deadline-time.monotonic())))
if __name__=='__main__':main()

