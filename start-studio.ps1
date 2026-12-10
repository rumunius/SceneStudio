param(
    [int]$Port = 8765,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$Workspace = (Resolve-Path $PSScriptRoot).Path
$Image = "streetartist/uestc-libero-controller:latest"
$ContainerName = "wujie-libero-scene-studio"

# Stop any previous studio container
docker rm -f $ContainerName 2>$null | Out-Null

Write-Host "Starting LIBERO Scene Studio on http://127.0.0.1:$Port ..." -ForegroundColor Cyan
Write-Host "Workspace: $Workspace" -ForegroundColor DarkGray
Write-Host "Press Ctrl+C to stop (or run .\stop-studio.ps1 from another terminal)." -ForegroundColor DarkGray

if (-not $NoBrowser) {
    Start-Job -ScriptBlock {
        param($Url)
        for ($i = 0; $i -lt 40; $i++) {
            Start-Sleep -Milliseconds 500
            try {
                $r = Invoke-WebRequest -Uri "$Url/api/health" -UseBasicParsing -TimeoutSec 2
                if ($r.StatusCode -eq 200) {
                    Start-Process $Url
                    break
                }
            } catch {}
        }
    } -ArgumentList "http://127.0.0.1:$Port" | Out-Null
}

docker run --name $ContainerName --rm --init `
    --platform linux/amd64 `
    -p "127.0.0.1:${Port}:${Port}" `
    --mount "type=bind,source=$Workspace,target=/workspace" `
    -e "STUDIO_PORT=$Port" `
    -e "STUDIO_WORKSPACE=/workspace" `
    -e "PYTHONPATH=/workspace" `
    -e "PYTHONDONTWRITEBYTECODE=1" `
    --entrypoint python $Image -u /workspace/server.py
