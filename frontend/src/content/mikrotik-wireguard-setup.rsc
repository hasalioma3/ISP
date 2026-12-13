# Connect this MikroTik to the UniFi WireGuard VPN, so the ISP system can
# reach it at its VPN address wherever it is.
#
# 1. In UniFi make a client for THIS router (one client per router) and
#    download its .conf file.
# 2. Upload that .conf and this script to the router's Files (Winbox: drag
#    them into Files). Only one .conf file may be in Files.
# 3. Terminal:  /import mikrotik-wireguard-setup.rsc
#
# Safe to run again with a new .conf: everything it added before (tagged
# hasanet_vpn / "WireGuard watchdog") is removed and made fresh. The .conf
# is deleted afterwards, so the private key doesn't sit in Files.
#
# The tunnel accepts any address (allowed-address 0.0.0.0/0), but only the
# VPN network and the ISP system's network are routed through it -- never
# the customers' internet.
{
:local ifName "hasanet_vpn"
# The ISP system's LAN (the Pi), routed through the tunnel.
:local ispNet "192.168.58.0/24"
:local ispRegex "^192\\.168\\.58\\."

:if ([:pick [/system resource get version] 0 1] != "7") do={ :error "WireGuard needs RouterOS 7" }

# --- Read the UniFi file -------------------------------------------------
:local files [/file find where name~"\\.conf\$"]
:if ([:len $files] = 0) do={ :error "No .conf file in Files: upload the one downloaded from UniFi" }
:if ([:len $files] > 1) do={ :error "More than one .conf file in Files: keep only this router's" }
:local confFile [/file get ($files->0) name]
:local conf ("\n" . [/file get ($files->0) contents])
:if ([:len $conf] < 20) do={ :error ("Could not read " . $confFile) }

# "Key = value" -> value (spaces and Windows line ends trimmed).
:local getVal do={
    :local p [:find $c ("\n" . $k)]
    :if ([:typeof $p] = "nil") do={ :return "" }
    :local eq [:find $c "=" $p]
    :local e [:find $c "\n" $eq]
    :if ([:typeof $e] = "nil") do={ :set e [:len $c] }
    :local v [:pick $c ($eq + 1) $e]
    :while ([:len $v] > 0 && [:pick $v 0 1] = " ") do={ :set v [:pick $v 1 [:len $v]] }
    :while ([:len $v] > 0 && ([:pick $v ([:len $v] - 1)] = " " || [:pick $v ([:len $v] - 1)] = "\r")) do={
        :set v [:pick $v 0 ([:len $v] - 1)]
    }
    :return $v
}

:local privKey [$getVal c=$conf k="PrivateKey"]
:local pubKey [$getVal c=$conf k="PublicKey"]
:local psk [$getVal c=$conf k="PresharedKey"]
:local addr [$getVal c=$conf k="Address"]
:local endpoint [$getVal c=$conf k="Endpoint"]

# Address may list IPv4 and IPv6: keep the IPv4 one.
:local comma [:find $addr ","]
:if ([:typeof $comma] != "nil") do={ :set addr [:pick $addr 0 $comma] }
:if ([:typeof [:find $addr "/"]] = "nil") do={ :set addr ($addr . "/32") }
:local colon [:find $endpoint ":"]
:if ([:typeof $colon] = "nil") do={ :error "Endpoint in the .conf has no port" }
:local epAddr [:pick $endpoint 0 $colon]
:local epPort [:pick $endpoint ($colon + 1) [:len $endpoint]]

:if ([:len $privKey] = 0 || [:len $pubKey] = 0 || [:len $addr] < 9 || [:len $epAddr] = 0) do={
    :error "The .conf is missing PrivateKey, PublicKey, Address or Endpoint"
}
:local ip [:toip [:pick $addr 0 [:find $addr "/"]]]
:if ([:typeof $ip] != "ip") do={ :error ("Not an IPv4 address: " . $addr) }
:local vpnNet ((($ip & 255.255.255.0)) . "/24")
:local vpnGateway (($ip & 255.255.255.0) + 1)

# --- Remove what an earlier run added ------------------------------------
:do { /tool netwatch remove [find comment="WireGuard watchdog"] } on-error={}
/ip firewall filter remove [find in-interface=$ifName]
/ip route remove [find gateway=$ifName]
/ip address remove [find interface=$ifName]
/interface wireguard peers remove [find interface=$ifName]
/interface wireguard remove [find name=$ifName]

# --- Create --------------------------------------------------------------
# Most MikroTiks have no battery clock, and the VPN server silently ignores
# handshakes from a router whose date is behind: keep the time right.
/system ntp client set enabled=yes servers=time.cloudflare.com,pool.ntp.org

/interface wireguard add name=$ifName private-key=$privKey
:local peer [/interface wireguard peers add interface=$ifName public-key=$pubKey endpoint-address=$epAddr \
    endpoint-port=$epPort allowed-address=0.0.0.0/0 persistent-keepalive=25s]
:if ([:len $psk] > 0) do={ /interface wireguard peers set $peer preshared-key=$psk }
/ip address add address=$addr interface=$ifName comment="WireGuard (UniFi)"
/ip route add dst-address=$vpnNet gateway=$ifName comment="WireGuard (UniFi)"
# Not when this router is itself on the ISP system's LAN.
:if ([:len [/ip address find where address~$ispRegex]] = 0) do={
    /ip route add dst-address=$ispNet gateway=$ifName comment="ISP system via WireGuard"
}

# Let the ISP system in over the tunnel, above any drop rule.
:local rules [/ip firewall filter find where dynamic=no]
:if ([:len $rules] > 0) do={
    /ip firewall filter add chain=input in-interface=$ifName action=accept comment="ISP system via WireGuard" \
        place-before=($rules->0)
} else={
    /ip firewall filter add chain=input in-interface=$ifName action=accept comment="ISP system via WireGuard"
}

# Restart the tunnel when the VPN gateway stops answering (a stale
# connection after an internet blip otherwise keeps it down).
/tool netwatch add host=$vpnGateway interval=30s timeout=2s comment="WireGuard watchdog" \
    down-script=("/ip firewall connection remove [find where dst-address~\"" . $epAddr . "\"]; " . \
        "/interface wireguard peers disable [find interface=" . $ifName . "]; :delay 2s; " . \
        "/interface wireguard peers enable [find interface=" . $ifName . "]")

/file remove [find name=$confFile]

:delay 5s
:put ("WireGuard " . $ifName . ": " . $addr . " via " . $epAddr . ":" . $epPort)
:put ("Last handshake: " . [/interface wireguard peers get $peer last-handshake] . " (empty = not yet; check again in a minute)")
:put ("In the ISP system, set this router's IP address to " . [:pick $addr 0 [:find $addr "/"]])
}
