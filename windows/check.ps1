# Run after install.ps1 in a disposable, unlocked Windows test account.
# Only the unique test forms are inspected, acted on or captured. Pass
# -WindowStreams on a Windows Graphics Capture desktop to check forwarding.
param([switch]$WindowStreams)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms

function Connect-Relay([string]$Arguments = '') {
    $options = [Diagnostics.ProcessStartInfo]::new()
    $options.FileName = Join-Path $env:LOCALAPPDATA 'Screenferry\Accessibility\screenferry-accessibility.exe'
    $options.UseShellExecute = $false
    $options.Arguments = $Arguments
    $options.CreateNoWindow = $true
    $options.RedirectStandardInput = $true
    $options.RedirectStandardOutput = $true
    $options.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    [Diagnostics.Process]::Start($options)
}

function Request($relay, $message) {
    $relay.StandardInput.WriteLine(($message | ConvertTo-Json -Compress))
    $read = $relay.StandardOutput.ReadLineAsync()
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while (-not $read.IsCompleted) {
        if ($clock.Elapsed.TotalSeconds -gt 15) { throw 'Broker timeout' }
        [Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 5
    }
    if (-not $read.Result) { throw 'Relay closed' }
    $read.Result | ConvertFrom-Json
}

function Await-Result($task) {
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while (-not $task.IsCompleted) {
        if ($clock.Elapsed.TotalSeconds -gt 15) { throw 'Window relay timeout' }
        [Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 5
    }
    $task.GetAwaiter().GetResult()
}

function Read-Exact($stream, [int]$size) {
    $data = [byte[]]::new($size)
    for ($pos = 0; $pos -lt $size; $pos += $n) {
        $n = Await-Result ($stream.ReadAsync($data, $pos, $size - $pos))
        if (!$n) { throw 'Unexpected end of window stream' }
    }
    return ,$data
}

function Read-Keyframe($relay) {
    $stream = $relay.StandardOutput.BaseStream
    $bytes = Read-Exact $stream 24
    $w = $bytes[0] * 256 + $bytes[1]
    $h = $bytes[2] * 256 + $bytes[3]
    if ($w -lt 2 -or $h -lt 2 -or $w % 2 -or $h % 2 -or
        ($bytes[4..11] -join ',') -ne '63,128,0,0,63,128,0,0') { throw 'Bad flat header' }
    [Array]::Reverse($bytes, 12, 4)
    $size = [BitConverter]::ToInt32($bytes, 12)
    if ($size -le 0 -or $size -gt 8388608) { throw 'Bad window packet size' }
    $data = Read-Exact $stream $size
    $index = if ($data[2] -eq 1) { 3 } else { 4 }
    if (($data[$index] -band 31) -ne 7 -or $data[$index + 1] -notin 66, 77, 100) { throw 'Expected H.264 SPS' }
    return $w
}

function Read-Nv12Frame($relay) {
    $stream = $relay.StandardOutput.BaseStream
    $bytes = Read-Exact $stream 12
    $w = $bytes[4] * 256 + $bytes[5]
    $h = $bytes[6] * 256 + $bytes[7]
    if ([Text.Encoding]::ASCII.GetString($bytes, 0, 4) -cne 'SFNB' -or
        $w -lt 2 -or $w -gt 5120 -or $h -lt 2 -or $h -gt 2304 -or $w % 2 -or $h % 2 -or
        (($w + 15) -band -16) * (($h + 15) -band -16) -gt 4096 * 2304) {
        throw 'Bad NV12 frame header'
    }
    $length = $bytes[8] * 16777216 + $bytes[9] * 65536 + $bytes[10] * 256 + $bytes[11]
    if ($length -lt 1 -or $length -gt ($w * $h * 3 / 2 + 65536)) { throw 'Invalid NV12 block' }
    $null = Read-Exact $stream $length
    return $w
}

function Test-WindowStreams($original) {
    $other = [Windows.Forms.Form]::new()
    $other.Text = 'Screenferry-' + [guid]::NewGuid().ToString('N')
    $other.Width = $original.Width + 180
    $other.Show()
    $list = $one = $two = $again = $raw = $hidden = $stale = $staleRaw = $null
    try {
        $list = Connect-Relay '--list-windows'
        $entries = (Await-Result ($list.StandardOutput.ReadToEndAsync())) | ConvertFrom-Json
        $a = ($entries | Where-Object title -eq $original.Text).id
        $b = ($entries | Where-Object title -eq $other.Text).id
        if ($a -cnotmatch '^[a-f0-9]{32}$' -or $b -cnotmatch '^[a-f0-9]{32}$' -or $a -eq $b) {
            throw 'Missing independent window IDs'
        }
        $one = Connect-Relay "--window $a 0"
        $two = Connect-Relay "--window $b 0"
        $firstWidth = Read-Keyframe $one
        if ((Read-Keyframe $two) -le $firstWidth) { throw 'Wrong window selected' }
        $one.StandardInput.Close()
        if (!$one.WaitForExit(3000)) { throw 'Window lease survived EOF' }
        $original.Text = $other.Text
        $again = Connect-Relay "--window $a 0"
        if ((Read-Keyframe $again) -ne $firstWidth) { throw 'Resume matched by title instead of HWND' }
        $two.StandardInput.Close()
        if (!$two.WaitForExit(3000)) { throw 'Second window lease survived EOF' }
        $raw = Connect-Relay "--window-nv12 $b 0"
        $before = Read-Nv12Frame $raw
        if ($before -le $firstWidth) { throw 'NV12 resumed the wrong window' }
        # Span multiple broker validation ticks, like a VDI client rebuilding
        # its renderer. Require a new size so a buffered frame cannot pass.
        $other.Hide()
        Start-Sleep -Milliseconds 300
        $other.Width += 100
        $other.Show()
        $clock = [Diagnostics.Stopwatch]::StartNew()
        while ((Read-Nv12Frame $raw) -le $before) {
            if ($clock.Elapsed.TotalSeconds -gt 15) { throw 'NV12 resize was lost' }
        }
        $raw.StandardInput.Close()
        Await-Result ($raw.StandardOutput.BaseStream.CopyToAsync([IO.Stream]::Null))
        if (!$raw.WaitForExit(3000)) { throw 'NV12 window lease survived EOF' }
        # With stdin still open, a persistently hidden window must time out.
        $hidden = Connect-Relay "--window-nv12 $b 0"
        $null = Read-Nv12Frame $hidden
        $other.Hide()
        Await-Result ($hidden.StandardOutput.BaseStream.CopyToAsync([IO.Stream]::Null))
        if (!$hidden.WaitForExit(3000)) { throw 'Hidden window lease survived the transition deadline' }
        $other.Close()
        $stale = Connect-Relay "--window $b 0"
        $staleRaw = Connect-Relay "--window-nv12 $b 0"
        $byte = [byte[]]::new(1)
        foreach ($closed in @($stale, $staleRaw)) {
            if ((Await-Result ($closed.StandardOutput.BaseStream.ReadAsync($byte, 0, 1))) -ne 0) {
                throw 'Closed window was replaced by a same-title survivor'
            }
        }
        Write-Host 'Independent Windows application streams, resume and stale selection passed.'
    } finally {
        foreach ($p in @($list, $one, $two, $again, $raw, $hidden, $stale, $staleRaw)) {
            if ($p) { $p.StandardInput.Close(); $p.Dispose() }
        }
        $other.Dispose()
    }
}

$form = [Windows.Forms.Form]::new()
$form.Text = 'Screenferry-' + [guid]::NewGuid().ToString('N')
$editor = [Windows.Forms.TextBox]::new()
$editor.AccessibleName = 'Test editor'
$secret = [Windows.Forms.TextBox]::new()
$secret.Top = 40
$secret.UseSystemPasswordChar = $true
$secret.Text = 'must-not-appear'
$button = [Windows.Forms.Button]::new()
$button.Text = 'Test action'
$button.Top = 80
$button.Add_Click({ $form.Tag = 'pressed' })
$form.Controls.AddRange(@($editor, $secret, $button))
$first = $second = $null
try {
    $form.Show()
    $first = Connect-Relay
    $second = Connect-Relay
    $list = Request $first @{ op = 'list_windows' }
    $id = ($list.windows | Where-Object name -eq $form.Text).window_id
    if (-not $id) { throw 'Test window not found' }
    $query = @{ op = 'inspect_window'; window_id = $id; limit = 100 }
    if (-not (Request $second $query).error) { throw 'Window handle crossed sessions' }
    $tree = Request $first $query
    if (($tree | ConvertTo-Json -Depth 5) -match $secret.Text) { throw 'Exposed password' }
    $fields = @($tree.elements | Where-Object role -eq 'textbox')
    if ($fields.Count -ne 2 -or @($fields | Where-Object { $_.actions -contains 'set_value' }).Count -ne 1) {
        throw 'Wrong password field permissions'
    }
    $write = @{ op = 'set_value'; element_id = ($fields | Where-Object name -eq 'Test editor').element_id; value = 'updated' }
    $press = @{ op = 'press'; element_id = ($tree.elements | Where-Object name -eq 'Test action').element_id }
    if (-not (Request $first $query).elements) { throw 'Refresh failed' }
    if (-not (Request $first $write).ok -or $editor.Text -ne 'updated') { throw 'Editor did not change' }
    if (-not (Request $first $press).ok) { throw 'Button unavailable' }
    [Windows.Forms.Application]::DoEvents()
    if ($form.Tag -ne 'pressed') { throw 'Button did not fire' }
    $editor.UseSystemPasswordChar = $true
    if (-not (Request $first $write).error) { throw 'Previously editable password field accepted input' }
    $image = Request $first @{ op = 'screenshot'; window_id = $id }
    if ($image.png -notlike 'iVBORw0KGgo*') { throw 'Window capture failed' }
    if ($WindowStreams) { Test-WindowStreams $form }
    $form.Close()
    if (-not (Request $first $press).error) { throw 'Stale button accepted' }
    Write-Host 'Windows accessibility checks passed.'
} finally {
    foreach ($relay in @($first, $second)) {
        if ($relay) { $relay.StandardInput.Close(); $relay.Dispose() }
    }
    $form.Dispose()
}
