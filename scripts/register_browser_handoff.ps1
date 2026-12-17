[CmdletBinding(DefaultParameterSetName = 'Install')]
param(
    [Parameter(Mandatory = $true, ParameterSetName = 'Install')]
    [string] $Executable,

    [Parameter(ParameterSetName = 'Install')]
    [ValidatePattern('^[a-p]{32}\z')]
    [string] $ChromeExtensionId,

    [Parameter(ParameterSetName = 'Install')]
    [ValidatePattern('^[a-p]{32}\z')]
    [string] $EdgeExtensionId,

    [Parameter(Mandatory = $true, ParameterSetName = 'Remove')]
    [switch] $Remove
)

$ErrorActionPreference = 'Stop'
$hostName = 'tools.skyte.video_downloader'
$localAppData = [Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)
if (!$localAppData) {
    throw 'The current user does not have a local application data folder.'
}
$manifestFolder = Join-Path $localAppData 'Skyte Tools\Video Downloader\NativeMessaging'
$browsers = @(
    @{
        Name = 'Chrome'
        Id = $ChromeExtensionId
        Key = "Software\Google\Chrome\NativeMessagingHosts\$hostName"
        Manifest = Join-Path $manifestFolder "$hostName.chrome.json"
    }
    @{
        Name = 'Edge'
        Id = $EdgeExtensionId
        Key = "Software\Microsoft\Edge\NativeMessagingHosts\$hostName"
        Manifest = Join-Path $manifestFolder "$hostName.edge.json"
    }
)

if (!$Remove) {
    $browsers = @($browsers | Where-Object { $_.Id })
    if (!$browsers.Count -or @($browsers | Where-Object { $_.Id -cnotmatch '^[a-p]{32}\z' }).Count) {
        throw 'Supply the installed Chrome extension ID, Edge extension ID, or both.'
    }
    if ($Executable -notmatch '^[A-Za-z]:[\\/]' -or [IO.Path]::GetExtension($Executable) -ine '.exe') {
        throw 'Use the absolute path to the released Windows x64 Skyte executable.'
    }
    $file = Get-Item -LiteralPath $Executable
    if ($file -isnot [IO.FileInfo]) {
        throw 'The Skyte executable must be a file.'
    }
    $Executable = $file.FullName
    $reader = [IO.BinaryReader]::new($file.OpenRead())
    try {
        if ($reader.BaseStream.Length -lt 70 -or $reader.ReadUInt16() -ne 0x5A4D) {
            throw 'The selected file is not a Windows executable.'
        }
        $reader.BaseStream.Position = 60
        $header = $reader.ReadUInt32()
        if ($header -gt ($reader.BaseStream.Length - 6)) {
            throw 'The selected file has an invalid executable header.'
        }
        $reader.BaseStream.Position = $header
        if ($reader.ReadUInt32() -ne 0x4550 -or $reader.ReadUInt16() -ne 0x8664) {
            throw 'The selected file is not a Windows x64 executable.'
        }
    } finally {
        $reader.Dispose()
    }
}

$registryViews = @(
    [Microsoft.Win32.RegistryKey]::OpenBaseKey('CurrentUser', 'Registry32')
    [Microsoft.Win32.RegistryKey]::OpenBaseKey('CurrentUser', 'Registry64')
)
try {
    foreach ($browser in $browsers) {
        foreach ($view in $registryViews) {
            $key = $view.OpenSubKey($browser.Key)
            if ($null -ne $key) {
                try {
                    $registered = $key.GetValue('', $null, 'DoNotExpandEnvironmentNames')
                    if ($null -ne $registered -and $registered -ne $browser.Manifest) {
                        throw "$($browser.Name) already has a registration for this host pointing to a different manifest."
                    }
                } finally {
                    $key.Dispose()
                }
            }
        }
    }

    foreach ($browser in $browsers) {
        if ($Remove) {
            foreach ($view in $registryViews) {
                $key = $view.OpenSubKey($browser.Key, $true)
                if ($null -ne $key) {
                    try {
                        $key.DeleteValue('', $false)
                        $deleteKey = $key.ValueCount -eq 0 -and $key.SubKeyCount -eq 0
                    } finally {
                        $key.Dispose()
                    }
                    if ($deleteKey) {
                        $view.DeleteSubKey($browser.Key, $false)
                    }
                }
            }
            if ([IO.File]::Exists($browser.Manifest)) {
                [IO.File]::Delete($browser.Manifest)
            }
            Write-Output "Removed the Skyte native host registration for $($browser.Name)."
            continue
        }

        [void] [IO.Directory]::CreateDirectory($manifestFolder)
        $manifest = [ordered] @{
            name = $hostName
            description = 'Skyte Video Downloader browser handoff'
            path = $Executable
            type = 'stdio'
            allowed_origins = @("chrome-extension://$($browser.Id)/")
        } | ConvertTo-Json
        $temporary = Join-Path $manifestFolder ([IO.Path]::GetRandomFileName())
        try {
            [IO.File]::WriteAllText($temporary, $manifest, [Text.UTF8Encoding]::new($false))
            if ([IO.File]::Exists($browser.Manifest)) {
                # PowerShell can marshal a null string as an empty backup path.
                [IO.File]::Replace($temporary, $browser.Manifest, [NullString]::Value)
            } else {
                [IO.File]::Move($temporary, $browser.Manifest)
            }
            $key = $registryViews[0].CreateSubKey($browser.Key)
            try {
                $key.SetValue('', $browser.Manifest, 'String')
            } finally {
                $key.Dispose()
            }
        } finally {
            [IO.File]::Delete($temporary)
        }
        Write-Output "Registered the Skyte native host for $($browser.Name)."
    }
} finally {
    foreach ($view in $registryViews) {
        $view.Dispose()
    }
}
