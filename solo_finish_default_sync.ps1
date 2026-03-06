param(
    [string]$ProjectRoot = 'C:\DriveWorkSolo\IKEA_Table',
    [string]$ProjectFileName = 'IKEA_Table_Auto.driveprojx',
    [string]$ResultsDirName = 'Results',
    [string]$MacMirrorPath = '\\Mac\Home\driveworks\dw_project\IKEA_Table_Auto.driveprojx',
    [int]$PollSeconds = 2,
    [switch]$Once
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

$script:TargetControls = @('TableLength', 'TableWidth', 'TableHeight', 'TopThickness')
$script:LastProcessedSignature = $null

function Write-Log {
    param([string]$Message)

    $timestamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    Write-Host "[$timestamp] $Message"
}

function Get-LatestSpecificationXml {
    param([string]$ResultsRoot)

    if (-not (Test-Path -LiteralPath $ResultsRoot)) {
        return $null
    }

    return Get-ChildItem -LiteralPath $ResultsRoot -Filter '*.xml' -File -Recurse |
        Where-Object {
            $_.BaseName -eq $_.Directory.Name
        } |
        Sort-Object LastWriteTimeUtc, FullName -Descending |
        Select-Object -First 1
}

function Get-ControlValuesFromSpecificationXml {
    param([string]$XmlPath)

    [xml]$specDoc = Get-Content -LiteralPath $XmlPath
    $values = @{}

    foreach ($control in $specDoc.Specification.Controls.Control) {
        $name = [string]$control.Name
        if ($script:TargetControls -contains $name) {
            $values[$name] = [string]$control.Value
        }
    }

    foreach ($name in $script:TargetControls) {
        if (-not $values.ContainsKey($name)) {
            throw "Missing control '$name' in specification XML: $XmlPath"
        }
    }

    return $values
}

function Get-ProjectDefaults {
    param([string]$ProjectFile)

    $fileStream = $null
    $archive = $null
    $reader = $null

    try {
        $fileStream = [System.IO.File]::OpenRead($ProjectFile)
        $archive = New-Object System.IO.Compression.ZipArchive($fileStream, [System.IO.Compression.ZipArchiveMode]::Read, $false)
        $entry = $archive.GetEntry('driveProj/project.xml')
        if ($null -eq $entry) {
            throw "Missing driveProj/project.xml in $ProjectFile"
        }

        $reader = New-Object System.IO.StreamReader($entry.Open(), [System.Text.UTF8Encoding]::new($false))
        [xml]$projectDoc = $reader.ReadToEnd()

        $defaults = @{}
        $controls = $projectDoc.SelectNodes("//*[local-name()='NumericTextBox']")
        foreach ($control in $controls) {
            $name = [string]$control.Name
            if ($script:TargetControls -contains $name) {
                $valueNode = $control.SelectSingleNode("*[local-name()='DefaultValue']/*[local-name()='Value']")
                $defaults[$name] = if ($null -ne $valueNode) { [string]$valueNode.InnerText } else { '' }
            }
        }

        return $defaults
    }
    finally {
        if ($null -ne $reader) {
            $reader.Dispose()
        }
        if ($null -ne $archive) {
            $archive.Dispose()
        }
        if ($null -ne $fileStream) {
            $fileStream.Dispose()
        }
    }
}

function Test-ValueSetsEqual {
    param(
        [hashtable]$Left,
        [hashtable]$Right
    )

    foreach ($name in $script:TargetControls) {
        if ([string]$Left[$name] -ne [string]$Right[$name]) {
            return $false
        }
    }

    return $true
}

function Save-XmlDocumentUtf8 {
    param(
        [xml]$Document,
        [string]$Path
    )

    $settings = New-Object System.Xml.XmlWriterSettings
    $settings.Encoding = New-Object System.Text.UTF8Encoding($false)
    $settings.Indent = $false
    $settings.NewLineHandling = [System.Xml.NewLineHandling]::None

    $writer = [System.Xml.XmlWriter]::Create($Path, $settings)
    try {
        $Document.Save($writer)
    }
    finally {
        $writer.Close()
    }
}

function Update-ProjectDefaults {
    param(
        [string]$ProjectFile,
        [hashtable]$Values,
        [string]$MirrorPath
    )

    $tempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ('dw-default-sync-' + [Guid]::NewGuid().ToString('N'))
    $extractDir = Join-Path $tempRoot 'extract'
    $updatedArchive = Join-Path $tempRoot 'updated.driveprojx'
    $originalEntries = New-Object System.Collections.Generic.List[string]

    $readStream = $null
    $readArchive = $null
    $writeStream = $null
    $writeArchive = $null

    try {
        [void](New-Item -ItemType Directory -Path $extractDir -Force)

        $readStream = [System.IO.File]::OpenRead($ProjectFile)
        $readArchive = New-Object System.IO.Compression.ZipArchive($readStream, [System.IO.Compression.ZipArchiveMode]::Read, $false)
        foreach ($entry in $readArchive.Entries) {
            $originalEntries.Add($entry.FullName)
        }
        $readArchive.Dispose()
        $readArchive = $null
        $readStream.Dispose()
        $readStream = $null

        [System.IO.Compression.ZipFile]::ExtractToDirectory($ProjectFile, $extractDir)

        $projectXmlPath = Join-Path $extractDir 'driveProj\project.xml'
        if (-not (Test-Path -LiteralPath $projectXmlPath)) {
            throw "Missing extracted project.xml at $projectXmlPath"
        }

        [xml]$projectDoc = Get-Content -LiteralPath $projectXmlPath
        $controls = $projectDoc.SelectNodes("//*[local-name()='NumericTextBox']")

        foreach ($name in $script:TargetControls) {
            $control = $controls | Where-Object { [string]$_.Name -eq $name } | Select-Object -First 1
            if ($null -eq $control) {
                throw "Missing NumericTextBox '$name' in project.xml"
            }

            foreach ($nodeName in @('DefaultValue', 'Source')) {
                $parentNode = $control.SelectSingleNode("*[local-name()='$nodeName']")
                if ($null -eq $parentNode) {
                    throw "Missing $nodeName node for '$name'"
                }

                $valueNode = $parentNode.SelectSingleNode("*[local-name()='Value']")
                if ($null -eq $valueNode) {
                    $valueNode = $projectDoc.CreateElement('Value', $parentNode.NamespaceURI)
                    [void]$parentNode.AppendChild($valueNode)
                }

                $valueNode.InnerText = [string]$Values[$name]
            }
        }

        Save-XmlDocumentUtf8 -Document $projectDoc -Path $projectXmlPath

        $writeStream = [System.IO.File]::Open($updatedArchive, [System.IO.FileMode]::Create, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
        $writeArchive = New-Object System.IO.Compression.ZipArchive($writeStream, [System.IO.Compression.ZipArchiveMode]::Create, $false)

        foreach ($entryName in $originalEntries) {
            $sourcePath = Join-Path $extractDir ($entryName -replace '/', '\')
            if (-not (Test-Path -LiteralPath $sourcePath -PathType Leaf)) {
                throw "Missing extracted archive entry: $entryName"
            }

            $newEntry = $writeArchive.CreateEntry($entryName, [System.IO.Compression.CompressionLevel]::NoCompression)
            $entryStream = $null
            $inputStream = $null

            try {
                $entryStream = $newEntry.Open()
                $inputStream = [System.IO.File]::OpenRead($sourcePath)
                $inputStream.CopyTo($entryStream)
            }
            finally {
                if ($null -ne $inputStream) {
                    $inputStream.Dispose()
                }
                if ($null -ne $entryStream) {
                    $entryStream.Dispose()
                }
            }
        }

        $writeArchive.Dispose()
        $writeArchive = $null
        $writeStream.Dispose()
        $writeStream = $null

        Copy-Item -LiteralPath $updatedArchive -Destination $ProjectFile -Force

        if ($MirrorPath -and (Test-Path -LiteralPath (Split-Path -Path $MirrorPath -Parent))) {
            Copy-Item -LiteralPath $ProjectFile -Destination $MirrorPath -Force
        }
    }
    finally {
        if ($null -ne $writeArchive) {
            $writeArchive.Dispose()
        }
        if ($null -ne $writeStream) {
            $writeStream.Dispose()
        }
        if ($null -ne $readArchive) {
            $readArchive.Dispose()
        }
        if ($null -ne $readStream) {
            $readStream.Dispose()
        }
        if (Test-Path -LiteralPath $tempRoot) {
            Remove-Item -LiteralPath $tempRoot -Recurse -Force
        }
    }
}

function Format-Values {
    param([hashtable]$Values)

    return ($script:TargetControls | ForEach-Object { '{0}={1}' -f $_, $Values[$_] }) -join ', '
}

function Sync-LatestSpecification {
    param(
        [string]$ResultsRoot,
        [string]$ProjectFile,
        [string]$MirrorPath
    )

    $latestXml = Get-LatestSpecificationXml -ResultsRoot $ResultsRoot
    if ($null -eq $latestXml) {
        return $false
    }

    $signature = '{0}|{1}' -f $latestXml.FullName, $latestXml.LastWriteTimeUtc.Ticks
    if ($script:LastProcessedSignature -eq $signature) {
        return $false
    }

    $values = Get-ControlValuesFromSpecificationXml -XmlPath $latestXml.FullName
    $currentDefaults = Get-ProjectDefaults -ProjectFile $ProjectFile

    if (Test-ValueSetsEqual -Left $values -Right $currentDefaults) {
        $script:LastProcessedSignature = $signature
        Write-Log ("Defaults already match latest Finish result: {0}" -f (Format-Values -Values $values))
        return $false
    }

    Update-ProjectDefaults -ProjectFile $ProjectFile -Values $values -MirrorPath $MirrorPath
    $script:LastProcessedSignature = $signature

    Write-Log ("Updated defaults from '{0}': {1}" -f $latestXml.Directory.Name, (Format-Values -Values $values))
    return $true
}

$mutexCreated = $false
$script:Mutex = New-Object System.Threading.Mutex($true, 'Global\DriveWorksSoloFinishDefaultSync_IKEA_Table', [ref]$mutexCreated)
if (-not $mutexCreated) {
    Write-Log 'Another sync process is already running.'
    exit 0
}

try {
    $resultsRoot = Join-Path $ProjectRoot $ResultsDirName
    $projectFile = Join-Path $ProjectRoot $ProjectFileName

    if (-not (Test-Path -LiteralPath $projectFile)) {
        throw "Project file not found: $projectFile"
    }

    Write-Log ("Watching Finish output in '{0}'" -f $resultsRoot)
    [void](Sync-LatestSpecification -ResultsRoot $resultsRoot -ProjectFile $projectFile -MirrorPath $MacMirrorPath)

    if ($Once) {
        Write-Log 'Sync run completed in once mode.'
        exit 0
    }

    while ($true) {
        try {
            [void](Sync-LatestSpecification -ResultsRoot $resultsRoot -ProjectFile $projectFile -MirrorPath $MacMirrorPath)
        }
        catch {
            Write-Log ("Sync attempt failed: {0}" -f $_.Exception.Message)
        }

        Start-Sleep -Seconds $PollSeconds
    }
}
finally {
    if ($null -ne $script:Mutex) {
        $script:Mutex.ReleaseMutex()
        $script:Mutex.Dispose()
    }
}
