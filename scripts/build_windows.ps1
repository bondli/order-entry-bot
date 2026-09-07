param(
    [string]$Python = "python",
    [string]$Name = "OrderEntryBot"
)

$ErrorActionPreference = "Stop"

# Verify Python 3.11+
Write-Host "Checking Python version..."
$pyVersion = & $Python --version 2>&1
if (-not ($pyVersion -match "Python 3\.(1[1-9]|[2-9]\d)")) {
    Write-Host "[ERROR] Python 3.11+ is required. Detected: $pyVersion" -ForegroundColor Red
    exit 1
}
Write-Host "Python version OK: $pyVersion"

Write-Host "Installing dependencies..."
& $Python -m pip install --upgrade pip
& $Python -m pip install -r requirements.txt pyinstaller

Write-Host "Building executable..."
# Bundle docs and assets, but skip the multi-MB reference videos in docs/.
$pyinstallerArgs = @(
  "--noconfirm",
  "--clean",
  "--name", $Name,
  "--windowed",
  "--manifest", "scripts/app.manifest",
  "--add-data", "assets;assets",
  "--collect-submodules", "order_entry_bot",
  "--collect-all", "rapidocr_onnxruntime",
  "--collect-all", "onnxruntime",
  "--collect-all", "pyautogui",
  "--collect-all", "pyscreeze",
  "--collect-all", "pygetwindow",
  "--collect-all", "pymsgbox",
  "--collect-all", "pytweening",
  "--collect-all", "mouseinfo",
  "--collect-all", "pyrect",
  "--collect-all", "pyperclip"
)
Get-ChildItem "docs" -File | Where-Object { $_.Extension -ne ".mp4" } | ForEach-Object {
  $pyinstallerArgs += @("--add-data", "docs/$($_.Name);docs")
}
$pyinstallerArgs += "run_app.py"
& $Python -m PyInstaller @pyinstallerArgs

Write-Host "Build complete: dist/$Name/$Name.exe"
