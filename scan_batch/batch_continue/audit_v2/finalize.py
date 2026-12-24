import runpy
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = HERE.parent
sys.path.insert(0, str(BASE))
import final_catalog as fc

print('STEP metadata', flush=True)
fc.metadata()
print('STEP verify', flush=True)
fc.verify()
print('STEP catalog', flush=True)
fc.catalog()
print('STEP links', flush=True)
fc.links()
print('STEP delivery_notes', flush=True)
runpy.run_path(str(BASE / 'write_delivery_notes.py'), run_name='__main__')
print('STEP merge_contact', flush=True)
runpy.run_path(str(HERE / 'merge_contact.py'), run_name='__main__')
print('DONE', flush=True)