# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

datas = [
    ('jmdownloader/assets', 'jmdownloader/assets'),
    ('jmdownloader/vendor', 'jmdownloader/vendor'),
    ('jmdownloader/gallery/rules', 'jmdownloader/gallery/rules'),
]
binaries = []
hiddenimports = [
    'img2pdf', 'pikepdf', 'PIL._webp', 'bs4', 'soupsieve',
    'Crypto.Cipher.AES',
    'PySide6.QtWebEngineWidgets', 'PySide6.QtWebEngineCore',
    'PySide6.QtWebChannel', 'PySide6.QtQuick', 'PySide6.QtQml',
    'PySide6.QtPositioning',
    # Gallery album videos need QtMultimedia + its FFmpeg/Windows media plugins.
    'PySide6.QtMultimedia', 'PySide6.QtMultimediaWidgets',
]
for package in ('jmcomic', 'common', 'lxml'):
    extra_datas, extra_binaries, extra_imports = collect_all(package)
    datas += extra_datas
    binaries += extra_binaries
    hiddenimports += extra_imports

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'pymupdf', 'fitz', 'numpy', 'onnxruntime'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='PrismPic',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version='version_info.txt',
    icon=['jmdownloader/assets/icon.ico'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='PrismPic',
)
