# update_build.ps1 - one-click rebuild: update yt-dlp -> rebuild exe -> build installer
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root
$py = Join-Path $root '.venv\Scripts\python.exe'
$iss = Join-Path $root 'installer.iss'
$innoCandidates = @(
    (Join-Path $root 'tools\inno\ISCC.exe'),
    (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'),
    (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe')
)
$inno = $innoCandidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } |
    Select-Object -First 1
if (-not $inno) {
    throw 'Inno Setup 6 was not found. Install it or place ISCC.exe under tools\inno\.'
}

Write-Host '== Step 1/4: update yt-dlp (network required) =='
& $py -m pip install -U yt-dlp yt-dlp-ejs -i https://pypi.tuna.tsinghua.edu.cn/simple

# bump patch version in installer.iss
$text = [System.IO.File]::ReadAllText($iss)
if ($text -match '#define MyAppVersion "(\d+)\.(\d+)\.(\d+)"') {
    $v = '{0}.{1}.{2}' -f $matches[1], $matches[2], ([int]$matches[3] + 1)
    $text = [System.Text.RegularExpressions.Regex]::Replace(
        $text, '#define MyAppVersion "\d+\.\d+\.\d+"',
        ('#define MyAppVersion "' + $v + '"'))
    [System.IO.File]::WriteAllText(
        $iss, $text, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host ('Version bumped to: ' + $v)
}

Write-Host '== Step 2/4: build exe (a few minutes) =='
& $py -m PyInstaller build.spec --noconfirm --workpath work\build-v2 --distpath outputs\dist-v2

Write-Host '== Step 3/4: build installer =='
& $inno $iss

Write-Host '== Step 4/4: done =='
$installer = Get-ChildItem -Path (Join-Path $root 'outputs\installer') `
    -Filter 'VideoDownloader-Setup-*.exe' |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($installer) {
    Write-Host ('New installer: ' + $installer.FullName)
}
