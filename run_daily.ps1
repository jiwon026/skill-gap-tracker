# Skill Gap Tracker 정기 실행 래퍼. 작업 스케줄러가 이 파일을 부른다.
#
# 스케줄러가 직접 python.exe 를 부르지 않고 래퍼를 두는 이유는 세 가지다.
#   - 실패했을 때 볼 수 있는 로그가 남아야 한다. 스케줄러는 종료 코드만 알려준다.
#   - Windows 콘솔 기본 코덱(cp949)이 한글·기호에서 터진다.
#   - 작업 디렉터리가 스케줄러 기본값(system32)이면 상대 경로가 전부 깨진다.
#
# 파이썬 출력을 PowerShell 파이프라인에 태우지 않는다. 두 가지가 깨진다 —
# `$ErrorActionPreference='Stop'` 아래에서 네이티브 명령의 stderr 한 줄이
# 종료 오류가 되어 스크립트가 중단되고, PowerShell 5.1 이 출력 바이트를
# 콘솔 코덱으로 디코딩해 한글이 뭉개진다. cmd 리다이렉션으로 파이썬이
# 파일에 직접 쓰게 하면 둘 다 발생하지 않는다.

# 도는 요일. install_schedule.ps1 이 예약한 요일과 같은 값을 넘긴다.
param([string]$Days = 'Tuesday,Friday')

$root = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location $root

$logDir = Join-Path $root 'store\logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$utf8 = New-Object System.Text.UTF8Encoding($false)   # BOM 없이

# 스케줄러는 정해진 시각 말고도 로그인, 절전 해제 때 이 파일을 부른다(놓친 실행 따라잡기).
# 그래서 정해진 요일이 아닌 날에도 불린다. 가장 최근 실행 요일(오늘 포함)부터 지금까지
# 성공한 실행이 있으면 로그도 남기지 않고 끝낸다. 화요일 실행을 놓쳤을 때만 수요일이나
# 목요일에 따라잡는다. 실패한 실행은 세지 않는다. 다음 기회에 다시 돌아야 하기 때문이다.
#
# 주말에는 따라잡지 않는다. 주말에 새로 올라오는 공고가 거의 없어서다. 금요일 실행을
# 놓치면 월요일에 따라잡는다.
$weekday = (Get-Date).DayOfWeek
if ($weekday -eq 'Saturday' -or $weekday -eq 'Sunday') {
    exit 0
}

$runDays = $Days -split ',' | ForEach-Object { $_.Trim() }
$due = (Get-Date).Date
for ($i = 0; $i -lt 6 -and $runDays -notcontains "$($due.DayOfWeek)"; $i++) {
    $due = $due.AddDays(-1)
}
$dueName = $due.ToString('yyyy-MM-dd')
$done = Get-ChildItem -Path $logDir -Filter '*.log' -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -ge $dueName } |
    Where-Object { [System.IO.File]::ReadAllText($_.FullName, $utf8) -match '종료 코드 0\s*$' }
if ($done) {
    exit 0
}

$stamp   = Get-Date -Format 'yyyy-MM-dd_HHmmss'
$logFile = Join-Path $logDir "$stamp.log"

function Write-Log([string]$line) {
    [System.IO.File]::AppendAllText($logFile, "$line`r`n", $utf8)
}

$env:PYTHONIOENCODING = 'utf-8'

$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    Write-Log "[$stamp] .venv 가 없습니다: $python"
    exit 1
}

Write-Log "[$stamp] Skill Gap Tracker 시작"

# 이 PC는 모던 대기(S0) 절전을 쓴다. 실행 시각에 깨워도 화면이 꺼진 채로는 일반 프로그램이
# 멈추고 다시 잠든다. 2026-12-01: 10:34에 작업이 시작됐는데 로그는 10:55에야 써졌고,
# 그때 무선 연결이 없어 세 소스가 모두 주소 조회에 실패했다.
# 그래서 실행하는 동안 시스템이 잠들지 않게 Windows 에 요청하고, 연결을 기다린 뒤 시작한다.
Add-Type -Namespace JobGap -Name Power -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint esFlags);
'@
$ES_CONTINUOUS = [uint32]'0x80000000'
$ES_SYSTEM_REQUIRED = [uint32]'0x00000001'
[JobGap.Power]::SetThreadExecutionState($ES_CONTINUOUS -bor $ES_SYSTEM_REQUIRED) | Out-Null

# 연결은 최대 5분 기다린다. 실행 자체가 20분 가까이 걸려 30분 제한 안에 들어와야 한다.
$netDeadline = (Get-Date).AddMinutes(5)
$waited = $false
while ($true) {
    try { [System.Net.Dns]::GetHostAddresses('api.notion.com') | Out-Null; break }
    catch {
        if ((Get-Date) -ge $netDeadline) { Write-Log "[$(Get-Date -Format 'HH:mm:ss')] 5분 기다려도 인터넷 연결이 없습니다"; break }
        $waited = $true
        Start-Sleep -Seconds 15
    }
}
if ($waited) { Write-Log "[$(Get-Date -Format 'HH:mm:ss')] 인터넷 연결을 기다린 뒤 시작합니다" }

# stdout·stderr 를 함께 남긴다. Notion 키 누락 같은 경고가 stderr 로 나가는데,
# 그것만 놓치면 왜 결과가 비었는지 알 수 없다.
# -u 는 출력을 모아 두지 않고 바로 쓴다. 30분 제한으로 강제 종료된 날 모아 둔 출력이
# 사라져 어디서 멈췄는지 알 수 없었다(2026-11-11).
& cmd.exe /c "`"$python`" -u run.py >> `"$logFile`" 2>&1"
$code = $LASTEXITCODE

# 잠들지 않게 해 달라는 요청을 거둔다.
[JobGap.Power]::SetThreadExecutionState($ES_CONTINUOUS) | Out-Null

Write-Log "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] 종료 코드 $code"

# 로그가 무한히 쌓이지 않게 30일치만 남긴다.
Get-ChildItem -Path $logDir -Filter '*.log' -ErrorAction SilentlyContinue |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
    Remove-Item -Force -ErrorAction SilentlyContinue

exit $code
