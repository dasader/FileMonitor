# FileMonitor exe 빌드 스크립트 (Nuitka)
# 사용: .\build_exe.ps1
# 참고: PyInstaller 빌드도 file_monitor.spec 로 여전히 가능
#       python -m PyInstaller --noconfirm file_monitor.spec

$ErrorActionPreference = "Stop"
$ProjectRoot = $PSScriptRoot

Set-Location $ProjectRoot

# 가상환경 활성화는 사용자가 수행 (선택)
# & .\.venv\Scripts\Activate.ps1

Write-Host "Nuitka로 exe 빌드 중... (첫 빌드는 컴파일러 다운로드 + 컴파일로 오래 걸립니다)" -ForegroundColor Cyan
Write-Host "  프로젝트: $ProjectRoot" -ForegroundColor Gray

& python -m nuitka `
    --standalone `
    --onefile `
    --assume-yes-for-downloads `
    --enable-plugin=tk-inter `
    --windows-console-mode=disable `
    --windows-icon-from-ico=icon.ico `
    --output-dir=dist `
    --output-filename=FileMonitor.exe `
    --include-package-data=customtkinter `
    --include-package-data=tkinterdnd2 `
    --include-package=pystray --include-package-data=pystray `
    --include-module=pystray._win32 `
    --include-package=pyhwpx --include-package-data=pyhwpx `
    --include-package=win32com `
    --include-module=pythoncom `
    --include-module=watchdog.observers.polling `
    --include-module=PIL.ImageTk `
    --nofollow-import-to=torch,tensorflow,keras,scipy,sklearn,matplotlib,seaborn,plotly,sympy,statsmodels,cv2,IPython,jupyter,notebook,PyQt5,PyQt6,PySide2,PySide6,sqlalchemy,lxml,transformers,pytest `
    file_monitor.py

if ($LASTEXITCODE -ne 0) {
    Write-Host "빌드 실패 (exit $LASTEXITCODE)" -ForegroundColor Red
    exit $LASTEXITCODE
}

$OutExe = Join-Path $ProjectRoot "dist\FileMonitor.exe"
if (Test-Path $OutExe) {
    $SizeMB = [math]::Round((Get-Item $OutExe).Length / 1MB, 1)
    Write-Host "`n빌드 완료: $OutExe ($SizeMB MB)" -ForegroundColor Green
} else {
    Write-Host "`n경고: dist\FileMonitor.exe 를 찾을 수 없습니다." -ForegroundColor Yellow
}
