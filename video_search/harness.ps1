# Load the local search server for one Harness invocation only.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$folder = Join-Path $root '.state/video-search'
if (-not (Test-Path -LiteralPath (Join-Path $folder 'search.db'))) {
    throw 'Run python -B video_search/build_index.py first.'
}
$patch = Join-Path $folder 'weimingzi-mcp.patch.yml'
$server = @{
    id = 'weimingzi-search'
    name = '@deepseek-ai/dsh-mcp-client'
    config = @{
        transport = 'stdio'
        serverName = 'weimingzi'
        command = (Get-Command python -CommandType Application | Select-Object -First 1).Source
        args = @('-B', (Join-Path $PSScriptRoot 'server.py'))
        failOnStartupError = $true
    }
}
ConvertTo-Json -InputObject @(@{insert = @($server)}) -Depth 8 |
    Set-Content -LiteralPath $patch -Encoding utf8
dsh headless --patch $patch @args
exit $LASTEXITCODE
