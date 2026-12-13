#!/usr/bin/env python3
"""
ISP billing load-test agent: plays many PPPoE and hotspot customers at once
so the billing portal can stress-test a MikroTik (Network -> Load test).

Run as root on a Linux machine whose PARENT_IFACE is cabled to one of the
router's hotspot ports. Each simulated customer gets its own network
namespace with a macvlan on PARENT_IFACE (its own MAC address), so the
router sees N separate devices:

- PPPoE customers dial with pppd (rp-pppoe plugin) inside their namespace;
- hotspot customers take a DHCP lease (udhcpc or dhclient) and log in by
  POSTing username/password to the hotspot's /login.

With traffic on, every connected customer keeps downloading from this
agent's own traffic server, reached THROUGH the router (TRAFFIC_HOST is
this machine's address on another network card, on the router's WAN
side), so the bytes cross the router's NAT, queues and FUP like real
customer traffic. With churn on, customers disconnect after a random
hold time and reconnect.

Standard library only. Needs: iproute2, ppp (pppd + pppoe plugin), curl,
and udhcpc or dhclient -- install.sh puts them in place.

API (header X-Agent-Token: $AGENT_TOKEN):
  GET  /health   tools found, interface, traffic server, problems
  POST /start    {pppoe: [{username, password}], hotspot: [...],
                  hotspot_gateway, seconds, ramp_per_second,
                  traffic: {enabled, mbps_per_client},
                  churn: {enabled, hold_min, hold_max}}
  GET  /status   counts, login times, failures, throughput
  POST /stop     ends the test, cleans up, returns the final status
"""
import glob
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = '1'
TOKEN = os.environ.get('AGENT_TOKEN', '')
PARENT = os.environ.get('PARENT_IFACE', 'eth1')
AGENT_PORT = int(os.environ.get('AGENT_PORT', '8765'))
TRAFFIC_HOST = os.environ.get('TRAFFIC_HOST', '')
TRAFFIC_PORT = int(os.environ.get('TRAFFIC_PORT', '8766'))
# Without a traffic server, a hotspot login is checked by fetching this
# (an IP, so no DNS is needed inside the namespaces): the hotspot redirects
# a device that isn't logged in to its /login page.
PROBE_URL = os.environ.get('PROBE_URL', 'http://1.1.1.1/')
MAX_ACCOUNTS = 500
NS_PREFIX = 'isplt'
# Every simulated customer's MAC starts with this (locally administered, so
# never a real vendor's), so the portal can find and remove the DHCP leases
# and hotspot hosts they leave on the router (LOADTEST_MAC_PREFIX).
MAC_PREFIX = '02:15:7e'
# Next to the agent, not in /run: Debian mounts /run noexec, and udhcpc then
# can't run its script -- it gets the lease but never sets the address.
UDHCPC_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'isplt-udhcpc.sh')


def sh(args, ns=None, timeout=30, check=False):
    if ns:
        args = ['ip', 'netns', 'exec', ns, *args]
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError(f"{' '.join(args)}: {result.stderr.strip() or result.returncode}")
    return result


def pppoe_plugin():
    for name in ('pppoe.so', 'rp-pppoe.so'):
        if glob.glob(f'/usr/lib/pppd/*/{name}') or glob.glob(f'/usr/lib/*/pppd/*/{name}'):
            return name
    return None


def dhcp_client():
    for tool in ('udhcpc', 'dhclient'):
        if shutil.which(tool):
            return tool
    if shutil.which('busybox'):
        return 'busybox udhcpc'
    return None


def bring_parent_up():
    """Switch PARENT_IFACE on, promiscuous. A USB adapter comes back
    switched off after a reboot or a USB reconnect (a VM re-attaching it),
    and then nothing the customers send leaves the machine. Promiscuous so
    replies to the customers' own MACs aren't filtered by adapters that
    only accept their own."""
    sh(['ip', 'link', 'set', PARENT, 'up', 'promisc', 'on'])


