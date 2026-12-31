# Build on the target OS. All application data remain outside this bundle.
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules
root=Path(SPECPATH).parent
kernel=['core.'+p.stem for p in (root/'core').glob('*.py') if p.stem!='__init__']
ocr=collect_submodules('rapidocr',filter=lambda n:not any(x in n for x in ('inference_engine.paddle','inference_engine.pytorch','inference_engine.openvino')))
a=Analysis([str(root/'yi/main.py')],pathex=[str(root)],
    binaries=collect_dynamic_libs('onnxruntime'),
    datas=[(str(root/'static'),'static'),(str(root/'presets'),'presets'),
           (str(root/'packaging/catalog.json'),'packaging'),
           (str(root/'packaging/engines.lock.json'),'packaging')]+collect_data_files('rapidocr'),
    hiddenimports=kernel+ocr+['yi.domain.engine_manager','yi.infra.downloads','yi.domain.model_manager','uvicorn.logging','uvicorn.loops.asyncio','uvicorn.protocols.http.h11_impl','uvicorn.lifespan.on'],
    excludes=['tkinter','PyQt5','PyQt6','PySide2','PySide6','torch','tensorflow','paddle','openvino'],
    noarchive=False)
pyz=PYZ(a.pure)
console=EXE(pyz,a.scripts,[],exclude_binaries=True,name='yi',console=True,upx=False)
if __import__('sys').platform=='win32':
    gui=EXE(pyz,a.scripts,[],exclude_binaries=True,name='YiLauncher',console=False,upx=False)
    contents=[console,gui,a.binaries,a.datas]
else:
    contents=[console,a.binaries,a.datas]
coll=COLLECT(*contents,strip=False,upx=False,name='Yi')
