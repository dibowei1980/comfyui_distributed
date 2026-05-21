$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $scriptDir) {
    $scriptDir = $PWD.Path
}
$envFile = Join-Path $scriptDir "deploy\env\worker.env"
Write-Host "Loading env from: $envFile"
$lines = [System.IO.File]::ReadAllLines($envFile, [System.Text.Encoding]::UTF8)
foreach ($line in $lines) {
    $trimmed = $line.Trim()
    if ($trimmed -and !$trimmed.StartsWith("#") -and $trimmed.Contains("=")) {
        $idx = $trimmed.IndexOf("=")
        $name = $trimmed.Substring(0, $idx).Trim()
        $value = $trimmed.Substring($idx + 1).Trim()
        [Environment]::SetEnvironmentVariable($name, $value, "Process")
    }
}
Set-Location $scriptDir
Write-Host "WORKER_TOKEN: $env:WORKER_TOKEN"
Write-Host "MASTER_URL: $env:MASTER_URL"
python -m worker.main
