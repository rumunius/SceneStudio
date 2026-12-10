$ErrorActionPreference = "SilentlyContinue"
$ContainerName = "wujie-libero-scene-studio"

$existing = docker ps -a --filter "name=^/${ContainerName}$" --format "{{.Names}}"
if ($existing) {
    docker rm -f $ContainerName | Out-Null
    Write-Host "Stopped and removed container: $ContainerName" -ForegroundColor Green
} else {
    Write-Host "No running or stopped container named $ContainerName found." -ForegroundColor DarkGray
}
