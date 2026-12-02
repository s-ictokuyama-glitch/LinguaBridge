# Local, read-only NIC inventory. No route probes or network configuration changes.
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$adapters = @(Get-NetAdapter -IncludeHidden)
$addresses = @(Get-NetIPAddress -AddressFamily IPv4)
# The Windows inbox netvwifimp.inf identifies Wi-Fi Direct and hosted-network miniports.
# A Wi-Fi Direct interface can also serve other purposes. Match the ICS private GUID.
$wirelessAdapters = @($adapters | Where-Object {
    $_.Status -eq "Up" -and
    $_.PnPDeviceID -match '^\{5d624f94-8850-40c3-a3fa-a4fd2080baf3\}\\vwifimp_(wfd|sap)\\'
})
$privateGuids = @()
if ($wirelessAdapters.Count -gt 0) {
    try {
        $sharing = New-Object -ComObject HNetCfg.HNetShare
        $privateGuids = @(foreach ($connection in $sharing.EnumPrivateConnections(0)) {
            [guid]$sharing.NetConnectionProps($connection).Guid
        })
    } catch {
        # Access may be restricted. An active unconfirmed miniport requires explicit selection.
        $privateGuids = @()
    }
}
$items = @($addresses | ForEach-Object {
    $address = $_
    $adapter = $adapters | Where-Object { $_.ifIndex -eq $address.InterfaceIndex } | Select-Object -First 1
    $role = "unknown"
    if ($null -ne $adapter) {
        if ($adapter -in $wirelessAdapters) {
            $role = "wifi-direct"
            if ($privateGuids -contains [guid]$adapter.InterfaceGuid) { $role = "hotspot" }
        }
        elseif ($adapter.HardwareInterface -eq $true -and $adapter.Virtual -ne $true) { $role = "physical" }
        elseif ($adapter.HardwareInterface -eq $false -or $adapter.Virtual -eq $true) { $role = "virtual" }
    }
    [PSCustomObject]@{
        name = $address.InterfaceAlias
        ip = $address.IPAddress
        up = ($null -ne $adapter -and "$($adapter.Status)" -eq "Up" -and "$($address.AddressState)" -eq "Preferred")
        role = $role
    }
})
ConvertTo-Json -InputObject $items -Compress
