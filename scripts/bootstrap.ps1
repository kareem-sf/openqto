# Zero-Admin Cross-Platform Fresh-OS Bootstrapper for OpenQTO (Windows PowerShell)
# Provisions standalone uv + isolated CPython 3.11 + wheels + portable LibreDWG (dwg2dxf.exe) in %LOCALAPPDATA%\openqto.
$ErrorActionPreference = "Stop"

$OpenQtoHome = if ($env:OPENQTO_HOME) { $env:OPENQTO_HOME } else { Join-Path $env:LOCALAPPDATA "openqto" }
$BinDir = Join-Path $OpenQtoHome "bin"
$VenvDir = Join-Path $OpenQtoHome "venv"
$DwgDir = Join-Path $OpenQtoHome "tools\libredwg"
$EngineRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

New-Item -ItemType Directory -Force -Path $OpenQtoHome, $BinDir, $DwgDir | Out-Null
$env:PATH = "$BinDir;$DwgDir;$env:PATH"

Write-Host "[OpenQTO Bootstrap] Checking Windows user-space environment ($OpenQtoHome)..."

$UvExe = Join-Path $BinDir "uv.exe"
if (-not (Get-Command uv -ErrorAction SilentlyContinue) -and -not (Test-Path $UvExe)) {
    Write-Host "[OpenQTO Bootstrap] Downloading standalone uv binary (zero Admin / zero UAC)..."
    $env:UV_INSTALL_DIR = $BinDir
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
}
$UvCmd = if (Get-Command uv -ErrorAction SilentlyContinue) { "uv" } else { $UvExe }

$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    Write-Host "[OpenQTO Bootstrap] Provisioning standalone CPython 3.11..."
    & $UvCmd venv --python 3.11 $VenvDir
}

Write-Host "[OpenQTO Bootstrap] Installing deterministic CAD/BIM wheels..."
& $UvCmd pip install --python $VenvPy -e $EngineRoot

$Dwg2DxfExe = Join-Path $DwgDir "dwg2dxf.exe"
if (-not (Get-Command ODAFileConverter -ErrorAction SilentlyContinue) -and -not (Test-Path $Dwg2DxfExe)) {
    Write-Host "[OpenQTO Bootstrap] Downloading portable LibreDWG win64 release..."
    $RelJson = Invoke-RestMethod -Uri "https://api.github.com/repos/LibreDWG/libredwg/releases/latest" -Headers @{"User-Agent"="openqto-bootstrap"}
    $WinAsset = $RelJson.assets | Where-Object { $_.name -like "*win64.zip" } | Select-Object -First 1
    if ($WinAsset) {
        $ZipPath = Join-Path $OpenQtoHome "libredwg-win64.zip"
        Invoke-WebRequest -Uri $WinAsset.browser_download_url -OutFile $ZipPath
        Expand-Archive -Path $ZipPath -DestinationPath $DwgDir -Force
        $NestedExe = Get-ChildItem -Path $DwgDir -Filter "dwg2dxf.exe" -Recurse | Select-Object -First 1
        if ($NestedExe -and ($NestedExe.DirectoryName -ne $DwgDir)) {
            Copy-Item -Path (Join-Path $NestedExe.DirectoryName "*") -Destination $DwgDir -Recurse -Force
        }
        Remove-Item $ZipPath -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "[OpenQTO Bootstrap] Ready. Entrypoint: $(Join-Path $VenvDir 'Scripts\openqto.exe')"
