while ($true) {
    $d = 'E:\S5M2\lumen-plus\evidence\track-a'
    try {
        $body = Get-Content -Raw -LiteralPath "$d\status_body.txt" -Encoding UTF8
        $hb = "heartbeat: " + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + "`n"
        Set-Content -LiteralPath "$d\status.txt" -Value ($body + $hb) -Encoding UTF8
    } catch {}
    Start-Sleep -Seconds 60
}