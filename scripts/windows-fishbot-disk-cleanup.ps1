param(
    [string]$DeploymentRoot = 'C:\FishBotPredeploy20261112',
    [string]$MigrationRoot = 'C:\FishBotMigration20261110',
    [ValidateRange(1,60)][int]$FreeTargetGiB=30,
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
# Only descend through ordinary directories, including all profile ancestors.
function Test-CleanupDirectory([string]$Path) {
    $dir = [IO.DirectoryInfo]::new($Path)
    while ($null -ne $dir) {
        if (-not $dir.Exists -or ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return $false }
        $dir = $dir.Parent
    }
    return $true
}

function Get-ProtocolLogRules([string]$BotsRoot) {
    if (-not (Test-CleanupDirectory $BotsRoot)) { return }
    foreach ($bot in [IO.DirectoryInfo]::new($BotsRoot).EnumerateDirectories()) {
        if ($bot.Name -notmatch '^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$' -or
            ($bot.Attributes -band [IO.FileAttributes]::ReparsePoint)) { continue }
        foreach ($relative in 'qq\profile','llbot\qq\profile') {
            $profileRoot = Join-Path $bot.FullName $relative
            if (-not (Test-CleanupDirectory $profileRoot)) { continue }
            @{Root=(Join-Path $profileRoot 'nt_qq\global\nt_data\Log\log'); Pattern='^prelogin-log_\d{4}-\d{2}-\d{2}-\d{2}(?:_\d+)?\.qqxlog$'; Keep=1; Since=$week}
            foreach ($account in [IO.DirectoryInfo]::new($profileRoot).EnumerateDirectories()) {
                if ($account.Name -match '^\d{5,20}$' -and -not ($account.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                    @{Root=(Join-Path $account.FullName 'nt_qq\nt_data\log'); Pattern='^qq-log_\d{4}-\d{2}-\d{2}-\d{2}(?:_\d+)?\.qqxlog$'; Keep=1; Since=$week}
                }
            }
        }
    }
}

function Get-CompletedRelease($Job) {
    $receipt = Join-Path $Job.FullName 'result.json'
    $spec = Join-Path $Job.FullName 'release.json'
    foreach ($path in $receipt,$spec) {
        $file = [IO.FileInfo]::new($path)
        if (-not $file.Exists -or ($file.Attributes -band [IO.FileAttributes]::ReparsePoint)) { return }
    }
    if (Test-Path -LiteralPath (Join-Path $Job.FullName 'failure.json')) { return }
    try {
        $result = Get-Content -LiteralPath $receipt -Raw -Encoding UTF8 | ConvertFrom-Json
        $release = Get-Content -LiteralPath $spec -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($result.ok -is [bool] -and $result.ok -and $result.proof.runtimeApplied -is [bool] -and $result.proof.runtimeApplied -and
            $release.commit -match '^[a-f0-9]{40}$' -and $release.commit -eq $result.commit -and
            $release.archiveSha256 -match '^[a-f0-9]{64}$') {
            [pscustomobject]@{Job=$Job; Commit=$release.commit; Hash=$release.archiveSha256; At=[IO.File]::GetLastWriteTimeUtc($receipt)}
        }
    } catch { return }
}

$DeploymentRoot = [IO.Path]::GetFullPath($DeploymentRoot)
if (-not $PSBoundParameters.ContainsKey('MigrationRoot') -and $DeploymentRoot -ne 'C:\FishBotPredeploy20261112') {
    $MigrationRoot = Join-Path $DeploymentRoot 'migration'
}
$MigrationRoot = [IO.Path]::GetFullPath($MigrationRoot)
if (-not (Test-CleanupDirectory $DeploymentRoot)) { throw 'Invalid deployment root' }
$config = Join-Path $DeploymentRoot 'mobile-private-config.json'
if (-not (Test-Path -LiteralPath $config)) { $config = Join-Path $DeploymentRoot 'mobile-agent-trial-config.json' }
$live = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
$sources = @($live.sourceRoot,$live.dataRoot,$live.stateRoot,$live.postgresData,$live.postgresBin,$live.node,$live.python)
if (@($sources | Where-Object { -not $_ -or -not [IO.Path]::IsPathRooted($_) }).Count) {throw 'Unverified production paths'}
$mutex = [Threading.Mutex]::new($false,'Global\FishBotDiskCleanup')
try { $acquired = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $acquired = $true }
if (-not $acquired) {
    $mutex.Dispose()
    [pscustomobject]@{Applied=$false; Skipped='already-running'} | ConvertTo-Json -Compress
    return
}
try {
    # A running deploy is allowed to finish before its input artifacts are pruned.
    $processes = @(Get-CimInstance Win32_Process | Where-Object ProcessId -ne $PID | ForEach-Object {
        "$($_.ExecutablePath) $($_.CommandLine)"
    })
    $actions = @(Get-ScheduledTask -TaskName 'FishBot*' | Where-Object State -ne 'Disabled' | ForEach-Object {
        foreach ($action in $_.Actions) { "$($action.Execute) $($action.Arguments) $($action.WorkingDirectory)" }
    })
    $references = ($sources + $processes + $actions) -join "`n"
    $references = $references.Replace('/','\')
    $stalePackage = [DateTime]::UtcNow.AddHours(-12)
    $week = [DateTime]::UtcNow.AddDays(-7)
    $files = @(
        @{Root=$DeploymentRoot; Since=$stalePackage; Pattern='^(?:dsh-(?:final|four|reminder|runtime|source)|release-delta)-[a-f0-9]{7,40}\.tar\.gz$|^mobile-ui-web\.tar\.gz$'}
        @{Root=(Join-Path $DeploymentRoot 'control'); Since=$week; Pattern='^validation-[a-z][a-z0-9_.-]*\.log$'}
        @{Root=$MigrationRoot; Since=$week; Pattern='^(?:postgresql\.zip|NapCat\.Shell\.Windows\.Node\.zip|preflight-source\.tar\.gz|runtime-(?:essential-objects|precopy)\.tar\.gz|ffmpeg-9\.0\.2-essentials_build\.7z|release-delta-[a-f0-9]{7,40}\.tar\.gz)$'}
    )
    $drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($DeploymentRoot))
    $before = $drive.AvailableFreeSpace
    $removed = 0
    $failed = 0
    $eligible = 0
    $bytes = 0L
    $treeEligible = 0
    $treeRemoved = 0
    $treeFailure = @()
    $control = Join-Path $DeploymentRoot 'control'
    $jobs = @()
    $releaseDirs = @()
    if (Test-CleanupDirectory $control) {
        $releaseDirs = @(Get-ChildItem -LiteralPath $control -Directory | Where-Object {
            -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)
        })
        $jobs = @($releaseDirs | Where-Object {
            $_.Name -match '^(?:[a-z][a-z0-9-]*-20\d{6}(?:-[vr]\d+)?|platform-referral-[a-f0-9]{7}|referral-activation-[a-f0-9]{7})$'
        })
    }
    # Keep the running version and the latest three successful releases. A failed
    # or unrelated task must never push a real rollback out of the retention set.
    $expired = @{}
    $manifest = Join-Path $live.sourceRoot 'dist-server\build.json'
    if (Test-Path -LiteralPath $manifest -PathType Leaf) {
        $currentCommit = (Get-Content -LiteralPath $manifest -Raw -Encoding UTF8 | ConvertFrom-Json).gitCommit
        if ($currentCommit -match '^[a-f0-9]{40}$') {
            # Archive eligibility follows verified deployment receipts, not job naming.
            # General scratch cleanup stays restricted to known job directories.
            $receipts = @($releaseDirs | ForEach-Object { Get-CompletedRelease $_ } | Sort-Object At -Descending)
            $keepCommits = @($receipts | Where-Object Commit -ne $currentCommit | Select-Object -ExpandProperty Commit -Unique | Select-Object -First 3)
            foreach ($item in $receipts) {
                if ($item.Commit -eq $currentCommit -or $item.Commit -in $keepCommits -or $item.At -ge $week -or $item.Job.LastWriteTimeUtc -ge $week -or
                    $references.IndexOf($item.Job.FullName,[StringComparison]::OrdinalIgnoreCase) -ge 0) { continue }
                if (-not [IO.File]::Exists((Join-Path $item.Job.FullName 'release.zip'))) {
                    $expired[$item.Job.FullName] = $true
                }
                $files += @{Root=$item.Job.FullName; Pattern='^release\.zip$'; Since=$week; Hash=$item.Hash}
            }
        }
    }
    if ([IO.Path]::GetFullPath($live.dataRoot).TrimEnd('\') -eq (Join-Path $DeploymentRoot 'runtime')) {
        $files += @(Get-ProtocolLogRules (Join-Path $live.dataRoot 'bots'))
    }
    $logBytes = 0L
    $archiveBytes = 0L
    $removedBytes = 0L
    $busy = 0
    $mismatched = 0
    foreach ($rule in $files) {
        if (-not (Test-CleanupDirectory $rule.Root)) { continue }
        $root = [IO.DirectoryInfo]::new($rule.Root)
        $entries = @($root.EnumerateFiles() | Where-Object {
            $_.Name -match $rule.Pattern -and -not ($_.Attributes -band [IO.FileAttributes]::ReparsePoint)
        })
        if ($rule.Keep) {
            $entries = @($entries | Sort-Object LastWriteTimeUtc,Name -Descending | Select-Object -Skip $rule.Keep)
        }
        foreach ($entry in $entries) {
            if ($entry.LastWriteTimeUtc -ge $rule.Since) { continue }
            $target = [IO.Path]::GetFullPath($entry.FullName)
            if ([IO.Path]::GetDirectoryName($target) -ne $root.FullName -or
                $references.IndexOf($target,[StringComparison]::OrdinalIgnoreCase) -ge 0) { continue }
            $handle = $null
            try {
                $check = [IO.FileInfo]::new($target)
                if (-not (Test-CleanupDirectory $root.FullName) -or -not $check.Exists -or
                    ($check.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                    $check.Length -ne $entry.Length -or $check.LastWriteTimeUtc -ne $entry.LastWriteTimeUtc) { continue }
                # Deny concurrent reads/writes until deletion; never truncate an open QQ log.
                $share = if ($Apply) { [IO.FileShare]::Delete } else { [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete }
                $handle = [IO.File]::Open($target,'Open','Read',$share)
                if ($handle.Length -ne $entry.Length -or [IO.File]::GetLastWriteTimeUtc($target) -ne $entry.LastWriteTimeUtc) { continue }
                if ($rule.Hash) {
                    $sha = [Security.Cryptography.SHA256]::Create()
                    try { $digest = [BitConverter]::ToString($sha.ComputeHash($handle)).Replace('-','') }
                    finally { $sha.Dispose() }
                    if ($digest -ne $rule.Hash) { $mismatched++; continue }
                }
                $eligible++
                $bytes += $entry.Length
                if ($rule.Keep) { $logBytes += $entry.Length }
                if ($rule.Hash) { $archiveBytes += $entry.Length }
                if ($Apply) {
                    [IO.File]::Delete($target)
                    $removed++
                    $removedBytes += $entry.Length
                }
                if ($rule.Hash) { $expired[$root.FullName] = $true }
            } catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {
                continue
            } catch [IO.IOException] {
                if (($_.Exception.HResult -band 0xffff) -in 32,33) { $busy++ } else { $failed++ }
            } catch {
                $failed++
            } finally {
                if ($handle) { $handle.Dispose() }
            }
        }
    }
    if ($drive.AvailableFreeSpace -lt $FreeTargetGiB * 1GB) {
        $candidateDirs = [Collections.Generic.List[IO.DirectoryInfo]]::new()
        $staleStage = [DateTime]::UtcNow.AddHours(-24)
        $oldRollback = [DateTime]::UtcNow.AddDays(-3)
        if (Test-CleanupDirectory $control) {
            $rollbackJobs = @($jobs | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 3 -ExpandProperty FullName)
            foreach ($job in $jobs) {
                if ($job.LastWriteTimeUtc -ge $staleStage -or
                    $references.IndexOf($job.FullName,[StringComparison]::OrdinalIgnoreCase) -ge 0) {continue}
                if ($expired.ContainsKey($job.FullName)) {
                    $backup = [IO.DirectoryInfo]::new((Join-Path $job.FullName 'before-code'))
                    if ($backup.Exists -and $backup.LastWriteTimeUtc -lt $week) { $candidateDirs.Add($backup) }
                }
                # A staged runtime may still be needed to resume an incomplete release.
                $managed = (Test-Path -LiteralPath (Join-Path $job.FullName 'release.json')) -or
                    (Test-Path -LiteralPath (Join-Path $job.FullName 'result.json')) -or
                    (Test-Path -LiteralPath (Join-Path $job.FullName 'failure.json'))
                foreach ($piece in Get-ChildItem -LiteralPath $job.FullName -Directory) {
                    if ($managed -and $piece.Name -in @('stage','staged','backup','program-backup','source-backup') -and
                        -not $expired.ContainsKey($job.FullName)) {continue}
                    if (($piece.Name -in @('staged','stage','candidate-source','candidate','scratch','long-scratch','continuation-scratch','ffmpeg-parts') -and
                         $piece.LastWriteTimeUtc -lt $staleStage) -or
                        ($piece.Name -in @('backup','program-backup','source-backup') -and
                         $piece.LastWriteTimeUtc -lt $oldRollback -and $rollbackJobs -notcontains $job.FullName)) {
                        $candidateDirs.Add($piece)
                    }
                }
            }
            $sandbox = Join-Path $control 'test-temp'
            if (Test-Path -LiteralPath $sandbox -PathType Container) {
                $dir = Get-Item -LiteralPath $sandbox
                if ($dir.LastWriteTimeUtc -lt $oldRollback) {$candidateDirs.Add($dir)}
            }
        }
        foreach ($layout in @(@{Name='staged';Keep=0},@{Name='web-stages';Keep=2},@{Name='releases';Keep=1})) {
            $parent = Join-Path $DeploymentRoot $layout.Name
            if (-not (Test-Path -LiteralPath $parent -PathType Container)) {continue}
            $builds = @(Get-ChildItem -LiteralPath $parent -Directory | Where-Object {
                $_.Name -match '^[a-f0-9]{7,40}$' -and
                $references.IndexOf($_.FullName,[StringComparison]::OrdinalIgnoreCase) -lt 0
            } | Sort-Object LastWriteTimeUtc -Descending)
            foreach ($dir in ($builds | Select-Object -Skip $layout.Keep)) {
                if ($dir.LastWriteTimeUtc -lt $staleStage) {$candidateDirs.Add($dir)}
            }
        }
        foreach ($name in @('precopy-runtime','content-objects','napcat-preflight')) {
            $retired = Join-Path $MigrationRoot $name
            if (Test-Path -LiteralPath $retired -PathType Container) {
                $dir = Get-Item -LiteralPath $retired
                if ($dir.LastWriteTimeUtc -lt $week) {$candidateDirs.Add($dir)}
            }
        }
        $allowedParents = @($control,(Join-Path $DeploymentRoot 'staged'),(Join-Path $DeploymentRoot 'releases'),(Join-Path $DeploymentRoot 'web-stages'))
        $testRunName = '^(?:autonomous-(?:state|group|maintenance|coordinator)|execution-memory|shared-product|memory-native|autonomy-native|bilibili-maintenance)-[a-z0-9]{6}$'
        $testRoots = @()
        if ($DeploymentRoot -eq 'C:\FishBotPredeploy20261112') {
            $testRoots = @('C:\code\fish\qq-ai-saas\.local','C:\code\fish\baseline-check\.local')
        }
        foreach ($testRoot in $testRoots) {
            if (-not (Test-Path -LiteralPath $testRoot -PathType Container) -or
                $references.IndexOf($testRoot,[StringComparison]::OrdinalIgnoreCase) -ge 0) {continue}
            $allowedParents += $testRoot
            foreach ($dir in Get-ChildItem -LiteralPath $testRoot -Directory) {
                if ($dir.Name -match $testRunName -and $dir.LastWriteTimeUtc -lt $oldRollback) {$candidateDirs.Add($dir)}
            }
        }
        $protected = @($sources | ForEach-Object {[IO.Path]::GetFullPath($_)})
        foreach ($entry in $candidateDirs) {
            if ($Apply -and $drive.AvailableFreeSpace -ge $FreeTargetGiB * 1GB) {break}
            $path = [IO.Path]::GetFullPath($entry.FullName)
            $owner = @($allowedParents | Where-Object {$path.StartsWith($_.TrimEnd('\') + '\',[StringComparison]::OrdinalIgnoreCase)} | Select-Object -First 1)
            if (-not $owner -and $path -in @((Join-Path $MigrationRoot 'precopy-runtime'),(Join-Path $MigrationRoot 'content-objects'),(Join-Path $MigrationRoot 'napcat-preflight'))) {
                $owner = @($MigrationRoot)
            }
            if (-not $owner -or $references.IndexOf($path,[StringComparison]::OrdinalIgnoreCase) -ge 0 -or
                @($protected | Where-Object {$_ -eq $path -or $_.StartsWith($path + '\',[StringComparison]::OrdinalIgnoreCase)}).Count) {continue}
            if (-not (Test-CleanupDirectory $path) -or (Get-Item -LiteralPath $path).LastWriteTimeUtc -ne $entry.LastWriteTimeUtc) {continue}
            $treeEligible++
            if ($Apply) {
                try {
                    # Directory.Delete removes junctions as links and never walks their targets.
                    [IO.Directory]::Delete($path,$true)
                    $treeRemoved++
                } catch {
                    $treeFailure += [pscustomobject]@{Name=$entry.Name;Parent=$entry.Parent.Name;Error=$_.Exception.GetType().Name}
                    $failed++
                }
            }
        }
    }
    $after = $drive.AvailableFreeSpace
    $result = [ordered]@{ At=[DateTime]::UtcNow.ToString('o'); Applied=[bool]$Apply; Eligible=$eligible;
        ProtocolLogEligibleBytes=$logBytes; ReleaseArchiveEligibleBytes=$archiveBytes; BusyFiles=$busy; ArchiveMismatches=$mismatched;
        RemovedFileBytes=$removedBytes; FreeDeltaBytes=($after-$before); TargetMet=($after -ge $FreeTargetGiB * 1GB);
        EligibleBytes=$bytes; Removed=$removed; TreeEligible=$treeEligible; TreeRemoved=$treeRemoved;
        TreeFailures=$treeFailure; Failed=$failed; FreeTargetGiB=$FreeTargetGiB; FreeBefore=$before; FreeAfter=$after;
        TargetShortfallBytes=[math]::Max(0L,($FreeTargetGiB * 1GB) - $after) }
    $result | ConvertTo-Json -Compress
    if ($Apply) {
        $status = Join-Path $DeploymentRoot 'ops\maintenance\cleanup-status.json'
        foreach ($dir in (Join-Path $DeploymentRoot 'ops'),[IO.Path]::GetDirectoryName($status)) {
            if (-not [IO.Directory]::Exists($dir)) { [IO.Directory]::CreateDirectory($dir) | Out-Null }
            if (-not (Test-CleanupDirectory $dir)) { throw 'Invalid maintenance directory' }
        }
        $partial = "$status.$([guid]::NewGuid().ToString('N')).new"
        $result | ConvertTo-Json -Compress | Set-Content -LiteralPath $partial -Encoding ascii
        if (Test-Path -LiteralPath $status) {
            [IO.File]::Replace($partial,$status,"$partial.previous")
            [IO.File]::Delete("$partial.previous")
        } else {[IO.File]::Move($partial,$status)}
    }
    if ($failed) { exit 1 }
} finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
