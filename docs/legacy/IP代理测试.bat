@echo off
chcp 65001 >nul 2>&1
title IP Proxy Test (auth supported)
rem 代理可用性测试：粘贴提取链接即测。账密自动从链接参数里取，无需二次输入。
rem 本文件后半段是 PowerShell 逻辑，由下面的命令从文件自身读出并执行。
powershell -NoProfile -ExecutionPolicy Bypass -Command "$f=[IO.File]::ReadAllText('%~f0',[Text.Encoding]::UTF8); $i=$f.IndexOf('#PS-'+'START'); Invoke-Expression $f.Substring($i)" & goto :EOF
#PS-START
$ErrorActionPreference = 'Continue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$OutputEncoding = [Text.Encoding]::UTF8

Write-Host "========================================" -ForegroundColor Cyan
Write-Host " IP 代理可用性测试（自动识别账密）" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan
Write-Host ""

$link = Read-Host "请输入代理提取链接"
$link = "$link".Trim()
if ([string]::IsNullOrWhiteSpace($link)) {
    Write-Host "未输入链接，退出。" -ForegroundColor Red
    return
}

# 账密自动从链接参数里取（51daili 账密模式：accessName / accessPassword）
$linkUser = ''
if ($link -match 'accessName=([^&]+)') { $linkUser = $Matches[1] }
$linkPass = ''
if ($link -match 'accessPassword=([^&]+)') { $linkPass = $Matches[1] }

$tmp = Join-Path $env:TEMP 'iptest'
New-Item -ItemType Directory -Path $tmp -Force | Out-Null

function Test-Exit {
    param([string]$ip, [int]$port, [string]$user, [string]$pass)
    Write-Host ("解析出口：{0}:{1}" -f $ip, $port) -ForegroundColor Yellow
    $proxy = "http://{0}:{1}" -f $ip, $port

    # 用系统自带 curl.exe 测试：连接时主动带代理认证头。
    # Invoke-WebRequest -ProxyCredential 不预发认证头，这类网关对裸连直接 403。
    $curl = Join-Path $env:SystemRoot 'System32\curl.exe'
    if (-not (Test-Path $curl)) {
        Write-Host "找不到 curl.exe（Win10 以上系统自带），请换台电脑测试。" -ForegroundColor Red
        return $false
    }

    $curlArgs = @('-s', '--max-time', '15', '-x', $proxy)
    if ($user -ne '' -and $pass -ne '') {
        $curlArgs += @('-U', ("{0}:{1}" -f $user, $pass))
        Write-Host ("附带账密：用户名 {0}" -f $user) -ForegroundColor DarkGray
    } else {
        Write-Host "未附带账密（白名单模式）" -ForegroundColor DarkGray
    }
    $curlArgs += 'http://myip.ipip.net'

    $out = (& $curl @curlArgs 2>&1) | Out-String
    $text = $out.Trim()
    if ($text -match '(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})') {
        Write-Host ("✓ 出口可用，出口 IP：{0}" -f $Matches[1]) -ForegroundColor Green
        Write-Host $text -ForegroundColor DarkGray
        return $true
    }
    Write-Host ("✗ 出口不可用。网关返回：{0}" -f $text) -ForegroundColor Red
    Write-Host "  返回 403/407 = 认证没过（检查账密，或把本机 IP 加白名单）。" -ForegroundColor Red
    Write-Host "  空返回/超时 = IP 已过期或端口被网络拦截。" -ForegroundColor Red
    return $false
}

try {
    $text = ("$(Invoke-WebRequest -Uri $link -TimeoutSec 20 -UseBasicParsing)").Trim()
} catch {
    Write-Host ("提取失败：{0}" -f $_.Exception.Message) -ForegroundColor Red
    return
}
if (-not $text) {
    Write-Host "提取链接返回为空：通常是额度用完或链接已失效。" -ForegroundColor Red
    return
}
$rawFile = Join-Path $tmp 'raw.txt'
[IO.File]::WriteAllText($rawFile, $text, [Text.Encoding]::UTF8)
Write-Host ("提取返回：{0}" -f $text) -ForegroundColor DarkGray

$m = [regex]::Match($text, '(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}):(\d+)')
if (-not $m.Success) {
    Write-Host "返回里没有 ip:port（可能是提取频率受限或参数不对），原始返回如下：" -ForegroundColor Red
    Write-Host $text -ForegroundColor Red
    return
}
$null = Test-Exit -ip $m.Groups[1].Value -port ([int]$m.Groups[2].Value) -user $linkUser -pass $linkPass
Write-Host ""
Write-Host ("原始返回已存到 {0}" -f $rawFile) -ForegroundColor Cyan
