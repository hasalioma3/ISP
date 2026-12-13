#!/bin/bash
# Installs the load-test agent on a Debian/Ubuntu machine (run as root):
#   sudo ./install.sh <iface-cabled-to-a-hotspot-port> [this-machine's-LAN-address]
# e.g. sudo ./install.sh enx00e04c680001 192.168.56.40
# The second argument turns on traffic tests: an address of THIS machine on
# its other network card, on the router's WAN side (the same LAN as the
# billing server), so test traffic crosses the router.
set -e
IFACE="$1"
TRAFFIC_HOST="$2"
if [ -z "$IFACE" ]; then
    echo "usage: sudo $0 <iface-cabled-to-a-hotspot-port> [traffic-host-ip]"; exit 1
fi
apt-get update
apt-get install -y ppp iproute2 curl udhcpc python3
modprobe pppoe || true
echo pppoe > /etc/modules-load.d/isp-loadtest.conf

install -d /opt/isp-loadtest
install -m 755 "$(dirname "$0")/agent.py" /opt/isp-loadtest/agent.py

if [ ! -f /etc/isp-loadtest.env ]; then
    TOKEN=$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32)
    cat > /etc/isp-loadtest.env <<CONF
AGENT_TOKEN=$TOKEN
PARENT_IFACE=$IFACE
TRAFFIC_HOST=$TRAFFIC_HOST
AGENT_PORT=8765
TRAFFIC_PORT=8766
CONF
    chmod 600 /etc/isp-loadtest.env
fi
# The cable to the router carries only the simulated customers.
ip link set "$IFACE" up

cat > /etc/systemd/system/isp-loadtest.service <<UNIT
[Unit]
Description=ISP billing load-test agent
After=network-online.target

[Service]
EnvironmentFile=/etc/isp-loadtest.env
ExecStart=/usr/bin/python3 /opt/isp-loadtest/agent.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now isp-loadtest
sleep 1
systemctl --no-pager status isp-loadtest | head -5
echo
echo "Agent running. On the portal's Load Test page -> Load-test agent -> Settings, enter:"
echo "  Address: http://${TRAFFIC_HOST:-<this-machine-LAN-address>}:8765"
echo "  Token:   $(grep AGENT_TOKEN /etc/isp-loadtest.env | cut -d= -f2)"
