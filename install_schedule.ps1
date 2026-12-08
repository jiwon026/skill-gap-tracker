# Skill Gap Tracker 정기 실행을 Windows 작업 스케줄러에 등록한다.
#
# 기본은 화요일과 금요일이다(2026-12-08). 석 달치 스냅샷에 요일 조합을 대입해 보니
# 새로 들어온 대상 공고 93건 중 4건을 놓치고, 실행 간격이 3일과 4일로 고르다.
#
# 시간과 요일은 인자로 바꾼다. 공채가 몰리는 때는 평일 매일로 돌려도 된다:
#     powershell -ExecutionPolicy Bypass -File install_schedule.ps1 -At 10:30
#     powershell -ExecutionPolicy Bypass -File install_schedule.ps1 -Days "Monday,Tuesday,Wednesday,Thursday,Friday"
#
# 관리자 권한이 필요 없다. 현재 사용자 계정으로 등록되므로 사용자 환경변수
# (NOTION_TOKEN 등)를 그대로 물려받는다. SYSTEM 계정으로
# 등록하면 그 환경변수가 없어 조용히 아무것도 안 하게 된다.

param(
    [string]$At = '10:30',
    [string]$Days = 'Tuesday,Friday',
    [string]$TaskName = 'JobGap 일일 수집'
)

$ErrorActionPreference = 'Stop'

# 요일 이름이 틀리면 여기서 멈춘다.
$runDays = [System.DayOfWeek[]]($Days -split ',' | ForEach-Object { $_.Trim() })

$root   = Split-Path -Parent $MyInvocation.MyCommand.Definition
$script = Join-Path $root 'run_daily.ps1'

if (-not (Test-Path $script)) {
    throw "run_daily.ps1 을 찾을 수 없습니다: $script"
}

$action = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`" -Days `"$($runDays -join ',')`"" `
    -WorkingDirectory $root

$weekly = New-ScheduledTaskTrigger -Weekly -WeeksInterval 1 -DaysOfWeek $runDays -At $At

# 따라잡기 트리거 두 개. StartWhenAvailable 만으로는 부족하다. 모던 스탠바이
# 절전에서 깨어난 PC가 이틀 연속 놓친 실행을 따라잡지 못했다(2026-09-13, 14).
# 정해진 요일이 아닐 때 불려도 run_daily.ps1 이 놓친 실행이 없으면 건너뛴다.
# 지연 2분은 깨어난 직후 네트워크가 아직 붙지 않은 상태를 피하려는 것이다.
$logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$logon.Delay = 'PT2M'

# 절전 해제: System 로그의 Power-Troubleshooter 이벤트 1.
# Kernel-Power 506/507 은 화면만 꺼졌다 켜져도 찍혀서 쓰지 않는다.
$eventClass = Get-CimClass -ClassName MSFT_TaskEventTrigger `
    -Namespace Root/Microsoft/Windows/TaskScheduler
$resume = New-CimInstance -CimClass $eventClass -ClientOnly
$resume.Enabled = $true
$resume.Delay = 'PT2M'
$resume.Subscription = @"
<QueryList><Query Id="0" Path="System"><Select Path="System">*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]</Select></Query></QueryList>
"@

# StartWhenAvailable  PC가 꺼져 있어 놓친 실행을 켜진 뒤에 따라잡는다.
# WakeToRun           절전 중이면 실행 시각에 깨운다. 완전히 꺼진 PC는 못 깨운다.
# 배터리 관련 두 옵션  노트북 기본값은 배터리에서 실행하지 않는 것이다.
# IgnoreNew           앞 실행이 아직 돌고 있으면 새로 띄우지 않는다.
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -WakeToRun `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger @($weekly, $logon, $resume) `
    -Settings $settings `
    -Description '데이터 분석 채용공고 수집 → 직군·경력 필터 → 스킬 갭·경험 매칭 → Notion 적재' `
    -Force | Out-Null

$task = Get-ScheduledTask -TaskName $TaskName
$info = Get-ScheduledTaskInfo -TaskName $TaskName

Write-Host ''
Write-Host "등록됨: $TaskName"
Write-Host ("  상태      : " + $task.State)
Write-Host ("  실행 계정 : " + $task.Principal.UserId)
Write-Host ("  실행 시각 : " + ($runDays -join ', ') + " " + $At + " (놓치면 로그인, 절전 해제 때 따라잡기)")
Write-Host ("  다음 실행 : " + $info.NextRunTime)
Write-Host ("  스크립트  : " + $script)
