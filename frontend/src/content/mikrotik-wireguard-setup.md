# MikroTik: reaching a remote router over WireGuard

A router at another site (behind someone else's internet, with no public IP)
can't be reached by the billing portal directly. Instead it dials out to the
office UniFi's WireGuard VPN and gets a fixed VPN address (`192.168.4.x`); the
portal then reaches it at that address. Only the VPN and the portal's own
network go through the tunnel, never the customers' internet.

Needs RouterOS v7. Do Step 1 of *Setting up a router after a reset* first if
the router is freshly reset, so you can log in to it.

## Create a VPN client in UniFi

1. In UniFi open **Settings → VPN → VPN Server**, your WireGuard server, then
   **Clients → Add Client**. Name it after the router.
2. Note the **IP** it gives (e.g. `192.168.4.5`) and **download** the `.conf`
   file.

**One client per router.** Two routers on the same client keep knocking each
other off the VPN, and the portal reaches whichever connected last.

## Run the setup script on the router

1. Download **the setup script** (button above).
2. In Winbox open **Files** and drag in the router's `.conf` file and
   `mikrotik-wireguard-setup.rsc`. Only one `.conf` may be in Files.
3. Open **New Terminal** and run:

```
/import mikrotik-wireguard-setup.rsc
```

It reads the keys, address and server from the `.conf`, turns on automatic
time (NTP), creates the tunnel `hasanet_vpn`, routes the VPN and the portal's
network (`192.168.58.0/24`) through it, lets the portal in over it, adds a
watchdog that restarts the tunnel if it stalls, and deletes the `.conf` so
the private key doesn't stay in Files. It ends with:

```
WireGuard hasanet_vpn: 192.168.4.5/32 via 197.248.115.49:51820
Last handshake: 00:00:05
In the ISP system, set this router's IP address to 192.168.4.5
```

Running it again with a new `.conf` replaces the old tunnel.

## Check from the Pi

```
ping -c 5 192.168.4.5
cd ~/ISP && docker compose exec -T backend python -c "import socket; socket.create_connection(('192.168.4.5', 8728), 4); print('API reachable')"
```

Both must answer before the portal can use the router.

## Add it here

1. **Add Router** (or edit the existing one) with the router's **VPN
   address** as its IP address.
2. **Test Connection**, then **Provision**, **Sync Profiles** and **Sync
   Users**.

Factory Reset (keep access) keeps the tunnel, so the router comes back on the
same VPN address.

## When it won't connect

- **"Handshake did not complete" in the router's log:** the router's date is
  wrong. The VPN server ignores handshakes from a router whose clock is
  behind. Check `/system clock print` and `/system ntp client print`
  (`status: synchronized`).
- **The Pi gets "Destination Host Unreachable":** UniFi has no connected
  client on that address. Check the client list in UniFi, and that no other
  router or phone uses the same `.conf`.
- **The tunnel is up but the API doesn't answer:** check the accept rule is
  at the top: `/ip firewall filter print where in-interface=hasanet_vpn`.
