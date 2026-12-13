# Load-test agent

Plays many PPPoE and hotspot customers at once so the billing portal can
stress-test a MikroTik (**Load Test** in the admin menu, superadmin only).

## What you need

- A Linux machine (Debian/Ubuntu laptop, mini-PC or VM with a passed-through
  NIC) with **two network connections**:
  1. **To the router under test:** a cable into one of its hotspot ports
     (`ether3` and up). Only the simulated customers use it: no IP on it.
     A USB-Ethernet adapter is fine.
  2. **To your LAN** (Wi-Fi or a second port), the same network as the billing
     server: the portal talks to the agent here, and with traffic tests on,
     the simulated customers download from the agent's traffic server through
     the router to this address.

## Install

```bash
# Copy this folder to the machine, then:
sudo ./install.sh <iface-cabled-to-the-router> [this-machine's-LAN-address]
# e.g.
sudo ./install.sh enx00e04c680001 192.168.56.40
```

Leave out the LAN address to skip traffic tests (logins and churn only).
The script installs `ppp`, `udhcpc`, `curl` and `iproute2`, writes
`/etc/isp-loadtest.env` with a random token, and starts the
`isp-loadtest` service. It prints the agent's address and token: enter
them on the portal's **Load Test** page under **Load-test agent → Settings**
(the token is stored encrypted). The agent card should then say **Ready**.

The adapter cabled to the router is switched on (promiscuous) by the agent
itself, so a reboot or a VM re-attaching a USB adapter needs nothing.
Before every test the portal checks the router really sees the agent's
adapter, so a cable on the wrong router stops the test before any account
is created.

**Running the agent in a VM on a Mac** (Parallels or UTM): give the VM the
USB-Ethernet adapter by USB passthrough (Parallels: Devices → USB &
Bluetooth → the adapter → Connect), and put the VM's own network card on
**Bridged** (Wi-Fi), not Shared, so the portal can reach it.

## How a test works

1. The portal creates a test PPPoE plan and a test hotspot plan (inactive, so
   nobody can buy them) on the router you picked, and `loadtest-p001...` /
   `loadtest-h001...` customers subscribed to them, activated the normal way.
2. The agent starts the customers at the chosen logins-per-second. Each one
   gets its own network namespace and MAC address on the cable, so the router
   sees separate devices:
   - **PPPoE customers** dial with `pppd`.
   - **Hotspot customers** take a DHCP lease and log in on the hotspot's
     `/login`. A login only counts once traffic gets past the hotspot.
   - With **traffic** on, each downloads at the chosen rate from the agent's
     traffic server, through the router.
   - With **churn** on, each disconnects after a random time and reconnects.
3. Every 5 seconds the portal records the router's CPU, memory and sessions,
   and the agent's logins, failures and throughput. You see this live on the
   page.
4. At the end (or on **Stop**), the agent removes its namespaces and the
   portal deletes every `loadtest-` account, plan and router entry.

If a test is cut off (the server restarted mid-test), press **Clean up test
accounts** on the Load Test page.

## Checking the agent by hand

```bash
sudo systemctl status isp-loadtest
curl -s -H "X-Agent-Token: $(sudo grep AGENT_TOKEN /etc/isp-loadtest.env | cut -d= -f2)" http://localhost:8765/health
```

`problems` lists anything missing (not root, interface name wrong, `pppd`
plugin or DHCP client not installed).
