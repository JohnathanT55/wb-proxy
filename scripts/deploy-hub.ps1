param(
    [string]$Tag = "",
    [string]$SshConfig = $env:WB_SSH_CONFIG,
    [string]$HostName = $env:WB_DEPLOY_HOST,
    [string]$ComposeDir = $env:WB_COMPOSE_DIR
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot

if (-not $HostName) {
    throw "Missing target host. Pass -HostName or set `$env:WB_DEPLOY_HOST."
}
if (-not $ComposeDir) {
    throw "Missing remote compose directory. Pass -ComposeDir or set `$env:WB_COMPOSE_DIR."
}
if (-not $Tag) {
    $Tag = (git -C $Root rev-parse --short HEAD).Trim()
}
if ($Tag -notmatch '^[A-Za-z0-9._-]+$') {
    throw "Invalid image tag: $Tag"
}

Write-Host "==> Building wb-proxy-local:latest and wb-proxy-local:$Tag on $HostName..."
$TmpTar = Join-Path ([System.IO.Path]::GetTempPath()) ("wb-proxy-deploy-{0}.tar.gz" -f [System.Guid]::NewGuid().ToString("N"))
try {
    & tar -C $Root --exclude="app/catalog" --exclude="__pycache__" --exclude="*.pyc" -czf $TmpTar Dockerfile requirements.txt .dockerignore app
    if ($LASTEXITCODE -ne 0) {
        throw "Local tar packaging failed (exit $LASTEXITCODE)"
    }
    $env:WB_DEPLOY_SSH_CFG = $SshConfig
    $env:WB_DEPLOY_HOST_EFFECTIVE = $HostName
    $env:WB_DEPLOY_TAG = $Tag
    $env:WB_DEPLOY_TAR = $TmpTar
    if ($SshConfig) {
        & cmd /d /c 'ssh -F "%WB_DEPLOY_SSH_CFG%" "%WB_DEPLOY_HOST_EFFECTIVE%" "docker build --build-arg WB_VERSION=2.1.3-local.%WB_DEPLOY_TAG% -t wb-proxy-local:latest -t wb-proxy-local:%WB_DEPLOY_TAG% -" < "%WB_DEPLOY_TAR%"'
    } else {
        & cmd /d /c 'ssh "%WB_DEPLOY_HOST_EFFECTIVE%" "docker build --build-arg WB_VERSION=2.1.3-local.%WB_DEPLOY_TAG% -t wb-proxy-local:latest -t wb-proxy-local:%WB_DEPLOY_TAG% -" < "%WB_DEPLOY_TAR%"'
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Remote docker build failed (exit $LASTEXITCODE)"
    }
} finally {
    Remove-Item Env:WB_DEPLOY_SSH_CFG, Env:WB_DEPLOY_HOST_EFFECTIVE, Env:WB_DEPLOY_TAG, Env:WB_DEPLOY_TAR -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $TmpTar) {
        Remove-Item -LiteralPath $TmpTar -Force -ErrorAction SilentlyContinue
    }
}

$SshArgs = @()
if ($SshConfig) {
    $SshArgs += @("-F", $SshConfig)
}
$SshArgs += $HostName

Write-Host "==> Recreating wb-proxy via Docker Compose..."
& ssh @SshArgs "cd $ComposeDir && docker compose up -d --force-recreate"
if ($LASTEXITCODE -ne 0) {
    throw "Remote docker compose up failed (exit $LASTEXITCODE)"
}

Write-Host "==> Checking health..."
& ssh @SshArgs "sleep 3 && curl -fsS -m 5 http://127.0.0.1:8788/health && echo ''"
