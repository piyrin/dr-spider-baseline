param(
    [string] $BuildRoot = 'runs/course-dynamic/build',
    [string] $MavenRepository = 'runs/week-20261130-course-engine/maven-repository',
    [string] $JavaHome = 'D:/IntelliJ-IDEA/jbr',
    [switch] $Online
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$config = Join-Path $root '.local/task2-rsi-data/spring-boot'
$checkout = Join-Path $root '.local/upstream/checkouts/rsi-data-spring-boot'
$engine = Join-Path $root '.local/upstream/checkouts/rsi-flow'
$build = if ([IO.Path]::IsPathRooted($BuildRoot)) { [IO.Path]::GetFullPath($BuildRoot) } else { [IO.Path]::GetFullPath((Join-Path $root $BuildRoot)) }
$repo = if ([IO.Path]::IsPathRooted($MavenRepository)) { [IO.Path]::GetFullPath($MavenRepository) } else { [IO.Path]::GetFullPath((Join-Path $root $MavenRepository)) }
$backend = Join-Path $build 'backend'
$backendCommit = git -C $checkout rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw 'Missing the official dev_examples checkout' }
$engineCommit = git -C $engine rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw 'Missing the official dev_rsi checkout' }
$engineJar = Join-Path $repo 'cc/eamon/open/flow-core/0.4.14/flow-core-0.4.14.jar'
if (!(Test-Path -LiteralPath $engineJar -PathType Leaf)) { throw 'Build and install dev_rsi into the isolated Maven repository first' }

New-Item -ItemType Directory -Force -Path $build | Out-Null
$receipt = Join-Path $build 'source-commit.txt'
if ((Test-Path -LiteralPath $receipt) -and (Get-Content -LiteralPath $receipt -Raw).Trim() -ne $backendCommit) {
    throw 'The build directory belongs to another backend commit. Choose a new BuildRoot.'
}
New-Item -ItemType Directory -Force -Path $backend | Out-Null
$prefix = $backend.Replace('\', '/') + '/'
git -C $checkout checkout-index --all --force "--prefix=$prefix"
if ($LASTEXITCODE -ne 0) { throw 'Could not export the course backend source' }
[IO.File]::WriteAllText($receipt, $backendCommit)
$module = Join-Path $backend 'core-flow/src/main'
$overlay = Join-Path $PSScriptRoot 'spring/dynamic'
Copy-Item -LiteralPath "$overlay/CourseDynamicFlows.java" -Destination "$module/java/com/horsecoder/common/whuTalent/core/flow/Run/code/"
Copy-Item -Path "$overlay/resources/*" -Destination "$module/resources/" -Recurse -Force

$python = Join-Path $root '.venv/Scripts/python.exe'
& $python -B -X utf8 "$PSScriptRoot/prepare_course_dynamic.py" "$build/dataset"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$env:JAVA_HOME = $JavaHome
$maven = Join-Path $config 'runtime/apache-maven-3.9.16/bin/mvn.cmd'
$arguments = @('-B','-ntp','-s',"$config/settings.xml", "-Dmaven.repo.local=$repo", '-Dmaven.test.skip=true',
    '-f', "$backend/pom.xml", '-pl', 'core-starter', '-am', 'package')
if (!$Online) { $arguments = @('-o') + $arguments }
& $maven @arguments *> "$build/build.log"
$code = $LASTEXITCODE
Get-Content -LiteralPath "$build/build.log" -Tail 28
if ($code -ne 0) { exit $code }
$jar = Join-Path $backend 'core-starter/target/core-starter-1.0.0-executable.jar'
$verification = @'
import hashlib, io, sys, zipfile
from pathlib import Path
engine, backend = map(Path, sys.argv[1:])
data = engine.read_bytes()
with zipfile.ZipFile(backend) as outer:
    assert outer.read('BOOT-INF/lib/flow-core-0.4.14.jar') == data
with zipfile.ZipFile(io.BytesIO(data)) as checked:
    api = checked.read('cc/eamon/open/flow/core/FlowEngine.class')
    assert b'addFlow' in api and b'getFlows' in api
print(hashlib.sha256(data).hexdigest())
'@
$hash = $verification | & $python -B -X utf8 - $engineJar $jar
if ($LASTEXITCODE -ne 0) { throw 'Packaged flow-core does not match the addFlow build' }
$metadata = [ordered]@{backend_commit=$backendCommit; engine_commit=$engineCommit; engine_sha256=$hash;
    backend_sha256=(Get-FileHash -LiteralPath $jar -Algorithm SHA256).Hash.ToLowerInvariant()}
[IO.File]::WriteAllText("$build/build.json", (ConvertTo-Json $metadata), [Text.UTF8Encoding]::new($false))
Write-Output "Built course backend with engine SHA-256 $hash"
