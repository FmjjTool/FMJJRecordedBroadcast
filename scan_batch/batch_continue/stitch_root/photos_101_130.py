from pathlib import Path
import sys,json,argparse,traceback,time
HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/'stitch'))
import native_root as n
GROUPS={'0101_0102':[101,102],'0103_0104':[103,104],'0105_0107':[105,106,107],
 '0108_0110':[108,109,110],'0111_0113':[111,112,113],'0114_0115':[114,115],
 '0116_0118':[116,117,118],'0119_0121':[119,120,121],'0122_0124':[122,123,124],
 '0125_0130':[125,126,127,128,129,130]}
POLYS={
101:[[0,143],[875,148],[872,1134],[0,1129]],
102:[[80,149],[1018,157],[1018,1137],[77,1131]],
103:[[0,154],[918,146],[931,1135],[0,1141]],
104:[[49,129],[1018,137],[1018,1140],[40,1123]],
105:[[0,0],[980,0],[979,1400],[0,1400]],
106:[[0,30],[1018,0],[1018,1400],[0,1400]],
107:[[0,0],[1018,0],[1018,1383],[0,1381]],
108:[[0,49],[967,39],[987,1360],[0,1376]],
109:[[0,18],[1018,48],[1018,1376],[0,1343]],
110:[[42,49],[1018,19],[1018,1400],[24,1374]],
111:[[0,0],[950,0],[946,1400],[0,1400]],
112:[[0,0],[1018,0],[1018,1400],[0,1400]],
113:[[17,0],[1018,0],[1018,1400],[0,1400]],
114:[[0,148],[879,166],[862,1161],[0,1141]],
115:[[48,158],[1018,166],[1018,1169],[44,1151]],
116:[[0,0],[889,0],[890,1205],[0,1204]],
117:[[0,0],[1018,0],[1018,1154],[0,1153]],
118:[[47,0],[1018,0],[1018,1207],[43,1203]],
119:[[76,0],[1018,0],[1018,1206],[60,1189]],
120:[[0,0],[1018,0],[1018,1135],[0,1131]],
121:[[0,0],[845,0],[827,1207],[0,1189]],
122:[[0,30],[916,38],[915,1400],[0,1400]],
123:[[0,13],[1018,40],[1018,1369],[0,1338]],
124:[[52,31],[1018,31],[1018,1367],[52,1352]],
125:[[0,0],[940,0],[918,1335],[0,1317]],
126:[[0,0],[1018,0],[1018,1333],[0,1325]],
127:[[52,0],[1018,0],[1018,1349],[39,1335]],
128:[[68,0],[1018,0],[1018,1339],[47,1323]],
129:[[0,0],[1018,0],[1018,1202],[0,1199]],
130:[[0,0],[846,0],[857,1127],[0,1136]]}
UP={g:90 for g in GROUPS}
UP.update({'0105_0107':180,'0116_0118':0,'0119_0121':180})
n.GROUPS.update(GROUPS);n.POLYS.update(POLYS);n.UPRIGHT.update(UP)
n.PROTECTED.update({101:[[130,430,860,1050]],104:[[120,270,1010,1020]],106:[[680,780,1018,1400]],
 110:[[70,570,740,1050]],112:[[350,350,1000,1150]],117:[[430,120,1018,1140]],
 120:[[0,0,700,780]],123:[[370,350,1018,1100]],126:[[190,210,820,860]]})
def main():
 p=argparse.ArgumentParser();p.add_argument('--group');p.add_argument('--stage',default='all',choices=['geometry','seams','export','all']);p.add_argument('--resume',action='store_true');args=p.parse_args()
 results=[]
 for group in ([args.group] if args.group else GROUPS):
  t=time.time();path=n.HERE/group/'geometry.json'
  try:
   if args.resume and path.exists():
    r=json.loads(path.read_text(encoding='utf-8'))
    if r.get('output_file') and Path(r['output_file']).exists():
     results.append(r);print(group,'resumed',flush=True);continue
   r=n.calculate(group) if args.stage in ('all','geometry') else json.loads(path.read_text(encoding='utf-8'))
   if args.stage in ('all','seams'):r=n.make_seams(r)
   if args.stage in ('all','export'):r=n.export(r)
   results.append(r);print(group,'done',round(time.time()-t,1),flush=True)
  except Exception as exc:
   results.append({'group':group,'error':repr(exc),'traceback':traceback.format_exc()});print(results[-1],flush=True)
  (HERE/'results.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
if __name__=='__main__':main()
