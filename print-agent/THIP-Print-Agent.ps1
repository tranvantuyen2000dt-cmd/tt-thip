$ErrorActionPreference = "Stop"

Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms

$Base = Split-Path -Parent $MyInvocation.MyCommand.Path
$ConfigPath = Join-Path $Base "config.json"
$StatePath = Join-Path $Base "state.json"
$LogPath = Join-Path $Base "agent.log"

function Log($Text) {
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $Text"
    Add-Content -Path $LogPath -Value $line -Encoding UTF8
}

function Money($Value) {
    try {
        $culture = [System.Globalization.CultureInfo]::GetCultureInfo("vi-VN")
        return ([decimal]$Value).ToString("N0",$culture) + " đ"
    }
    catch {
        return "$Value đ"
    }
}

function VNTime($Value) {
    try {
        $d = [DateTimeOffset]::Parse([string]$Value)
        $tz = [TimeZoneInfo]::FindSystemTimeZoneById("SE Asia Standard Time")
        return [TimeZoneInfo]::ConvertTime($d,$tz).ToString("dd/MM/yyyy HH:mm:ss")
    }
    catch {
        return [string]$Value
    }
}

function DefaultPrinter {
    $p = New-Object System.Drawing.Printing.PrinterSettings
    return $p.PrinterName
}

function AddLine(
    [System.Collections.ArrayList]$Lines,
    [string]$Text,
    [float]$Size = 10,
    [bool]$Bold = $false,
    [bool]$Center = $false
) {
    [void]$Lines.Add(
        [pscustomobject]@{
            Text=$Text
            Size=$Size
            Bold=$Bold
            Center=$Center
        }
    )
}

function PrintLines(
    [System.Collections.ArrayList]$Lines,
    [string]$Printer
) {
    if ([string]::IsNullOrWhiteSpace($Printer)) {
        $Printer = DefaultPrinter
    }

    if ([string]::IsNullOrWhiteSpace($Printer)) {
        throw "Windows không có máy in mặc định."
    }

    $installed = @(
        [System.Drawing.Printing.PrinterSettings]::InstalledPrinters
    )

    if ($installed -notcontains $Printer) {
        throw "Không tìm thấy máy in: $Printer"
    }

    $doc = New-Object System.Drawing.Printing.PrintDocument
    $doc.PrinterSettings.PrinterName = $Printer
    $doc.DocumentName = "THIP"

    try {
        $paper = New-Object System.Drawing.Printing.PaperSize(
            "THIP80",
            315,
            2000
        )
        $doc.DefaultPageSettings.PaperSize = $paper
    }
    catch {}

    $doc.DefaultPageSettings.Margins =
        New-Object System.Drawing.Printing.Margins(4,4,4,4)

    $handler = {
        param($sender,$e)

        $g = $e.Graphics
        $y = 5.0
        $width = $e.MarginBounds.Width

        foreach ($line in $Lines) {
            $style = if ($line.Bold) {
                [System.Drawing.FontStyle]::Bold
            } else {
                [System.Drawing.FontStyle]::Regular
            }

            $font = New-Object System.Drawing.Font(
                "Arial",
                $line.Size,
                $style
            )

            $format = New-Object System.Drawing.StringFormat

            if ($line.Center) {
                $format.Alignment =
                    [System.Drawing.StringAlignment]::Center
            } else {
                $format.Alignment =
                    [System.Drawing.StringAlignment]::Near
            }

            $rect = New-Object System.Drawing.RectangleF(
                0,
                $y,
                $width,
                200
            )

            $size = $g.MeasureString(
                $line.Text,
                $font,
                $width
            )

            $g.DrawString(
                $line.Text,
                $font,
                [System.Drawing.Brushes]::Black,
                $rect,
                $format
            )

            $y += $size.Height + 2

            $font.Dispose()
            $format.Dispose()
        }

        $e.HasMorePages = $false
    }.GetNewClosure()

    $doc.add_PrintPage($handler)

    try {
        $doc.Print()
    }
    finally {
        $doc.remove_PrintPage($handler)
        $doc.Dispose()
    }
}

function BuildReceipt($Data) {
    $d = $Data.document
    $h = $d.header

    $lines = New-Object System.Collections.ArrayList

    AddLine $lines ([string]$h.store_name) 16 $true $true
    AddLine $lines ([string]$h.branch_name) 10 $false $true
    AddLine $lines "HÓA ĐƠN BÁN HÀNG" 12 $true $true
    AddLine $lines "------------------------------------------" 9 $false $false

    $orderNo = $h.session_code

    if ($d.orders -and @($d.orders).Count -gt 0) {
        $orderNo = @($d.orders)[0].order_no
    }

    AddLine $lines ("Mã đơn: " + $orderNo) 9 $true $false
    AddLine $lines ("Bàn: " + $(if($h.table_name){$h.table_name}else{"Mang đi"})) 9 $false $false
    AddLine $lines ("Thời gian: " + (VNTime $h.opened_at)) 9 $false $false
    AddLine $lines "------------------------------------------" 9 $false $false

    foreach ($item in @($d.items)) {
        AddLine $lines ([string]$item.product_name) 10 $true $false

        $qty = [decimal]$item.quantity
        $total = if ($item.line_total) {
            Money $item.line_total
        } else {
            Money 0
        }

        AddLine $lines ("    SL: $qty                 $total") 9 $false $false
    }

    AddLine $lines "------------------------------------------" 9 $false $false
    AddLine $lines ("Tạm tính:        " + (Money $d.subtotal)) 10 $false $false

    if ([decimal]$d.discount_total -ne 0) {
        AddLine $lines ("Giảm giá:       -" + (Money $d.discount_total)) 10 $false $false
    }

    AddLine $lines ("TỔNG:            " + (Money $d.grand_total)) 13 $true $false
    AddLine $lines "------------------------------------------" 9 $false $false

    foreach ($p in @($d.payments)) {
        AddLine $lines (
            ([string]$p.method) +
            ": " +
            (Money $p.amount)
        ) 10 $false $false
    }

    AddLine $lines ("Thực thu:        " + (Money $d.paid)) 11 $true $false
    AddLine $lines "------------------------------------------" 9 $false $false
    AddLine $lines "Cảm ơn quý khách!" 11 $true $true
    AddLine $lines "" 8 $false $false
    AddLine $lines "" 8 $false $false

    return $lines
}

