<#
 export_calendar.ps1 - dump the next N weeks of the Outlook calendar to a JSON file (Windows PowerShell 5.1).
 Uses the Outlook COM object only (no network). Leaves out meeting bodies and Teams / meeting links.

 Run:   powershell -ExecutionPolicy Bypass -File .\export_calendar.ps1
 Opts:  -Weeks 4   -OutDir <folder, default = folder of this script>
 Output: calendar_export_YYYYMMDD.json  (YYYYMMDD = today). Encrypt it with index.html, paste into Miro.
 Outlook is closed again at the end ONLY if this script had to start it.
#>
param(
    [int]$Weeks = 4,
    [string]$OutDir = $PSScriptRoot
)
$ErrorActionPreference = 'Stop'
if (-not $OutDir) { $OutDir = (Get-Location).Path }

function Clean-Text([string]$s) {
    if ($null -eq $s) { return '' }
    $s = [regex]::Replace($s, '(?i)\b(?:https?|ftp)://\S+', '')
    $s = [regex]::Replace($s, '(?i)\bwww\.\S+', '')
    $s = [regex]::Replace($s, '(?i)\b[\w.-]*teams\.(?:microsoft|live)\.com\S*', '')
    $s = [regex]::Replace($s, '[\x00-\x08\x0B\x0C\x0E-\x1F]', '')
    $s = [regex]::Replace($s, '\s*[;,|]\s*(?=[;,|]|$)', '')
    $s = [regex]::Replace($s, '\s{2,}', ' ')
    return $s.Trim(" `t`r`n;,|-")
}

function Iso([datetime]$d) { return $d.ToString("yyyy-MM-dd'T'HH:mm:sszzz", [Globalization.CultureInfo]::InvariantCulture) }
function IsoDate([datetime]$d) { return $d.ToString('yyyy-MM-dd', [Globalization.CultureInfo]::InvariantCulture) }

$busyNames = @{ 0 = 'Free'; 1 = 'Tentative'; 2 = 'Busy'; 3 = 'OutOfOffice'; 4 = 'WorkingElsewhere' }

$wasRunning = [bool](Get-Process -Name 'OUTLOOK' -ErrorAction SilentlyContinue)
$outlook = New-Object -ComObject Outlook.Application
try {
    $ns = $outlook.GetNamespace('MAPI')
    $cal = $ns.GetDefaultFolder(9)          # olFolderCalendar
    $winStart = (Get-Date).Date
    $winEnd = $winStart.AddDays(7 * $Weeks)

    $items = $cal.Items
    $items.Sort('[Start]')
    $items.IncludeRecurrences = $true       # must be set after Sort and before Restrict
    $us = [Globalization.CultureInfo]::CurrentCulture
    $filter = "[Start] < '" + $winEnd.ToString('g', $us) + "' AND [End] > '" + $winStart.ToString('g', $us) + "'"
    $found = $items.Restrict($filter)

    $events = New-Object System.Collections.ArrayList
    $count = 0
    foreach ($it in $found) {
        $count++
        if ($count -gt 3000) { break }       # safety stop
        try {
            $allDay = [bool]$it.AllDayEvent
            $start = [datetime]$it.Start
            $end = [datetime]$it.End
            if ($start -ge $winEnd -or $end -le $winStart) { continue }

            $req = New-Object System.Collections.ArrayList
            $opt = New-Object System.Collections.ArrayList
            foreach ($r in $it.Recipients) {
                if ($r.Type -eq 1) { [void]$req.Add((Clean-Text $r.Name)) }
                elseif ($r.Type -eq 2) { [void]$opt.Add((Clean-Text $r.Name)) }
            }
            $subject = Clean-Text $it.Subject
            if ([int]$it.Sensitivity -ge 2) { $subject = 'Private appointment' }   # olPrivate / olConfidential
            $busy = $busyNames[[int]$it.BusyStatus]
            if (-not $busy) { $busy = 'Busy' }

            $o = [ordered]@{
                id        = ([string]$it.GlobalAppointmentID) + '|' + (Iso $start)
                subject   = $subject
                allDay    = $allDay
                location  = (Clean-Text $it.Location)
                organizer = (Clean-Text $it.Organizer)
                required  = [string[]]$req.ToArray()
                optional  = [string[]]$opt.ToArray()
                busy      = $busy
            }
            if ($allDay) {
                $o['start'] = IsoDate $start
                $o['end'] = IsoDate $end           # exclusive, as Outlook stores it
            } else {
                $o['start'] = Iso $start
                $o['end'] = Iso $end
            }
            [void]$events.Add($o)
        } catch {
            Write-Warning ("skipped one item: " + $_.Exception.Message)
        }
    }

    $doc = [ordered]@{
        version  = 1
        exported = (Iso (Get-Date))
        window   = [ordered]@{ start = (IsoDate $winStart); end = (IsoDate $winEnd) }
        events   = $events.ToArray()
    }
    $json = ConvertTo-Json -InputObject $doc -Depth 6
    if (-not (Test-Path -LiteralPath $OutDir)) { New-Item -ItemType Directory -Path $OutDir | Out-Null }
    $file = Join-Path $OutDir ('calendar_export_' + (Get-Date).ToString('yyyyMMdd') + '.json')
    [IO.File]::WriteAllText($file, $json, (New-Object Text.UTF8Encoding($false)))
    Write-Host ("OK: {0} events, {1} -> {2}  ({3} KB)" -f $events.Count, ("$(IsoDate $winStart)..$(IsoDate $winEnd)"), $file, [math]::Round((Get-Item -LiteralPath $file).Length / 1KB, 1))
}
finally {
    if (-not $wasRunning) { try { $outlook.Quit() } catch {} }
    [void][Runtime.InteropServices.Marshal]::ReleaseComObject($outlook)
}
