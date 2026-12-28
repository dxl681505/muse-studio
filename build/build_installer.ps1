$ErrorActionPreference = "Stop"
$BuildDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = Split-Path -Parent $BuildDir
Set-Location $Root

$Py = Join-Path $Root ".venv\Scripts\python.exe"
$PyInstaller = Join-Path $Root ".venv\Scripts\pyinstaller.exe"

if (-not (Test-Path $PyInstaller)) {
    throw "未找到 PyInstaller，请先执行: .\.venv\Scripts\python.exe -m pip install -r requirements-build.txt"
}

Write-Host "[1/4] 生成应用图标..." -ForegroundColor Cyan
& $Py "$BuildDir\generate_icon.py"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[2/4] 使用 PyInstaller 构建 dist\MuseStudio\MuseStudio.exe..." -ForegroundColor Cyan
& $PyInstaller --clean --noconfirm "$BuildDir\muse_studio.spec"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[3/4] 打包内置 FFmpeg / FFprobe..." -ForegroundColor Cyan
$BinDir = Join-Path $Root "dist\MuseStudio\bin"
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$ffmpegSrc = (Get-Command ffmpeg -ErrorAction Stop).Source
$ffprobeSrc = (Get-Command ffprobe -ErrorAction Stop).Source
Copy-Item -Force $ffmpegSrc (Join-Path $BinDir "ffmpeg.exe")
Copy-Item -Force $ffprobeSrc (Join-Path $BinDir "ffprobe.exe")
Write-Host "  已复制 ffmpeg.exe & ffprobe.exe -> $BinDir"

Write-Host "[4/4] 使用 Inno Setup 编译 Windows 安装包..." -ForegroundColor Cyan
$IsccCandidates = @(
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe",
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
)
$Iscc = $null
foreach ($c in $IsccCandidates) {
    if (Test-Path $c) { $Iscc = $c; break }
}
if (-not $Iscc) {
    $cmd = Get-Command iscc -ErrorAction SilentlyContinue
    if ($cmd) { $Iscc = $cmd.Source }
}
if (-not $Iscc) {
    throw "未找到 Inno Setup 6 (ISCC.exe)。请先执行: winget install --id JRSoftware.InnoSetup"
}

$IsccArgs = @()
$ZhIsl = Join-Path (Split-Path -Parent $Iscc) "Languages\ChineseSimplified.isl"
if (Test-Path $ZhIsl) {
    $IsccArgs += "/DHasZhCN=1"
    Write-Host "  检测到简体中文语言包: $ZhIsl"
}
$IsccArgs += "$BuildDir\installer.iss"

New-Item -ItemType Directory -Force -Path (Join-Path $Root "release") | Out-Null
& $Iscc @IsccArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$Installer = Join-Path $Root "release\MuseStudio-Setup-0.1.0-win64.exe"
$SizeMB = [math]::Round((Get-Item $Installer).Length / 1MB, 1)
Write-Host ""
Write-Host "构建成功!" -ForegroundColor Green
Write-Host "安装包路径: $Installer ($SizeMB MB)" -ForegroundColor Green