def parent_state():
    try:
        with open(f'/sys/class/net/{PARENT}/operstate') as f:
            return f.read().strip()
    except OSError:
        return 'missing'


def parent_mac():
    try:
        with open(f'/sys/class/net/{PARENT}/address') as f:
            return f.read().strip().upper()
    except OSError:
        return ''


def announce():
    """Send a few broadcast frames from PARENT_IFACE so the router it's
    cabled to learns our MAC on that port -- the portal then checks the
    router it's about to test really saw it (the cable could be on another
    router that happens to use the same hotspot network)."""
    import socket
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
    sock.bind((PARENT, 0))
    src = bytes.fromhex(parent_mac().replace(':', ''))
    frame = b'\xff' * 6 + src + b'\x88\xb5' + b'isp-loadtest-announce'.ljust(46, b'\0')
    for _ in range(3):
        sock.send(frame)
        time.sleep(0.2)
    sock.close()
    return parent_mac()


def problems():
    out = []
    if os.geteuid() != 0:
        out.append('the agent must run as root')
    if not os.path.exists(f'/sys/class/net/{PARENT}'):
        out.append(f'PARENT_IFACE {PARENT} does not exist')
    for tool in ('ip', 'curl'):
        if not shutil.which(tool):
            out.append(f'{tool} is not installed')
    if not shutil.which('pppd'):
        out.append('pppd is not installed (apt install ppp)')
    elif not pppoe_plugin():
        out.append('the pppd PPPoE plugin was not found')
    if not dhcp_client():
        out.append('no DHCP client (apt install udhcpc)')
    return out


# --- Traffic server (reached through the router) ---------------------------

class Counters:
    def __init__(self):
        self.lock = threading.Lock()
        self.down = 0
        self.up = 0

    def add(self, down=0, up=0):
        with self.lock:
            self.down += down
            self.up += up


TRAFFIC = Counters()
CHUNK = b'\0' * 65536


class TrafficHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == '/ping':
            self._reply(b'pong')
            return
        if url.path == '/down':
            mb = min(int((parse_qs(url.query).get('mb') or ['50'])[0]), 1000)
            self.send_response(200)
            self.send_header('Content-Length', str(mb * 1024 * 1024))
            self.end_headers()
            try:
                for _ in range(mb * 16):
                    self.wfile.write(CHUNK)
                    TRAFFIC.add(down=len(CHUNK))
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        while length > 0:
            got = self.rfile.read(min(length, 65536))
            if not got:
                break
            TRAFFIC.add(up=len(got))
            length -= len(got)
        self._reply(b'ok')

    def _reply(self, body):
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def traffic_url():
    return f'http://{TRAFFIC_HOST}:{TRAFFIC_PORT}' if TRAFFIC_HOST else ''


# --- Simulated customers ---------------------------------------------------

PPP_EXIT = {19: 'PPPoE login refused (auth failed)', 16: 'link dropped', 10: 'PPP negotiation failed',
            8: 'no PPPoE server answer', 15: 'peer not responding', 5: 'stopped'}


