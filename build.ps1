param(
    [string]$DistDir = "",
    [string]$Python = ""
)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not $Python) {
    $candidate = "C:\Users\Administrator\AppData\Local\Programs\Python\Python314\python.exe"
    $Python = if (Test-Path -LiteralPath $candidate) { $candidate } else { "python" }
}
if (-not $DistDir) {
    $DistDir = "dist_release_" + (Get-Date -Format "yyyyMMdd_HHmmss")
}

Write-Host "==> Checking Python environment: $Python"
& $Python -c "import sys, PySide6; print(sys.version, PySide6.__version__)"
if ($LASTEXITCODE -ne 0) { throw "Python/PySide6 environment is not ready" }

Write-Host "==> Compiling Qt resources"
$rcc = Join-Path (Split-Path $Python -Parent) "pyside6-rcc.exe"
if (-not (Test-Path -LiteralPath $rcc)) { $rcc = "pyside6-rcc" }
& $rcc resources.qrc -o jmdownloader/resources_rc.py
if ($LASTEXITCODE -ne 0) { throw "pyside6-rcc failed" }

Remove-Item -Recurse -Force "jmdownloader\vendor\waifu2x\.upscale_tmp" -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force "jmdownloader\vendor\waifu2x\.selftest" -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force "jmdownloader\vendor\realesrgan\.upscale_tmp" -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force "jmdownloader\vendor\realesrgan\.selftest" -ErrorAction SilentlyContinue

$appDir = Join-Path $PSScriptRoot "$DistDir\PrismPic"
$portableData = Join-Path $appDir "PrismPicData"
$portableDataBackup = Join-Path $env:TEMP ("PrismPicData_backup_" + [guid]::NewGuid().ToString("N"))
$hasPortableData = Test-Path -LiteralPath $portableData
if ($hasPortableData) {
    Move-Item -LiteralPath $portableData -Destination $portableDataBackup -Force
}

Write-Host "==> Building with PyInstaller (portable folder -> ZIP only)"
& $Python -m PyInstaller --noconfirm --clean --distpath $DistDir "PrismPic.spec"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

$portableNotes = @"
棱镜图库 PrismPic 绿色版 / Portable build

此文件表示"绿色版"模式：设置、登录 Cookie、下载历史与缓存会保存在本目录下的
PrismPicData 文件夹中，整个程序文件夹可以直接复制到其他 Windows 电脑或 U 盘运行。
删除本文件后会回到 %APPDATA%\PrismPic。
"@
Set-Content -LiteralPath "$appDir\portable.txt" -Value $portableNotes -Encoding UTF8

$versionMatch = Select-String -Path "jmdownloader\config.py" -Pattern '^APP_VERSION = "([^"]+)"'
$version = $versionMatch.Matches[0].Groups[1].Value
$zipPath = Join-Path $PSScriptRoot "PrismPic-Windows-x64-Portable-$version.zip"
if (Test-Path $zipPath) { Remove-Item -Force $zipPath }

& $Python -c @"
import zipfile
from pathlib import Path
app = Path(r'$appDir')
out = Path(r'$zipPath')
with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
    for item in sorted(app.rglob('*')):
        if item.is_file():
            zf.write(item, item.relative_to(app).as_posix())
print('ZIP', out, out.stat().st_size)
"@
if ($LASTEXITCODE -ne 0) { throw "ZIP creation failed" }

if ($hasPortableData -and (Test-Path -LiteralPath $portableDataBackup)) {
    if (Test-Path -LiteralPath $portableData) { Remove-Item -Recurse -Force -LiteralPath $portableData }
    Move-Item -LiteralPath $portableDataBackup -Destination $portableData -Force
}
Write-Host "==> Build complete: $zipPath"
