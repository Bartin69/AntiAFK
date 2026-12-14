$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $projectRoot
try {
    cargo test --all-targets
    cargo build --release --locked
    New-Item -ItemType Directory -Path 'dist' -Force | Out-Null
    Copy-Item -LiteralPath 'target\release\antiafk.exe' -Destination 'dist\AntiAFK.exe' -Force
    $hash = Get-FileHash -LiteralPath 'dist\AntiAFK.exe' -Algorithm SHA256
    Write-Host "Built dist\AntiAFK.exe"
    Write-Host "SHA256: $($hash.Hash)"
}
finally {
    Pop-Location
}

