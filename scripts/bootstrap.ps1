param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('validate-config', 'preprovision', 'postprovision', 'mcp-ready', 'orchestrator-ready', 'verify')]
    [string] $Phase
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
Push-Location $root
try {
    $venv = Join-Path $root '.azure/bootstrap-venv'
    $python = if ($IsWindows) { Join-Path $venv 'Scripts/python.exe' } else { Join-Path $venv 'bin/python' }
    if (-not (Test-Path -LiteralPath $python)) {
        & python -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw 'Unable to create deployment virtual environment. Install Python 3.11+ with venv support.' }
    }
    $requirements = Join-Path $root 'src/agents/requirements.txt'
    $hash = (Get-FileHash -LiteralPath $requirements -Algorithm SHA256).Hash
    $stamp = Join-Path $venv 'requirements.sha256'
    if (-not (Test-Path -LiteralPath $stamp) -or (Get-Content -LiteralPath $stamp -Raw).Trim() -ne $hash) {
        & $python -m pip install -r $requirements
        if ($LASTEXITCODE -ne 0) { throw 'Unable to install deployment requirements.' }
        Set-Content -LiteralPath $stamp -Value $hash
    }
    & $python (Join-Path $PSScriptRoot 'bootstrap.py') $Phase
    if ($LASTEXITCODE -ne 0) { throw "Deployment phase failed: $Phase. Resolve the reported error before retrying." }
} finally {
    Pop-Location
}
