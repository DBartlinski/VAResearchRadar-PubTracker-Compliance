# Weekly refresh: download the latest VARR database, rebuild the dashboard data from it and the newest
# PubTracker export in "PubTracker Export/", then commit and push so GitHub Pages republishes.
# Run by the "PubTracker Compliance-VARR weekly refresh" scheduled task (see README); safe to run by hand.
# Output is appended to weekly_refresh.log.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
Start-Transcript -Path (Join-Path $PSScriptRoot "weekly_refresh.log") -Append | Out-Null
try {
    Write-Host "=== Weekly refresh started $(Get-Date -Format 'yyyy-MM-dd HH:mm') ==="

    git pull --ff-only
    if ($LASTEXITCODE) { throw "git pull failed" }

    $db = Join-Path ([IO.Path]::GetTempPath()) "vadaily.db"
    Invoke-WebRequest -Uri "https://raw.githubusercontent.com/DBartlinski/VAResearchRadar/main/data/vadaily.db" `
        -OutFile $db -UseBasicParsing
    if ((Get-Item $db).Length -lt 1MB) { throw "Downloaded VARR database looks incomplete" }

    $newest = Get-ChildItem "PubTracker Export" -Filter "submissionlist*" | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    Write-Host "Newest PubTracker export: $($newest.Name) ($($newest.LastWriteTime.ToString('yyyy-MM-dd')))"
    if ($newest.LastWriteTime -lt (Get-Date).AddDays(-14)) {
        Write-Warning "PubTracker export is more than 14 days old; compliance percentages use that older export."
    }

    & (Join-Path $PSScriptRoot "refresh.ps1") -Db $db

    git add data/crossref_print_dates.json data/pubmed_issue_dates.json docs/data docs/fiscal_years.js
    git diff --cached --quiet
    if ($LASTEXITCODE -eq 0) {
        Write-Host "No data changes to publish."
    } else {
        git commit -m "Weekly data refresh" -m "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>"
        if ($LASTEXITCODE) { throw "git commit failed" }
        git push
        if ($LASTEXITCODE) { throw "git push failed" }
        Write-Host "Pushed; GitHub Pages will redeploy."
    }
    Remove-Item $db -ErrorAction SilentlyContinue
} catch {
    Write-Error $_
    exit 1
} finally {
    Stop-Transcript | Out-Null
}
