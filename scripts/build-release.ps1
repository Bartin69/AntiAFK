$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $projectRoot
try {
    $metadata = cargo metadata --no-deps --format-version 1 | ConvertFrom-Json
    $package = $metadata.packages | Where-Object { $_.name -eq 'antiafk' } | Select-Object -First 1
    if (-not $package) {
        throw 'Cargo package antiafk was not found'
    }
    $version = $package.version

    cargo fmt --all --check
    cargo clippy --all-targets -- -D warnings
    cargo test --all-targets
    cargo build --release --locked

    New-Item -ItemType Directory -Path 'dist' -Force | Out-Null
    Copy-Item -LiteralPath 'target\release\antiafk.exe' -Destination 'dist\AntiAFK.exe' -Force
    $hash = Get-FileHash -LiteralPath 'dist\AntiAFK.exe' -Algorithm SHA256
    $checksumPath = 'dist\AntiAFK.exe.sha256'
    Set-Content -LiteralPath $checksumPath -Value "$($hash.Hash.ToLowerInvariant())  AntiAFK.exe" -Encoding ascii

    $archive = "dist\AntiAFK-v$version-windows-x64.zip"
    Compress-Archive -LiteralPath @(
        'dist\AntiAFK.exe',
        $checksumPath,
        'README.md',
        'CHANGELOG.md',
        'RELEASE_NOTES.md',
        'LICENSE'
    ) -DestinationPath $archive -CompressionLevel Optimal -Force

    Write-Host "Built dist\AntiAFK.exe"
    Write-Host "Built $archive"
    Write-Host "SHA256: $($hash.Hash.ToLowerInvariant())"
}
finally {
    Pop-Location
}

