from pathlib import Path
import os
import subprocess
import sys
import time

BASE = Path(r'D:\PythonApps\FMJJRecordedBroadcast\_smoking\scan_analysis\batch_continue')
A2 = BASE / 'audit_v2'
log = A2 / 'finalize.log'
done = A2 / 'finalize.done'
env = dict(os.environ, PYTHONIOENCODING='utf-8')
t0 = time.time()
with log.open('w', encoding='utf-8') as f:
    proc = subprocess.run([sys.executable, str(A2 / 'finalize.py')], stdout=f, stderr=subprocess.STDOUT, env=env)
done.write_text(f'exit={proc.returncode} seconds={time.time()-t0:.1f}', encoding='utf-8')
print('done', proc.returncode)