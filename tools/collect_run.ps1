param(
  [string]$Container = "halden-final",
  [string]$SourceDataPath = "/app/data",
  [string]$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path,
  [switch]$WhatIf
)

$ErrorActionPreference = "Stop"

function Fail($msg) {
  Write-Error $msg
  exit 1
}

function Info($msg) {
  Write-Host "[collect_run] $msg"
}

# (a) sanity: container must be running (skip docker check in WhatIf dry mode only when explicitly requested? No - still check)
if (-not $WhatIf) {
  $running = $null
  try {
    $running = docker inspect -f "{{.State.Running}}" $Container 2>$null
  } catch {
    $running = $null
  }
  if ($LASTEXITCODE -ne 0 -or "$running".Trim().ToLower() -ne "true") {
    Fail "Container '$Container' is not running. Start it first (docker ps) and retry."
  }
} else {
  Info "WhatIf: would check that container '$Container' is running."
}

$targets = @("ledger", "conversations", "deliveries", "products")

# Ensure destination repo folders exist (do not delete anything already there)
foreach ($name in $targets) {
  $dest = Join-Path $RepoRoot $name
  if (-not (Test-Path $dest)) {
    if ($WhatIf) {
      Info "WhatIf: would create missing destination folder $dest"
    } else {
      New-Item -ItemType Directory -Force -Path $dest | Out-Null
      Info "Created destination folder $dest"
    }
  }
}

# (a) copy folders out of the running container into matching repo folders.
# Never copy secret.txt, harness.db/SQLite store, or capture.jsonl into the repo.
foreach ($name in $targets) {
  $src = "${Container}:${SourceDataPath}/$name"
  $dest = Join-Path $RepoRoot $name

  if ($WhatIf) {
    Info "WhatIf: would verify source exists: $src"
    Info "WhatIf: would docker cp '$src/.' '$dest/' (merge, no deletions)"
    continue
  }

  # check folder exists in container
  docker exec $Container sh -lc "test -d '$SourceDataPath/$name'" 2>$null
  if ($LASTEXITCODE -ne 0) {
    Fail "Required folder missing in container: $SourceDataPath/$name (container '$Container')."
  }

  # copy contents, preserving/merging into existing repo folder
  Info "Copying $src -> $dest"
  docker cp "$src/." "$dest/"
  if ($LASTEXITCODE -ne 0) {
    Fail "docker cp failed for $src"
  }
}

# Safety check: refuse/clean if forbidden files were ever placed in repo destinations by mistake.
$forbidden = @(
  (Join-Path $RepoRoot "data\secret.txt"),
  (Join-Path $RepoRoot "data\harness.db"),
  (Join-Path $RepoRoot "data\capture.jsonl"),
  (Join-Path $RepoRoot "ledger\harness.db"),
  (Join-Path $RepoRoot "ledger\capture.jsonl")
)
foreach ($f in $forbidden) {
  if (Test-Path $f) {
    Fail "Forbidden file present in repo path (must not be copied): $f"
  }
}

# (b) explicit note: we never copy secret/store/capture.
Info "Skipped by design: data/secret.txt, SQLite store (harness.db), data/capture.jsonl"

# (c) run make_records.py
$makeRecords = Join-Path $RepoRoot "tools\make_records.py"
if (-not (Test-Path $makeRecords)) {
  Fail "Missing tools/make_records.py at $makeRecords"
}
if ($WhatIf) {
  Info "WhatIf: would run: py $makeRecords"
} else {
  Info "Running: py tools/make_records.py"
  Push-Location $RepoRoot
  try {
    & py $makeRecords
    if ($LASTEXITCODE -ne 0) { Fail "make_records.py failed with exit code $LASTEXITCODE" }
  } finally {
    Pop-Location
  }
}

# (d) show git status
if ($WhatIf) {
  Info "WhatIf: would run: git status --short"
} else {
  Info "git status --short:"
  Push-Location $RepoRoot
  try {
    & git status --short
    if ($LASTEXITCODE -ne 0) { Fail "git status failed with exit code $LASTEXITCODE" }
  } finally {
    Pop-Location
  }
}

Info "Done."
