import re, shutil, sys
from pathlib import Path

root = Path(__file__).resolve().parent
version = sys.argv[1] if len(sys.argv)>1 else input('Numer wersji, np. v0.2.0: ').strip()
if not re.fullmatch(r'v\d+\.\d+\.\d+',version):
    raise SystemExit('Nieprawidlowy numer wersji')
files = ['app.py','requirements.txt','START.bat','archiwizuj.py','ARCHIWIZUJ.bat']
if not all((root/f).is_file() for f in files):
    raise SystemExit('Brakuje plikow projektu')
target = root/'wersje'/version
target.mkdir(parents=True,exist_ok=False)
for f in files:
    shutil.copy2(root/f,target/f)
print('Zapisano:',target)