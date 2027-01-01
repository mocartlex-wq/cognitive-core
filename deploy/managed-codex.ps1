[CmdletBinding()]
param(
    [Parameter(Mandatory, Position=0)]
    [ValidateSet('install','status','allocate','accept','run','serve','archive')]
    [string]$Command,
    [Parameter(Position=1)]
    [string]$Id,
    [string]$Revision,
    [string]$Python,
    [string]$Codex,
    [ValidateRange(120,3600)]
    [int]$Ttl = 900,
    [switch]$Once,
    [string]$InstallDirectory = (Join-Path $env:LOCALAPPDATA 'CognitiveCore/managed-codex')
)
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath($InstallDirectory)
$manifestPath = Join-Path $root 'installation.json'
$launcherPath = Join-Path $root 'managed-codex.ps1'

function Test-ManagedRelease {
    param([object]$Manifest)
    if ($Manifest.revision -notmatch '^[0-9a-f]{40}$') { throw 'Invalid managed release revision' }
    $release = Join-Path $root "releases/$($Manifest.revision)"
    if (@($Manifest.files.PSObject.Properties).Count -ne 4) { throw 'Incomplete managed release manifest' }
    if ((Get-FileHash -LiteralPath $Manifest.codex -Algorithm SHA256).Hash -ne $Manifest.codexSha256) {
        throw 'Installed Codex changed since this route was configured'
    }
    foreach ($file in $Manifest.files.PSObject.Properties) {
        if ($file.Name -notmatch '^tools/[a-z_]+\.py$') { throw 'Invalid managed release path' }
        $installed = Join-Path $release $file.Name
        if ((Get-FileHash -LiteralPath $installed -Algorithm SHA256).Hash -ne $file.Value) {
            throw "Managed release integrity check failed for $($file.Name)"
        }
    }
    return $release
}

if ($Command -eq 'install') {
    if ($Revision -notmatch '^[0-9a-f]{40}$' -or -not $Python -or -not $Codex) {
        throw 'Installation requires the exact Git revision and absolute Python and Codex executable paths'
    }
    if (-not [IO.Path]::IsPathFullyQualified($Python) -or -not [IO.Path]::IsPathFullyQualified($Codex)) {
        throw 'Python and Codex executable paths must be fully qualified'
    }
    $source = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
    $rootPrefix = $root.TrimEnd([IO.Path]::DirectorySeparatorChar) + [IO.Path]::DirectorySeparatorChar
    if ($source.StartsWith($rootPrefix,[StringComparison]::OrdinalIgnoreCase)) { throw 'Run installation from the source checkout' }
    $actual = git -C $source rev-parse HEAD
    if ($LASTEXITCODE -ne 0 -or $actual -ne $Revision) { throw 'Source revision differs from the requested revision' }
    $files = @('tools/codex_read_agent.py','tools/coordination_codex.py','tools/coordination_client.py','tools/coordination_worker.py')
    $changed = git -C $source status --porcelain -- @files deploy/managed-codex.ps1
    if ($LASTEXITCODE -ne 0 -or $changed) { throw 'Source launcher or runtime has uncommitted changes' }
    $manifest = [ordered]@{
        revision = $Revision
        python = (Resolve-Path -LiteralPath $Python).Path
        codex = (Resolve-Path -LiteralPath $Codex).Path
        codexSha256 = (Get-FileHash -LiteralPath $Codex -Algorithm SHA256).Hash
        files = [ordered]@{}
    }
    $release = Join-Path $root "releases/$Revision"
    New-Item -Path (Join-Path $release 'tools') -ItemType Directory -Force | Out-Null
    foreach ($file in $files) {
        $from = Join-Path $source $file
        $to = Join-Path $release $file
        $expected = (Get-FileHash -LiteralPath $from -Algorithm SHA256).Hash
        if (-not (Test-Path -LiteralPath $to)) { Copy-Item -LiteralPath $from -Destination $to }
        if ((Get-FileHash -LiteralPath $to -Algorithm SHA256).Hash -ne $expected) {
            throw "Existing managed release differs for $file"
        }
        $manifest.files[$file] = $expected
    }
    $temp = Join-Path $root ('installation-' + [guid]::NewGuid().ToString() + '.json')
    [IO.File]::WriteAllText($temp,($manifest | ConvertTo-Json -Depth 4))
    [IO.File]::Move($temp,$manifestPath,$true)
    if (-not (Test-Path -LiteralPath $launcherPath)) {
        Copy-Item -LiteralPath $PSCommandPath -Destination $launcherPath
    }
}

$effective = Get-Content -Raw -Encoding UTF8 -LiteralPath $manifestPath | ConvertFrom-Json
$moduleRoot = Test-ManagedRelease $effective
if ($Command -in @('install','status')) {
    [pscustomobject]@{
        revision = $effective.revision
        launcher = $launcherPath
        stateDir = Join-Path $root 'state'
        authorizedCredentialPresent = [bool]($env:COGCORE_COORD_API_KEY -or $env:COGCORE_API_KEY)
    }
    return
}
if ($Command -ne 'serve' -and $Id -notmatch '^[a-fA-F0-9-]{36}$') { throw 'Supply the exact UUID required by this command' }
if (-not $env:COGCORE_COORD_AGENT_ID -or -not ($env:COGCORE_COORD_API_KEY -or $env:COGCORE_API_KEY)) {
    throw 'Start the managed route from the existing authorized Core operator environment'
}
if (-not $env:COGCORE_COORD_API_URL) { $env:COGCORE_COORD_API_URL = 'https://mcp.me-ai.ru' }
$project = if ($env:COGCORE_COORD_PROJECT) { $env:COGCORE_COORD_PROJECT } else { 'cognitive_core' }
$arguments = @('-B','-m','tools.coordination_codex','--state-dir',(Join-Path $root 'state'),
               '--codex',$effective.codex,'--agent',$env:COGCORE_COORD_AGENT_ID,'--project',$project,$Command)
if ($Command -ne 'serve') { $arguments += $Id }
if ($Command -eq 'serve' -and $Once) { $arguments += '--once' }
if ($Command -eq 'allocate') { $arguments += @('--ttl',$Ttl) }
Push-Location -LiteralPath $moduleRoot
try {
    & $effective.python @arguments
    $result = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $result
