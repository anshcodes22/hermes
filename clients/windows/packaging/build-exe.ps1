# Build Hermes-windows-x64.exe from the staged directory produced by build-msi.ps1.
param(
  [string] $Version = "1.0.0",
  [string] $StageDir = "",
  [string] $OutDir = ""
)
$ErrorActionPreference = "Stop"

$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Root = (Resolve-Path (Join-Path $Here "..\..\..")).Path
if (-not $OutDir) { $OutDir = Join-Path $Here "out" }
if (-not $StageDir) { $StageDir = Join-Path $OutDir "stage" }

if (-not (Test-Path -LiteralPath $StageDir)) {
  throw "Stage directory not found: $StageDir (run build-msi.ps1 first)"
}

$Iscc = @(
  (Get-Command ISCC.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
  "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
  "${env:ProgramFiles}\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1

if (-not $Iscc) {
  throw "Inno Setup 6 (ISCC.exe) not found. Install via: choco install innosetup -y"
}

& $Iscc `
  "/DMyAppVersion=$Version" `
  "/DStageDir=$StageDir" `
  "/DOutDir=$OutDir" `
  "/DRepoRoot=$Root" `
  (Join-Path $Here "Hermes.iss")
if ($LASTEXITCODE -ne 0) { throw "ISCC failed with exit code $LASTEXITCODE" }

$Exe = Join-Path $OutDir "Hermes-windows-x64.exe"
if (-not (Test-Path -LiteralPath $Exe)) { throw "Expected installer not found: $Exe" }
$Hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $Exe).Hash
Write-Host "built $Exe"
Write-Host "sha256 $Hash"
