"""Produce a portable build-source ZIP without user data, models or environments."""
from pathlib import Path
import zipfile

ROOT=Path(__file__).resolve().parent.parent
OUTPUT=ROOT/'dist/Yi-build-source-0.2.0.zip'
SUFFIXES={'.py','.md','.txt','.json','.yaml','.yml','.iss','.isl','.spec','.in','.bat','.sh','.pdf','.ps1'}
DIRECTORIES=('yi','core','static','packaging','presets','docs','tests','samples','.github','scripts')


def main():
    OUTPUT.parent.mkdir(exist_ok=True)
    paths=[p for p in ROOT.iterdir() if p.is_file() and (p.suffix in SUFFIXES or p.name=='yi') and p.name!='config.json']
    for directory in DIRECTORIES:
        paths.extend(p for p in (ROOT/directory).rglob('*') if p.is_file() and '__pycache__' not in p.parts and
                     (p.suffix in SUFFIXES or directory=='static' or p.name=='yi'))
    paths.extend(ROOT/'benchmark'/name for name in ('runtime.py','runtime.json','live.py','live_cpu.json','live_gpu.json','live_gpu.log'))
    with zipfile.ZipFile(OUTPUT,'w',compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(set(paths)):
            archive.write(path,'Yi-source/'+str(path.relative_to(ROOT)))
        # Local developer absolute paths never become build-source defaults.
        archive.write(ROOT/'presets/defaults.json','Yi-source/config.json')
    print(OUTPUT)

if __name__=='__main__':main()
