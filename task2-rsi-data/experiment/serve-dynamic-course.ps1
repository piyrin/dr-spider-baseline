param(
    [string] $BuildRoot = 'runs/course-dynamic/build',
    [string] $OutputRoot,
    [string] $JavaHome = 'D:/IntelliJ-IDEA/jbr',
    [ValidateRange(1, 65535)] [int] $Port = 30846
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$python = Join-Path $root '.venv/Scripts/python.exe'
$arguments = @('-B', '-X', 'utf8', "$PSScriptRoot/run_course_dynamic.py",
    '--build', [IO.Path]::GetFullPath($BuildRoot, $root), '--java', (Join-Path $JavaHome 'bin/java.exe'),
    '--serve-port', $Port)
if ($OutputRoot) { $arguments += @('--output', [IO.Path]::GetFullPath($OutputRoot, $root)) }
& $python @arguments
exit $LASTEXITCODE
