<#
.SYNOPSIS
  Interactive model training: optionally pulls more price history, trains a candidate,
  shows how it did against the baseline, and asks before activating it.

.EXAMPLE
  .\train-model.bat              (from the repo root, or double-click it)
  .\scripts\train-model.ps1
#>

$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)

# ---------------------------------------------------------------- helpers

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host "== $Text ==" -ForegroundColor Cyan
}

function Read-YesNo([string]$Question, [bool]$Default) {
    $hint = if ($Default) { '[Y/n]' } else { '[y/N]' }
    while ($true) {
        $answer = (Read-Host "$Question $hint").Trim().ToLower()
        if ($answer -eq '') { return $Default }
        if ($answer -in @('y', 'yes')) { return $true }
        if ($answer -in @('n', 'no')) { return $false }
        Write-Host '  Please answer y or n.' -ForegroundColor Yellow
    }
}

function Read-Default([string]$Question, [string]$Default) {
    $answer = (Read-Host "$Question [$Default]").Trim()
    if ($answer -eq '') { return $Default }
    return $answer
}

function Read-Int([string]$Question, [int]$Default, [int]$Min, [int]$Max) {
    while ($true) {
        $raw = Read-Default $Question "$Default"
        $value = 0
        if ([int]::TryParse($raw, [ref]$value) -and $value -ge $Min -and $value -le $Max) {
            return $value
        }
        Write-Host "  Enter a whole number from $Min to $Max." -ForegroundColor Yellow
    }
}

function Read-Choice([string]$Question, [string[]]$Options) {
    for ($i = 0; $i -lt $Options.Count; $i++) {
        Write-Host ("  {0}) {1}" -f ($i + 1), $Options[$i])
    }
    return (Read-Int $Question 1 1 $Options.Count)
}

# Runs an app.cli command. Logs go to the console (stderr); the JSON result on stdout is
# parsed and returned. Throws if the command fails.
function Invoke-Cli([string[]]$CliArgs) {
    $stdout = & uv run python -m app.cli @CliArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed (exit $LASTEXITCODE): app.cli $($CliArgs -join ' ')"
    }
    $text = ($stdout | Out-String).Trim()
    if ($text -eq '') { return $null }
    # The leading comma keeps an empty or one-item JSON array an array.
    return , ($text | ConvertFrom-Json)
}

function Format-Number($Value) {
    if ($null -eq $Value) { return '-' }
    return ('{0:N4}' -f [double]$Value)
}

function Show-Models($Models) {
    if (-not $Models -or @($Models).Count -eq 0) {
        Write-Host '  No trained models yet. Forecasts come from the baseline.'
        return
    }
    @($Models) | ForEach-Object {
        $gates = if ($null -eq $_.gates_passed) { '?' } elseif ($_.gates_passed) { 'passed' } else { 'failed' }
        [pscustomobject]@{ Version = $_.version; Status = $_.status; Gates = $gates; Created = $_.created_at }
    } | Format-Table -AutoSize | Out-Host
}

function Show-Gates($Gates) {
    if (-not $Gates) { Write-Host '  No gate results reported.'; return }
    $Gates.checks | ForEach-Object {
        [pscustomobject]@{
            Check     = $_.name
            Result    = if ($_.passed) { 'PASS' } else { 'FAIL' }
            Candidate = Format-Number $_.candidate
            Baseline  = Format-Number $_.baseline
        }
    } | Format-Table -AutoSize | Out-Host
    $failed = @($Gates.checks | Where-Object { -not $_.passed })
    foreach ($check in $failed) {
        Write-Host ("  {0}: {1}" -f $check.name, $check.rule) -ForegroundColor Yellow
    }
}

# ---------------------------------------------------------------- preflight

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host 'uv is not installed or not on PATH. Install it from https://docs.astral.sh/uv/' -ForegroundColor Red
    exit 1
}

Write-Host ''
Write-Host 'Steam4Caster model training' -ForegroundColor Green
Write-Host 'Lower Brier, log loss and ECE are better. Nothing goes live without your OK.'

Write-Step 'Checking the database'
try {
    $models = Invoke-Cli @('list-models')
} catch {
    Write-Host "  Could not reach the database: $($_.Exception.Message)" -ForegroundColor Yellow
    if (Read-YesNo 'Start Postgres and Redis with Docker now?' $true) {
        docker compose up -d postgres redis
        if ($LASTEXITCODE -ne 0) { Write-Host 'docker compose failed.' -ForegroundColor Red; exit 1 }
        Write-Host '  Waiting for Postgres to accept connections...'
        $reached = $false
        for ($i = 0; $i -lt 10 -and -not $reached; $i++) {
            Start-Sleep -Seconds 3
            try { $models = Invoke-Cli @('list-models'); $reached = $true } catch { }
        }
        if (-not $reached) {
            Write-Host 'Still cannot reach the database. Check your .env and docker.' -ForegroundColor Red
            exit 1
        }
        Write-Host '  Tip: if this is a fresh database, run: uv run alembic upgrade head'
    } else {
        exit 1
    }
}
Write-Host '  Current models:'
Show-Models $models