function BuildKitchen($Data) {
    $d = $Data.document
    $o = $d.order

    $lines = New-Object System.Collections.ArrayList

    AddLine $lines "BẾP / BAR" 17 $true $true
    AddLine $lines "------------------------------------------" 9 $false $false
    AddLine $lines ("Order: " + $o.order_no) 11 $true $false
    AddLine $lines ("Bàn: " + $(if($o.table_name){$o.table_name}else{"Mang đi"})) 11 $true $false
    AddLine $lines ("Giờ: " + (VNTime $o.created_at)) 9 $false $false
    AddLine $lines "------------------------------------------" 9 $false $false

    foreach ($item in @($d.items)) {
        AddLine $lines (
            ([string]$item.quantity) +
            " x " +
            ([string]$item.product_name)
        ) 14 $true $false

        if ($item.note) {
            AddLine $lines (
                "Ghi chú: " +
                ([string]$item.note)
            ) 11 $true $false
        }
    }

    AddLine $lines "------------------------------------------" 9 $false $false
    AddLine $lines "" 8 $false $false
    AddLine $lines "" 8 $false $false

    return $lines
}

function LoadState {
    if (Test-Path $StatePath) {
        try {
            return @(Get-Content $StatePath -Raw | ConvertFrom-Json)
        }
        catch {}
    }

    return @()
}

function SaveState($Ids) {
    @($Ids) |
        ConvertTo-Json |
        Set-Content $StatePath -Encoding UTF8
}

$config = Get-Content $ConfigPath -Raw | ConvertFrom-Json

$headers = @{
    "X-THIP-Print-Token" = [string]$config.token
}

Log "THIP Print Agent started"

while ($true) {
    try {
        # --------------------------------------------------------------
        # ACK locally printed jobs first
        # --------------------------------------------------------------

        $pendingAck = @(LoadState)

        foreach ($id in $pendingAck) {
            try {
                Invoke-RestMethod `
                    -Uri "$($config.server)/api/v1/print-agent/jobs/$id/printed" `
                    -Method Post `
                    -Headers $headers `
                    -ContentType "application/json" `
                    -Body "{}" | Out-Null

                $pendingAck = @(
                    $pendingAck |
                    Where-Object { $_ -ne $id }
                )

                SaveState $pendingAck

                Log "ACK recovered job=$id"
            }
            catch {
                Log "ACK retry failed job=$id $($_.Exception.Message)"
            }
        }

        # --------------------------------------------------------------
        # GET JOBS
        # --------------------------------------------------------------

        $response = Invoke-RestMethod `
            -Uri "$($config.server)/api/v1/print-agent/jobs" `
            -Method Get `
            -Headers $headers

        foreach ($job in @($response.data)) {
            $id = [int]$job.id

            try {
                $result = Invoke-RestMethod `
                    -Uri "$($config.server)/api/v1/print-agent/jobs/$id/document" `
                    -Method Get `
                    -Headers $headers

                $data = $result.data

                if ($job.job_type -eq "RECEIPT") {
                    $printer = [string]$config.receipt_printer
                    $lines = BuildReceipt $data
                }
                elseif ($job.job_type -eq "KITCHEN") {
                    $printer = [string]$config.kitchen_printer
                    $lines = BuildKitchen $data
                }
                else {
                    throw "Unknown job type $($job.job_type)"
                }

                PrintLines $lines $printer

                $pendingAck = @(LoadState)

                if ($pendingAck -notcontains $id) {
                    $pendingAck += $id
                    SaveState $pendingAck
                }

                Invoke-RestMethod `
                    -Uri "$($config.server)/api/v1/print-agent/jobs/$id/printed" `
                    -Method Post `
                    -Headers $headers `
                    -ContentType "application/json" `
                    -Body "{}" | Out-Null

                $pendingAck = @(
                    $pendingAck |
                    Where-Object { $_ -ne $id }
                )

                SaveState $pendingAck

                Log "PRINTED job=$id type=$($job.job_type)"
            }
            catch {
                $message = $_.Exception.Message

                Log "FAILED job=$id $message"

                try {
                    $body = @{
                        error=$message
                    } | ConvertTo-Json

                    Invoke-RestMethod `
                        -Uri "$($config.server)/api/v1/print-agent/jobs/$id/failed" `
                        -Method Post `
                        -Headers $headers `
                        -ContentType "application/json" `
                        -Body $body | Out-Null
                }
                catch {}
            }
        }
    }
    catch {
        Log "POLL ERROR $($_.Exception.Message)"
    }

    Start-Sleep -Seconds ([int]$config.poll_seconds)
}