class Client(threading.Thread):
    def __init__(self, run, kind, index, username, password, start_delay):
        super().__init__(daemon=True)
        self.run_ = run
        self.kind = kind
        self.index = index
        self.username = username
        self.password = password
        self.start_delay = start_delay
        self.ns = f'{NS_PREFIX}{kind[0]}{index}'
        self.state = 'pending'
        self.proc = None
        self.unit = 1000 + (0 if kind == 'pppoe' else MAX_ACCOUNTS) + index

    # namespace with its own MAC on the cable to the router
    def _make_ns(self):
        sh(['ip', 'netns', 'del', self.ns])
        sh(['ip', 'netns', 'add', self.ns], check=True)
        tmp = f'isplt{self.unit}'
        mac = MAC_PREFIX + ':%02x:%02x:%02x' % tuple(random.randint(0, 255) for _ in range(3))
        sh(['ip', 'link', 'add', 'link', PARENT, 'name', tmp, 'address', mac, 'type', 'macvlan', 'mode', 'bridge'],
           check=True)
        sh(['ip', 'link', 'set', tmp, 'netns', self.ns], check=True)
        sh(['ip', 'link', 'set', tmp, 'name', 'eth0'], ns=self.ns, check=True)
        sh(['ip', 'link', 'set', 'lo', 'up'], ns=self.ns)
        sh(['ip', 'link', 'set', 'eth0', 'up'], ns=self.ns, check=True)

    def _drop_ns(self):
        for pid in sh(['ip', 'netns', 'pids', self.ns]).stdout.split():
            try:
                os.kill(int(pid), 9)
            except (OSError, ValueError):
                pass
        sh(['ip', 'netns', 'del', self.ns])

    def _ppp_log_tail(self):
        """pppd's own last words -- why a login really failed."""
        try:
            with open(f'/run/{self.ns}-pppd.log') as f:
                lines = [l.strip() for l in f if l.strip()]
        except OSError:
            return ''
        keep = [l for l in lines if re.search(r'(?i)fail|refus|timeout|timed out|error|PADO|PADS|PAP|CHAP|'
                                              r'auth|terminat|no response|unable', l)]
        return (keep or lines)[-1][:160] if (keep or lines) else ''

    def _connect_pppoe(self):
        log = f'/run/{self.ns}-pppd.log'
        open(log, 'w').close()
        self.proc = subprocess.Popen(
            ['ip', 'netns', 'exec', self.ns, 'pppd', 'plugin', pppoe_plugin(), 'eth0',
             'user', self.username, 'password', self.password, 'noauth', 'nodetach', 'noipdefault',
             'defaultroute', 'maxfail', '1', 'lcp-echo-interval', '10', 'lcp-echo-failure', '3',
             'unit', str(self.unit), 'novj', 'nodeflate', 'nobsdcomp', 'noaccomp', 'nopcomp', 'debug',
             'logfile', log],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 30
        while time.time() < deadline and not self.run_.stopping.is_set():
            code = self.proc.poll()
            if code is not None:
                detail = self._ppp_log_tail()
                reason = PPP_EXIT.get(code, f'pppd exited ({code})')
                return False, f'{reason}: {detail}' if detail else reason
            if 'inet ' in sh(['ip', '-4', 'addr', 'show', 'dev', f'ppp{self.unit}'], ns=self.ns).stdout:
                return True, None
            time.sleep(0.5)
        return False, 'PPPoE timed out'

    def _connect_hotspot(self):
        tool = dhcp_client()
        if 'udhcpc' in tool:
            cmd = tool.split() + ['-i', 'eth0', '-n', '-q', '-t', '6', '-T', '2', '-s', UDHCPC_SCRIPT]
        else:
            cmd = ['dhclient', '-1', '-pf', f'/run/{self.ns}.pid', '-lf', f'/run/{self.ns}.leases', 'eth0']
        if sh(cmd, ns=self.ns, timeout=40).returncode != 0:
            return False, 'no DHCP lease from the hotspot'
        gateway = self.run_.gateway
        login = sh(['curl', '-sS', '-m', '10', '-o', '/dev/null', '-w', '%{http_code}',
                    '--data-urlencode', f'username={self.username}', '--data-urlencode',
                    f'password={self.password}', f'http://{gateway}/login'], ns=self.ns, timeout=15)
        if login.returncode != 0:
            addr = sh(['ip', '-4', '-o', 'addr', 'show', 'dev', 'eth0'], ns=self.ns).stdout.split()
            mine = addr[3] if len(addr) > 3 else 'no address'
            return False, (f'hotspot login page unreachable ({login.stderr.strip()[:100] or login.returncode}; '
                           f'got {mine})')
        # The login page answers 200 whether the password was right or not,
        # so success is judged by traffic getting past the hotspot: our own
        # traffic server if there is one, else PROBE_URL -- a device that
        # isn't logged in is redirected to the hotspot's /login instead.
        for _ in range(5):
            if traffic_url():
                if sh(['curl', '-s', '-m', '5', f'{traffic_url()}/ping'], ns=self.ns, timeout=8).stdout == 'pong':
                    return True, None
            else:
                probe = sh(['curl', '-s', '-m', '5', '-o', '/dev/null', '-w', '%{http_code} %{redirect_url}',
                            PROBE_URL], ns=self.ns, timeout=8)
                code, _, target = probe.stdout.partition(' ')
                if probe.returncode == 0 and code != '000' and 'login' not in target:
                    return True, None
            time.sleep(1)
        return False, 'hotspot login refused (traffic still blocked)'

    def _disconnect(self):
        if self.kind == 'pppoe' and self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.kind == 'hotspot':
            sh(['curl', '-s', '-m', '5', '-o', '/dev/null', f'http://{self.run_.gateway}/logout'], ns=self.ns,
               timeout=8)
            sh(['ip', '-4', 'addr', 'flush', 'dev', 'eth0'], ns=self.ns)
        self.proc = None

    def _traffic(self, seconds):
        """Download from our traffic server at the per-client rate for
        `seconds` (or until stopped / the link drops)."""
        end = time.time() + seconds
        rate = max(1, int(self.run_.mbps_per_client * 125))  # KB/s
        while time.time() < end and not self.run_.stopping.is_set():
            if self.kind == 'pppoe' and self.proc and self.proc.poll() is not None:
                return False
            budget = max(1, int(end - time.time()))
            sh(['curl', '-s', '-o', '/dev/null', '-m', str(min(budget, 60)), '--limit-rate', f'{rate}k',
                f'{traffic_url()}/down?mb=200'], ns=self.ns, timeout=70)
        return True

    def _hold(self, seconds):
        end = time.time() + seconds
        while time.time() < end and not self.run_.stopping.is_set():
            if self.kind == 'pppoe' and self.proc and self.proc.poll() is not None:
                return False  # the router dropped it
            time.sleep(1)
        return True

    def run(self):
        if self.run_.stopping.wait(self.start_delay):
            return
        try:
            self._make_ns()
        except Exception as e:
            self.state = 'failed'
            self.run_.record(self.kind, False, None, f'could not create the test interface: {e}')
            return
        try:
            while not self.run_.stopping.is_set() and time.time() < self.run_.deadline:
                self.state = 'connecting'
                began = time.time()
                ok, reason = (self._connect_pppoe if self.kind == 'pppoe' else self._connect_hotspot)()
                self.run_.record(self.kind, ok, (time.time() - began) * 1000, reason)
                if not ok:
                    self.state = 'failed'
                    self._disconnect()
                    self.run_.stopping.wait(10)  # retry, so "up" shows what eventually works
                    continue
                self.state = 'up'
                left = self.run_.deadline - time.time()
                hold = min(left, random.uniform(*self.run_.hold)) if self.run_.churn else left
                stayed = (self._traffic if self.run_.traffic else self._hold)(hold)
                if not stayed:
                    self.run_.record(self.kind, None, None, 'session dropped by the router')
                self.state = 'down'
                self._disconnect()
                if self.run_.churn:
                    self.run_.cycle()
                    self.run_.stopping.wait(random.uniform(2, 10))
                elif stayed:
                    break
        finally:
            self._disconnect()
            self._drop_ns()
            self.state = 'done'


class Run:
    def __init__(self, spec):
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.started = time.time()
        self.deadline = self.started + int(spec.get('seconds') or 300)
        self.gateway = spec.get('hotspot_gateway') or ''
        traffic = spec.get('traffic') or {}
        churn = spec.get('churn') or {}
        self.traffic = bool(traffic.get('enabled')) and bool(traffic_url())
        self.mbps_per_client = float(traffic.get('mbps_per_client') or 1)
        self.churn = bool(churn.get('enabled'))
        self.hold = (float(churn.get('hold_min') or 30), float(churn.get('hold_max') or 120))
        self.latencies = {'pppoe': [], 'hotspot': []}
        self.ok = 0
        self.failed = 0
        self.failures = {}
        self.recent = []
        self.cycles = 0
        self.samples = []  # (time, bytes_down + bytes_up)
        ramp = max(1, int(spec.get('ramp_per_second') or 5))
        # Started `ramp` per second, PPPoE ones first.
        accounts = [('pppoe', i, a) for i, a in enumerate(spec.get('pppoe', []), 1)] + \
                   [('hotspot', i, a) for i, a in enumerate(spec.get('hotspot', []), 1)]
        self.clients = [Client(self, kind, i, a['username'], a['password'], n / ramp)
                        for n, (kind, i, a) in enumerate(accounts)]

    def start(self):
        for c in self.clients:
            c.start()
        threading.Thread(target=self._watch, daemon=True).start()

    def _watch(self):
        while not self.stopping.wait(1):
            with TRAFFIC.lock:
                total = TRAFFIC.down + TRAFFIC.up
            self.samples = [*self.samples[-30:], (time.time(), total)]
            if time.time() > self.deadline + 5 and all(c.state == 'done' or not c.is_alive() for c in self.clients):
                break

    def record(self, kind, ok, ms, reason):
        with self.lock:
            if ok:
                self.ok += 1
                self.latencies[kind].append(ms)
            elif ok is False:
                self.failed += 1
            if reason:
                self.failures[reason] = self.failures.get(reason, 0) + 1
                self.recent = [*self.recent[-19:], f'{kind}: {reason}']

    def cycle(self):
        with self.lock:
            self.cycles += 1

    def stop(self):
        self.stopping.set()
        for c in self.clients:
            c.join(timeout=20)

    def status(self):
        def kind_counts(kind):
            states = [c.state for c in self.clients if c.kind == kind]
            return {'target': len(states), **{s: states.count(s) for s in ('pending', 'connecting', 'up',
                                                                          'failed', 'down', 'done')}}
        all_ms = sorted(self.latencies['pppoe'] + self.latencies['hotspot'])
        mbps_now = None
        if len(self.samples) >= 2:
            (t0, b0), (t1, b1) = self.samples[max(0, len(self.samples) - 6)], self.samples[-1]
            mbps_now = round((b1 - b0) * 8 / max(t1 - t0, 0.001) / 1e6, 2)
        with TRAFFIC.lock:
            down, up = TRAFFIC.down, TRAFFIC.up
        elapsed = time.time() - self.started
        running = any(c.is_alive() for c in self.clients) and not self.stopping.is_set()
        return {
            'state': 'running' if running else 'done',
            'elapsed': round(elapsed), 'seconds': round(self.deadline - self.started),
            'pppoe': kind_counts('pppoe'), 'hotspot': kind_counts('hotspot'),
            'logins': {
                'ok': self.ok, 'failed': self.failed,
                'p50_ms': round(statistics.median(all_ms)) if all_ms else None,
                'p95_ms': round(all_ms[int(len(all_ms) * 0.95) - 1]) if len(all_ms) >= 2 else None,
            },
            'failures': dict(self.failures), 'recent_errors': list(self.recent),
            'traffic': {'enabled': self.traffic, 'bytes_down': down, 'bytes_up': up, 'mbps_now': mbps_now,
                        'mbps_avg': round((down + up) * 8 / max(elapsed, 1) / 1e6, 2)},
            'churn_cycles': self.cycles,
        }


CURRENT = {'run': None}


def cleanup_stale():
    for ns in sh(['ip', 'netns', 'list']).stdout.split('\n'):
        name = ns.split(' ')[0]
        if name.startswith(NS_PREFIX):
            for pid in sh(['ip', 'netns', 'pids', name]).stdout.split():
                try:
                    os.kill(int(pid), 9)
                except (OSError, ValueError):
                    pass
            sh(['ip', 'netns', 'del', name])


class Api(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorised(self):
        if not TOKEN or self.headers.get('X-Agent-Token') != TOKEN:
            self._send(401, {'error': 'bad token'})
            return False
        return True

    def do_GET(self):
        if not self._authorised():
            return
        run = CURRENT['run']
        if self.path == '/health':
            bring_parent_up()
            self._send(200, {'version': VERSION, 'parent_iface': PARENT, 'parent_mac': parent_mac(),
                             'parent_state': parent_state(),
                             'traffic_url': traffic_url(),
                             'pppoe_plugin': pppoe_plugin(), 'dhcp_client': dhcp_client(),
                             'problems': problems(), 'busy': bool(run and run.status()['state'] == 'running')})
        elif self.path == '/status':
            self._send(200, run.status() if run else {'state': 'idle'})
        else:
            self._send(404, {'error': 'not found'})

    def do_POST(self):
        if not self._authorised():
            return
        length = int(self.headers.get('Content-Length') or 0)
        try:
            spec = json.loads(self.rfile.read(length) or b'{}')
        except ValueError:
            self._send(400, {'error': 'bad JSON'})
            return
        run = CURRENT['run']
        if self.path == '/announce':
            bring_parent_up()
            try:
                self._send(200, {'mac': announce()})
            except OSError as e:
                self._send(500, {'error': f'could not send on {PARENT}: {e}'})
            return
        if self.path == '/start':
            if run and run.status()['state'] == 'running':
                self._send(409, {'error': 'a test is already running'})
                return
            issues = problems()
            if issues:
                self._send(400, {'error': '; '.join(issues)})
                return
            if len(spec.get('pppoe', [])) > MAX_ACCOUNTS or len(spec.get('hotspot', [])) > MAX_ACCOUNTS:
                self._send(400, {'error': f'at most {MAX_ACCOUNTS} accounts of each kind'})
                return
            if spec.get('hotspot') and not re.match(r'^[0-9.]+$', spec.get('hotspot_gateway') or ''):
                self._send(400, {'error': 'hotspot_gateway (an IPv4 address) is required for hotspot accounts'})
                return
            cleanup_stale()
            bring_parent_up()
            with TRAFFIC.lock:
                TRAFFIC.down = TRAFFIC.up = 0
            CURRENT['run'] = Run(spec)
            CURRENT['run'].start()
            self._send(200, {'started': len(CURRENT['run'].clients)})
        elif self.path == '/stop':
            if run:
                run.stop()
                cleanup_stale()
                self._send(200, run.status())
            else:
                self._send(200, {'state': 'idle'})
        else:
            self._send(404, {'error': 'not found'})


UDHCPC = """#!/bin/sh
# Minimal udhcpc script for the load-test namespaces: address + default route.
case "$1" in
  deconfig) ip -4 addr flush dev "$interface"; ip link set "$interface" up ;;
  bound|renew)
    ip -4 addr flush dev "$interface"
    ip addr add "$ip/${mask:-24}" dev "$interface"
    gw=$(echo "$router" | cut -d' ' -f1)
    [ -n "$gw" ] && ip route replace default via "$gw" dev "$interface" ;;
esac
exit 0
"""


def main():
    if not TOKEN:
        raise SystemExit('Set AGENT_TOKEN (see /etc/isp-loadtest.env).')
    with open(UDHCPC_SCRIPT, 'w') as f:
        f.write(UDHCPC)
    os.chmod(UDHCPC_SCRIPT, 0o755)
    cleanup_stale()
    bring_parent_up()
    if TRAFFIC_HOST:
        traffic = ThreadingHTTPServer(('0.0.0.0', TRAFFIC_PORT), TrafficHandler)
        threading.Thread(target=traffic.serve_forever, daemon=True).start()
    print(f'load-test agent {VERSION} on :{AGENT_PORT}, customers on {PARENT}, traffic {traffic_url() or "off"}',
          flush=True)
    ThreadingHTTPServer(('0.0.0.0', AGENT_PORT), Api).serve_forever()


if __name__ == '__main__':
    main()
