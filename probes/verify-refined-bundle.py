"""Проверка современной Mac-поставки: onedir, архитектура, minOS, исходники и ресурсы."""
from pathlib import Path
import hashlib, json, marshal, plistlib, re, subprocess, sys
from PyInstaller.archive.readers import CArchiveReader
app, arch, output = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
output.mkdir(exist_ok=True, parents=True)
r = {'status': 'FAIL', 'target_arch': arch}
try:
    info = plistlib.loads((app/'Contents/Info.plist').read_bytes())
    assert info['LSMinimumSystemVersion'] == '13.0'
    core = app/'Contents/MacOS/uchenik-core'
    internal = core.parent/'_internal'
    assert internal.is_symlink() and internal.resolve() == (app/'Contents/Frameworks').resolve()
    archive = CArchiveReader(str(core))
    assert not [k for k,v in archive.toc.items() if v[-1] in {'b','x','Z'}]
    pyz = archive.open_embedded_archive('PYZ.pyz')
    checked = 0
    for p in Path('core/uchenik').rglob('*.py'):
        parts = list(p.relative_to('core').with_suffix('').parts)
        if parts[-1] == '__init__': parts.pop()
        name = '.'.join(parts)
        assert name in pyz.toc, name
        code = pyz.extract(name)
        assert code == compile(p.read_bytes(), code.co_filename, 'exec', optimize=0), name
        checked += 1
    worker = pyz.extract('uchenik.voice.worker')
    assert b'_shifted_vad_segments' in marshal.dumps(worker)
    files = [p for p in app.rglob('*') if p.is_file() and not p.is_symlink()]
    assert not any(re.match(r'^0[1-4]-', p.name) and p.suffix == '.md' for p in files)
    assert not any(p.name in {'.env','credentials.json','secrets.json','human.token','picker.token'} or p.suffix in {'.session','.sqlite','.db'} for p in files)
    for name in ['index.html','app.js','style.css']:
        assert (app/'Contents/Resources/ui'/name).read_bytes() == (Path('ui')/name).read_bytes()
    assert any(p.parts[-2:] == ('av','__init__.py') for p in files) or 'av' in pyz.toc
    native = []
    magic = {bytes.fromhex(v) for v in ['cffaedfe','cefaedfe','feedfacf','feedface','cafebabe','cafebabf','bebafeca','bfbafeca']}
    for p in files:
        with p.open('rb') as f: is_native = f.read(4) in magic
        if not is_native: continue
        kind = subprocess.check_output(['file','-b',str(p)], text=True)
        if 'Java class' in kind: continue
        arches = subprocess.check_output(['lipo','-archs',str(p)], text=True).split()
        assert arch in arches, p.name
        commands = subprocess.check_output(['otool','-arch',arch,'-l',str(p)],text=True)
        versions = []
        for block in commands.split('Load command'):
            if re.search(r'cmd LC_BUILD_VERSION\s',block):
                versions += re.findall(r'\bminos\s+(\d+(?:\.\d+)*)',block)
            elif 'LC_VERSION_MIN_MACOSX' in block:
                versions += re.findall(r'\bversion\s+(\d+(?:\.\d+)*)',block)
        assert versions and all(tuple(map(int,v.split('.'))) <= (13,0,0) for v in versions), (p.name,versions)
        subprocess.run(['codesign','--verify','--strict',str(p)],check=True,capture_output=True)
        native.append({'file':p.relative_to(app).as_posix(),'minimum_versions':versions,'architectures':arches})
    subprocess.run(['codesign','--verify','--deep','--strict',str(app)],check=True)
    # Пути пользовательских профилей и ключи в собственном Python-коде, включая PYZ.
    pattern = re.compile(rb'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{25,}|sk-ant-[A-Za-z0-9_-]{20,}|[A-Za-z]:[\\/]Users[\\/](?!Public)|/Users/(?!runner/|admin/|sysadmin/)[A-Za-z][A-Za-z0-9_-]+/')
    for name in pyz.toc:
        if name == 'uchenik' or name.startswith('uchenik.'):
            assert not pattern.search(pyz.extract(name,raw=True)), name
    r.update(status='PASS',minimum_macos='13.0',source_modules_checked=checked,
             shifted_vad_in_frozen_core=True,old_cards_absent=True,private_state_absent=True,
             pyav_present=True,ui_byte_equal=True,native_binaries=native)
finally:
    (output/'refined-bundle.json').write_text(json.dumps(r,ensure_ascii=False,indent=2),encoding='utf-8')
