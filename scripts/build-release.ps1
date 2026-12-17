$ErrorActionPreference = 'Stop'

function Invoke-Cargo {
    param([Parameter(Mandatory = $true)][string[]]$CargoArguments)

    & cargo @CargoArguments
    if ($LASTEXITCODE -ne 0) {
        throw "cargo $($CargoArguments -join ' ') failed with exit code $LASTEXITCODE"
    }
}

$projectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $projectRoot
try {
    $metadataJson = & cargo metadata --no-deps --format-version 1
    if ($LASTEXITCODE -ne 0) {
        throw "cargo metadata failed with exit code $LASTEXITCODE"
    }
    $metadata = $metadataJson | ConvertFrom-Json
    $package = $metadata.packages | Where-Object { $_.name -eq 'antiafk' } | Select-Object -First 1
    if (-not $package) {
        throw 'Cargo package antiafk was not found'
    }
    $version = $package.version

    Invoke-Cargo -CargoArguments @('fmt', '--all', '--check')
    Invoke-Cargo -CargoArguments @('clippy', '--all-targets', '--', '-D', 'warnings')
    Invoke-Cargo -CargoArguments @('test', '--all-targets')
    Invoke-Cargo -CargoArguments @('build', '--release', '--locked')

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

