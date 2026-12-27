# Rebuilds "Phone Sync.exe" after changing the code. Needs: pip install pyinstaller
param([string]$PyInstaller = "pyinstaller", [string]$Work = "$env:TEMP\phonesync-build", [string]$Out = $PSScriptRoot)
Set-Location $PSScriptRoot
& $PyInstaller --noconfirm --clean --onefile --windowed --name "Phone Sync" --icon "$PSScriptRoot\icon.ico" `
  --add-data "$PSScriptRoot\index.html;." --exclude-module tkinter --log-level WARN `
  --distpath $Out --workpath $Work --specpath $Work "$PSScriptRoot\app.py"
