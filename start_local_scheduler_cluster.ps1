$ErrorActionPreference = "Stop"
$repoRoot = "d:\work\devlope\comfyUI"

$masterCmd = "Set-Location '$repoRoot'; `$env:PYTHONUNBUFFERED='1'; python -m master.main"
$worker1Cmd = "Set-Location '$repoRoot'; `$env:PYTHONUNBUFFERED='1'; `$env:MASTER_URL='http://127.0.0.1:8000'; `$env:WORKER_ID='worker-local-1'; `$env:WORKER_HOSTNAME='worker-host-1'; `$env:WORKER_IP='127.0.0.1'; `$env:MODEL_CACHE_ROOT='./data/comfyui/worker1'; python -m worker.main"
$worker2Cmd = "Set-Location '$repoRoot'; `$env:PYTHONUNBUFFERED='1'; `$env:MASTER_URL='http://127.0.0.1:8000'; `$env:WORKER_ID='worker-local-2'; `$env:WORKER_HOSTNAME='worker-host-2'; `$env:WORKER_IP='127.0.0.1'; `$env:MODEL_CACHE_ROOT='./data/comfyui/worker2'; python -m worker.main"

Start-Process -FilePath "powershell" -ArgumentList "-NoExit", "-Command", $masterCmd | Out-Null
Start-Sleep -Seconds 2
Start-Process -FilePath "powershell" -ArgumentList "-NoExit", "-Command", $worker1Cmd | Out-Null
Start-Process -FilePath "powershell" -ArgumentList "-NoExit", "-Command", $worker2Cmd | Out-Null

Start-Sleep -Seconds 2
$overview = Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/scheduler/overview?limit=20" -Method GET
$workerIds = @($overview.data.workers | ForEach-Object { $_.worker_id })
Write-Output "master:  http://127.0.0.1:8000"
Write-Output "ui:      http://127.0.0.1:8000/api/v1/scheduler-ui"
Write-Output ("workers: " + ($workerIds -join ", "))
