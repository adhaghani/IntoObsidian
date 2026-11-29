param(
    [Parameter(Mandatory)][string]$Pdf,
    [Parameter(Mandatory)][int]$Page,
    [Parameter(Mandatory)][string]$Png,
    [string]$Language,
    [switch]$RenderOnly
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType=WindowsRuntime]
$null = [Windows.Data.Pdf.PdfPageRenderOptions, Windows.Data.Pdf, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.DataWriter, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.DataReader, Windows.Storage.Streams, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]

$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() |
    Where-Object { $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation' + [char]96 + '1' } |
    Select-Object -First 1
$actionAsTask = [System.WindowsRuntimeSystemExtensions].GetMethods() |
    Where-Object { $_.Name -eq 'AsTask' -and !$_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction' } |
    Select-Object -First 1

function Receive-WinRT($Operation, [Type]$ResultType) {
    $task = $asTask.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
    $task.GetAwaiter().GetResult()
}

$pdfStream = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
$writer = [Windows.Storage.Streams.DataWriter]::new($pdfStream.GetOutputStreamAt(0))
try {
    $writer.WriteBytes([IO.File]::ReadAllBytes($Pdf))
    $null = Receive-WinRT ($writer.StoreAsync()) ([uint32])
    $null = $writer.DetachStream()
}
finally { $writer.Dispose() }
$document = Receive-WinRT ([Windows.Data.Pdf.PdfDocument]::LoadFromStreamAsync($pdfStream)) ([Windows.Data.Pdf.PdfDocument])
$pdfPage = $document.GetPage([uint32]($Page - 1))
$stream = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()

try {
    $options = [Windows.Data.Pdf.PdfPageRenderOptions]::new()
    $scale = [Math]::Min(2.5, 2400 / [Math]::Max($pdfPage.Size.Width, $pdfPage.Size.Height))
    $options.DestinationWidth = [uint32]($pdfPage.Size.Width * $scale)
    $options.DestinationHeight = [uint32]($pdfPage.Size.Height * $scale)
    $options.BitmapEncoderId = [Windows.Graphics.Imaging.BitmapEncoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]::PngEncoderId
    $action = $pdfPage.RenderToStreamAsync($stream, $options)
    $task = $actionAsTask.Invoke($null, @($action))
    $null = $task.GetAwaiter().GetResult()
    $stream.Seek(0)

    if ($RenderOnly) {
        $reader = [Windows.Storage.Streams.DataReader]::new($stream.GetInputStreamAt(0))
        try {
            $length = Receive-WinRT ($reader.LoadAsync([uint32]$stream.Size)) ([uint32])
            $bytes = [byte[]]::new($length)
            $reader.ReadBytes($bytes)
            [IO.File]::WriteAllBytes($Png, $bytes)
        }
        finally { $reader.Dispose() }
        return
    }

    $decoder = Receive-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Receive-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    try {
        $engine = $null
        if ($Language) {
            $requested = [Windows.Globalization.Language]::new($Language)
            $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($requested)
        }
        if (!$engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
        if (!$engine) { throw 'No Windows OCR language is installed.' }
        $result = Receive-WinRT ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        foreach ($line in $result.Lines) { $line.Text }
    }
    finally { $bitmap.Dispose() }
}
finally { $pdfPage.Dispose(); $stream.Dispose(); $pdfStream.Dispose() }