# ---------------------------------------------------------------- menu

$action = Read-Choice 'What do you want to do?' @(
    'Train a new model',
    'Activate an existing candidate',
    'Roll back to the previous model (or the baseline)',
    'Quit'
)

if ($action -eq 4) { exit 0 }

if ($action -eq 3) {
    if (Read-YesNo 'Retire the active model and restore the previous one?' $false) {
        $result = Invoke-Cli @('rollback')
        Write-Host "  Active now: $($result.active)" -ForegroundColor Green
    }
    exit 0
}

$version = $null
$gatesPassed = $false

if ($action -eq 2) {
    $candidates = @($models | Where-Object { $_.status -ne 'active' })
    if ($candidates.Count -eq 0) { Write-Host '  No candidates to activate.'; exit 0 }
    $pick = Read-Choice 'Which one?' @($candidates | ForEach-Object {
        $g = if ($_.gates_passed) { 'gates passed' } else { 'gates FAILED' }
        "$($_.version)  ($($_.status), $g)"
    })
    $version = $candidates[$pick - 1].version
    $gatesPassed = [bool]$candidates[$pick - 1].gates_passed
} else {
    # ------------------------------------------------------------ 1. history
    Write-Step 'Step 1: price history'
    Write-Host '  More history usually means a better model. Already-finished games are skipped.'
    $history = Read-Choice 'Fetch more history first?' @(
        'No, train on what is stored',
        'Yes, the most popular games on the store (good for a broad training set)',
        'Yes, only games people are watching'
    )
    if ($history -eq 2) {
        $count = Read-Int 'How many popular games?' 300 1 5000
        $countries = (Read-Default 'Which countries (comma-separated)?' 'US,IN').ToUpper().Replace(' ', '')
        $pace = Read-Default 'Seconds between provider calls (raise it if you hit rate limits)' '0.35'
        Write-Host '  This can take a while. Ctrl+C is safe; re-running picks up where it stopped.'
        $result = Invoke-Cli @('backfill-popular', '--count', "$count", '--countries', $countries, '--pace', $pace)
        $result | Format-List | Out-Host
    } elseif ($history -eq 3) {
        $countries = (Read-Default 'Which countries (comma-separated)?' 'IN').ToUpper().Replace(' ', '')
        $full = Read-YesNo 'Re-read the full history instead of just what is new?' $false
        foreach ($country in $countries.Split(',') | Where-Object { $_ }) {
            Write-Host "  Backfilling watched games for $country..."
            $cliArgs = @('backfill', '--country', $country, '--watched')
            if ($full) { $cliArgs += '--full' }
            $rows = Invoke-Cli $cliArgs
            Write-Host ("  {0} games processed." -f @($rows).Count)
        }
    }

    # ------------------------------------------------------------ 2. baseline
    if (Read-YesNo 'Score the baseline on its own first? (training compares against it anyway)' $false) {
        Write-Step 'Baseline evaluation'
        Invoke-Cli @('evaluate-baseline') | ConvertTo-Json -Depth 6 | Out-Host
    }

    # ------------------------------------------------------------ 3. train
    Write-Step 'Step 2: training a candidate'
    $trained = Invoke-Cli @('train')
    if (-not $trained.trained) {
        Write-Host "  Training did not run: $($trained.reason)" -ForegroundColor Yellow
        Write-Host '  Fetch more history (step 1) and try again.'
        exit 1
    }
    $version = $trained.version
    $gatesPassed = [bool]$trained.gates.passed
    Write-Host "  Trained $version" -ForegroundColor Green
    Write-Host ''
    Write-Host '  Checks against the baseline:'
    Show-Gates $trained.gates
}

# ---------------------------------------------------------------- 4. activate
Write-Step 'Step 3: going live'
Write-Host '  Note: the scorecard tracks each model separately, so a newly activated model'
Write-Host '  starts at 0 scored forecasts. Its first 7-day results appear after a week.'

if ($gatesPassed) {
    if (Read-YesNo "Activate $version now?" $true) {
        $result = Invoke-Cli @('activate', $version)
        if ($result.activated) {
            Write-Host "  $version is live. Run this again and pick roll back to undo." -ForegroundColor Green
        } else {
            Write-Host "  Activation refused: $($result.reason)" -ForegroundColor Red
        }
    } else {
        Write-Host "  Left as a candidate. Run this again and pick 'Activate' when you are ready."
    }
} else {
    Write-Host "  $version did NOT beat the baseline on every check, so it stays a candidate." -ForegroundColor Yellow
    Write-Host '  Forcing it live is not recommended: forecasts would likely get worse.'
    if (Read-YesNo 'Force it live anyway?' $false) {
        if (Read-YesNo 'Are you sure?' $false) {
            $result = Invoke-Cli @('activate', $version, '--force')
            if ($result.activated) { Write-Host "  $version is live (forced)." -ForegroundColor Yellow }
            else { Write-Host "  Activation refused: $($result.reason)" -ForegroundColor Red }
        }
    }
}
