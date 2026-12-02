# Local, read-only NIC inventory. No route probes or network configuration changes.
param(
    [string]$NetworkInformationType = "Windows.Networking.Connectivity.NetworkInformation,Windows.Networking.Connectivity,ContentType=WindowsRuntime",
    [string]$TetheringManagerType = "Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager,Windows.Networking.NetworkOperators,ContentType=WindowsRuntime"
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$adapters = @(Get-NetAdapter -IncludeHidden)
$addresses = @(Get-NetIPAddress -AddressFamily IPv4)
# The Windows inbox netvwifimp.inf identifies Wi-Fi Direct and hosted-network miniports.
# These miniports can also serve Wi-Fi Direct peers while Mobile Hotspot is off.
$wirelessAdapters = @($adapters | Where-Object {
    $_.Status -eq "Up" -and
    $_.PnPDeviceID -match '^\{5d624f94-8850-40c3-a3fa-a4fd2080baf3\}\\vwifimp_(wfd|sap)\\'
})
$states = @()
$servesHotspot = $false
try {
    $network = [type]$NetworkInformationType
    $tethering = [type]$TetheringManagerType
    $privateAdapter = $null
    if ($wirelessAdapters.Count -eq 1) {
        $miniport = $wirelessAdapters[0]
        $ips = @($addresses | Where-Object {
            $_.InterfaceIndex -eq $miniport.ifIndex -and $_.AddressState -eq "Preferred"
        } | Select-Object -ExpandProperty IPAddress)
        $hostName = $network::GetHostNames() | Where-Object {
            $_.Type -eq "Ipv4" -and $_.CanonicalName -in $ips -and
            $_.IPInformation.NetworkAdapter.NetworkAdapterId -eq [guid]$miniport.InterfaceGuid
        } | Select-Object -First 1
        $privateAdapter = $hostName.IPInformation.NetworkAdapter
    }
    foreach ($connection in $network::GetConnectionProfiles()) {
        if ($connection.GetNetworkConnectivityLevel() -eq "None") { continue }
        try {
            $state = [string]$tethering::CreateFromConnectionProfile($connection).TetheringOperationalState
            $states += $state
            if ($state -eq "On" -and $null -ne $privateAdapter) {
                $bound = $tethering::CreateFromConnectionProfile($connection, $privateAdapter)
                $boundState = [string]$bound.TetheringOperationalState
                $states += $boundState
                if ($boundState -eq "On") { $servesHotspot = $true }
            }
        } catch { $states += "Unknown" }
    }
} catch { $states += "Unknown" }
$hotspotOn = $states -contains "On"
$transitioning = $states -contains "InTransition"
$hotspotOff = $states.Count -gt 0 -and @($states -ne "Off").Count -eq 0
# Ordinary physical Wi-Fi remains usable when WinRT is unavailable and no miniport is active.
$autoPhysical = -not $transitioning -and ($hotspotOff -or (-not $hotspotOn -and $wirelessAdapters.Count -eq 0))
$items = @($addresses | ForEach-Object {
    $address = $_
    $adapter = $adapters | Where-Object { $_.ifIndex -eq $address.InterfaceIndex } | Select-Object -First 1
    $role = "unknown"
    if ($null -ne $adapter) {
        if ($adapter -in $wirelessAdapters) {
            $role = "wifi-direct"
            if ($servesHotspot -and -not $transitioning) { $role = "hotspot" }
        }
        elseif ($adapter.HardwareInterface -eq $true -and $adapter.Virtual -ne $true) { $role = "physical" }
        elseif ($adapter.HardwareInterface -eq $false -or $adapter.Virtual -eq $true) { $role = "virtual" }
    }
    [PSCustomObject]@{
        name = $address.InterfaceAlias
        ip = $address.IPAddress
        up = ($null -ne $adapter -and "$($adapter.Status)" -eq "Up" -and "$($address.AddressState)" -eq "Preferred")
        role = $role
        auto_select = $role -eq "hotspot" -or ($role -eq "physical" -and $autoPhysical)
    }
})
ConvertTo-Json -InputObject $items -Compress
