#requires -Version 7.0
$ErrorActionPreference = 'Stop'
$root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$checker = Join-Path $root 'scripts\Test-CustomerInfrastructure.ps1'
$checks = 0
$filename = "customer infrastructure $([guid]::NewGuid()).json"
$directory = [System.IO.Path]::GetTempPath()
$path = Join-Path $directory $filename
'{}' | Set-Content -LiteralPath $path

function Assert-Contract {
    param([bool] $Condition, [string] $Message)
    if (-not $Condition) { throw $Message }
    $script:checks++
}

function global:python {
    param([Parameter(ValueFromRemainingArguments)] [string[]] $Arguments)
    $global:CustomerInfrastructureTest.calls.Add($Arguments)
    $global:LASTEXITCODE = $global:CustomerInfrastructureTest.exitCode
}

function global:az {
    throw 'The PowerShell wrapper must delegate all read-only Azure checks to the shared validator.'
}

Push-Location $directory
try {
    $before = Get-Content -LiteralPath $path -Raw
    foreach ($case in @('relative', 'absolute', 'missing', 'directory', 'python-error')) {
        $global:CustomerInfrastructureTest = @{
            calls = [System.Collections.Generic.List[object]]::new()
            exitCode = if ($case -eq 'python-error') { 7 } else { 0 }
        }
        $inputPath = switch ($case) {
            'relative' { $filename }
            'missing' { "$path.missing" }
            'directory' { $directory }
            default { $path }
        }
        $failure = ''
        try { & $checker -InfrastructureFile $inputPath | Out-Null }
        catch { $failure = $_.Exception.Message }
        $calls = $global:CustomerInfrastructureTest.calls
        if ($case -in @('missing', 'directory')) {
            Assert-Contract ($failure -match 'handoff file not found') "$case must fail explicitly."
            Assert-Contract ($calls.Count -eq 0) 'Invalid file paths must fail before invoking Python or Azure.'
        } else {
            Assert-Contract ($calls.Count -eq 1) 'Invoke exactly one shared validator.'
            $arguments = $calls[0]
            Assert-Contract ($arguments[0] -eq (Join-Path $root 'scripts\bootstrap.py')) 'Use the shared deployment implementation.'
            Assert-Contract ($arguments[1] -eq 'validate-infrastructure') 'Invoke only the read-only validation phase.'
            Assert-Contract ($arguments[2] -eq '--infrastructure-file' -and $arguments[3] -eq $path) 'Resolve relative paths and preserve spaces.'
            if ($case -eq 'python-error') {
                Assert-Contract ($failure -match 'exit code 7') 'Validation failures must propagate as script failures.'
            } else {
                Assert-Contract (-not $failure) "$case must succeed."
            }
        }
        Assert-Contract ((Get-Content -LiteralPath $path -Raw) -eq $before) 'Validation must not modify the handoff.'
    }
    Write-Host "Passed $checks customer infrastructure command checks with mocked CLI; no Azure resources were modified."
} finally {
    Pop-Location
    Remove-Item -LiteralPath $path
    Remove-Item Function:\python, Function:\az
    Remove-Variable -Name CustomerInfrastructureTest -Scope Global
}
