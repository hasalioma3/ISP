import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import toast from 'react-hot-toast';
import { Activity, Cpu, Gauge, Users } from 'lucide-react';
import { adminAPI, loadTestAPI } from '../../services/api';
import {
    Chip, EmptyState, KpiCard, Panel, PanelHeader, ShellHeader, Skeleton, StatusBadge, formatDateEAT,
} from '../../components/savanna';
import { AreaTrend, LineTrend, SERIES_COLORS } from '../../components/savanna/charts';

const ACTIVE = ['queued', 'preparing', 'running', 'stopping', 'cleaning'];

type Point = {
    t: number; cpu?: number; memory_pct?: number; ppp_test?: number; hotspot_test?: number;
    pppoe_up?: number; hotspot_up?: number; mbps?: number; failures?: number; router_error?: string;
};
type Summary = {
    cpu_peak?: number; cpu_avg?: number; memory_peak?: number; pppoe_up_peak?: number; hotspot_up_peak?: number;
    mbps_peak?: number; mbps_avg?: number; logins_ok?: number; logins_failed?: number; login_p50_ms?: number;
    login_p95_ms?: number; failure_reasons?: Record<string, number>; churn_cycles?: number;
    pppoe_target?: number; hotspot_target?: number;
};
type Test = {
    id: number; router: number | null; router_name: string; status: string; error: string;
    params: Record<string, any>; summary: Summary; timeline?: Point[]; log?: { t: string; m: string }[];
    created_at: string; started_at: string | null; finished_at: string | null;
};

const mmss = (s: number) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
const STATUS_TONE: Record<string, string> = {
    finished: 'bg-ok-bg text-ok', stopped: 'bg-chip text-muted-foreground', failed: 'bg-bad-bg text-bad',
};

/**
 * Load-test a router with simulated PPPoE and hotspot customers played by
 * the load-test agent (loadtest-agent/ on a Linux machine cabled to a
 * hotspot port). Superadmin only. Shows the router's CPU/memory and the
 * customers that are up, logins and throughput, live while a test runs.
 */
export default function LoadTest() {
    const queryClient = useQueryClient();
    const [selected, setSelected] = useState<number | null>(null);
    const [form, setForm] = useState({
        router: '', pppoe: 20, hotspot: 20, minutes: 5, ramp_per_second: 5, speed_mbps: 5,
        traffic: false, traffic_mbps: 1, churn: false, hold_min: 30, hold_max: 120,
    });

    const { data: agent, refetch: recheckAgent, isFetching: agentChecking } = useQuery({
        queryKey: ['loadtest-agent'],
        queryFn: async () => (await loadTestAPI.agent()).data as {
            reachable: boolean; error?: string; parent_iface?: string; traffic_url?: string; problems?: string[];
            busy?: boolean; pppoe_plugin?: string; dhcp_client?: string;
        },
    });
    const { data: routers } = useQuery({
        queryKey: ['loadtest-routers'],
        queryFn: async () => {
            const data = (await adminAPI.getRouters()).data;
            return (Array.isArray(data) ? data : data.results || []) as { id: number; name: string; ip_address: string }[];
        },
    });
    const { data: tests, isLoading: testsLoading } = useQuery({
        queryKey: ['loadtests'],
        queryFn: async () => (await loadTestAPI.list()).data as Test[],
        refetchInterval: (q) => ((q.state.data as Test[] | undefined)?.some((t) => ACTIVE.includes(t.status)) ? 4000 : 20000),
    });
    const running = tests?.find((t) => ACTIVE.includes(t.status));
    const shownId = selected ?? running?.id ?? tests?.[0]?.id ?? null;
    const { data: shown } = useQuery({
        queryKey: ['loadtest', shownId],
        queryFn: async () => (await loadTestAPI.get(shownId!)).data as Test,
        enabled: shownId != null,
        refetchInterval: (q) => (ACTIVE.includes((q.state.data as Test | undefined)?.status || '') ? 3000 : false),
    });
    useEffect(() => {
        if (!form.router && routers?.length) setForm((f) => ({ ...f, router: String(routers[0].id) }));
    }, [routers, form.router]);

    const refresh = () => {
        queryClient.invalidateQueries({ queryKey: ['loadtests'] });
        queryClient.invalidateQueries({ queryKey: ['loadtest'] });
    };
    const errorOf = (e: any, fallback: string) => e.response?.data?.error || fallback;
    const start = useMutation({
        mutationFn: async () => (await loadTestAPI.start({ ...form, router: Number(form.router) })).data as Test,
        onSuccess: (t) => { toast.success('Load test started'); setSelected(t.id); refresh(); },
        onError: (e) => toast.error(errorOf(e, 'Could not start the test')),
    });
    const stop = useMutation({
        mutationFn: async (id: number) => loadTestAPI.stop(id),
        onSuccess: () => { toast.success('Stopping: the test accounts are removed next'); refresh(); },
        onError: (e) => toast.error(errorOf(e, 'Could not stop the test')),
    });
    const cleanup = useMutation({
        mutationFn: async () => (await loadTestAPI.cleanup()).data as { success: string[] },
        onSuccess: (d) => toast.success(d.success.join(' · ') || 'Nothing to clean up'),
        onError: (e) => toast.error(errorOf(e, 'Clean-up failed')),
    });

    const agentReady = !!agent?.reachable && !(agent.problems || []).length;
    const [editingAgent, setEditingAgent] = useState(false);
    const { data: agentCfg } = useQuery({
        queryKey: ['loadtest-agent-settings'],
        queryFn: async () => (await loadTestAPI.agentSettings()).data as { url: string; token_set: boolean; from_environment: boolean },
    });
    const [agentForm, setAgentForm] = useState({ url: '', token: '' });
    const saveAgent = useMutation({
        mutationFn: async () => loadTestAPI.saveAgentSettings({ url: agentForm.url.trim(), token: agentForm.token.trim() || undefined }),
        onSuccess: () => {
            toast.success('Agent settings saved');
            setEditingAgent(false);
            queryClient.invalidateQueries({ queryKey: ['loadtest-agent-settings'] });
            recheckAgent();
        },
        onError: (e) => toast.error(errorOf(e, 'Could not save')),
    });
    const input = 'h-10 w-full rounded-full border border-input bg-background px-4 text-[13.5px] text-foreground outline-none focus:ring-2 focus:ring-ring disabled:opacity-50';
    const num = (key: keyof typeof form, label: string, hint?: string, step = 1) => (
        <label className="block text-[13px]">
            <span className="mb-1 block font-semibold text-foreground">{label}</span>
            <input type="number" step={step} className={input} value={form[key] as number} disabled={!!running}
                   onChange={(e) => setForm({ ...form, [key]: Number(e.target.value) })} />
            {hint && <span className="mt-1 block text-[12px] text-faint">{hint}</span>}
        </label>
    );

    return (
        <div className="space-y-[18px]">
            <ShellHeader title="Load test" subtitle="Simulated PPPoE and hotspot customers against a router" />

            <div className="grid grid-cols-1 gap-[18px] xl:grid-cols-3">
                <Panel className="xl:col-span-2">
                    <PanelHeader title="New test"
                                 subtitle="Test accounts are created through billing on the router you pick and removed when the test ends." />
                    <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                        <label className="block text-[13px] sm:col-span-3">
                            <span className="mb-1 block font-semibold text-foreground">Router</span>
                            <select className={input} value={form.router} disabled={!!running}
                                    onChange={(e) => setForm({ ...form, router: e.target.value })}>
                                {(routers || []).map((r) => <option key={r.id} value={r.id}>{r.name} ({r.ip_address})</option>)}
                            </select>
                        </label>
                        {num('pppoe', 'PPPoE customers', 'up to 500')}
                        {num('hotspot', 'Hotspot customers', 'up to 500')}
                        {num('minutes', 'Minutes', '1–60')}
                        {num('ramp_per_second', 'Logins per second', 'how fast they join')}
                        {num('speed_mbps', 'Plan speed (Mbps)', 'each test account')}
                        <div />
                        <label className="flex items-start gap-2 text-[13px] sm:col-span-3">
                            <input type="checkbox" className="mt-1" checked={form.traffic} disabled={!!running || !agent?.traffic_url}
                                   onChange={(e) => setForm({ ...form, traffic: e.target.checked })} />
                            <span>
                                <span className="font-semibold text-foreground">Traffic</span>: every connected customer downloads through the router.
                                {!agent?.traffic_url && <span className="block text-faint">Needs the agent's TRAFFIC_HOST (see its install guide).</span>}
                            </span>
                        </label>
                        {form.traffic && num('traffic_mbps', 'Mbps per customer', 'download rate each', 0.5)}
                        {form.traffic && <div className="hidden sm:block sm:col-span-2" />}
                        <label className="flex items-start gap-2 text-[13px] sm:col-span-3">
                            <input type="checkbox" className="mt-1" checked={form.churn} disabled={!!running}
                                   onChange={(e) => setForm({ ...form, churn: e.target.checked })} />
                            <span><span className="font-semibold text-foreground">Churn</span>: customers disconnect after a random time and reconnect, like phones roaming.</span>
                        </label>
                        {form.churn && num('hold_min', 'Stay connected at least (s)')}
                        {form.churn && num('hold_max', 'At most (s)')}
                    </div>
                    <div className="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-border-soft pt-4">
                        <p className="max-w-xl text-[12.5px] text-muted-foreground">
                            Real customers on this router share it with the test, and a big test can slow it down. Run it on a test
                            router, or at a quiet time.
                        </p>
                        <button onClick={() => start.mutate()} disabled={!!running || !agentReady || start.isPending || !form.router}
                                className="h-10 rounded-full bg-primary px-6 text-[13.5px] font-semibold text-primary-foreground disabled:opacity-40">
                            {start.isPending ? 'Starting…' : running ? 'A test is running' : 'Start test'}
                        </button>
                    </div>
                </Panel>

                <Panel>
                    <PanelHeader
                        title="Load-test agent"
                        subtitle="The Linux machine that plays the customers"
                        action={
                            <div className="flex gap-4">
                                <button onClick={() => { setAgentForm({ url: agentCfg?.url || '', token: '' }); setEditingAgent((v) => !v); }}
                                        className="text-[13px] font-semibold text-primary">{editingAgent ? 'Close' : 'Settings'}</button>
                                <button onClick={() => recheckAgent()} className="text-[13px] font-semibold text-primary">
                                    {agentChecking ? 'Checking…' : 'Check'}</button>
                            </div>
                        }
                    />
                    {editingAgent && (
                        <div className="mb-4 space-y-3 rounded-2xl bg-secondary/60 p-4">
                            <label className="block text-[13px]">
                                <span className="mb-1 block font-semibold text-foreground">Agent address</span>
                                <input className={input} placeholder="http://192.168.56.50:8765" value={agentForm.url}
                                       onChange={(e) => setAgentForm({ ...agentForm, url: e.target.value })} />
                            </label>
                            <label className="block text-[13px]">
                                <span className="mb-1 block font-semibold text-foreground">Token</span>
                                <input className={input} type="password" value={agentForm.token}
                                       placeholder={agentCfg?.token_set ? 'saved (leave blank to keep it)' : 'from the agent install output'}
                                       onChange={(e) => setAgentForm({ ...agentForm, token: e.target.value })} />
                                <span className="mt-1 block text-[12px] text-faint">AGENT_TOKEN in the agent's /etc/isp-loadtest.env</span>
                            </label>
                            <button onClick={() => saveAgent.mutate()} disabled={saveAgent.isPending}
                                    className="h-9 rounded-full bg-primary px-4 text-[13px] font-semibold text-primary-foreground disabled:opacity-40">
                                {saveAgent.isPending ? 'Saving…' : 'Save'}
                            </button>
                        </div>
                    )}
                    {!agent ? <Skeleton className="h-24 w-full" /> : (
                        <div className="space-y-2 text-[13.5px]">
                            <StatusBadge status={agentReady ? 'online' : 'offline'}
                                         label={agentReady ? (agent.busy ? 'Ready · busy' : 'Ready') : 'Not ready'} />
                            {!agent.reachable && !agentCfg?.url && !agentCfg?.from_environment && (
                                <p className="text-muted-foreground">Enter the agent's address and token under Settings.</p>
                            )}
                            {!agent.reachable && <p className="text-bad">{agent.error}</p>}
                            {(agent.problems || []).map((p) => <p key={p} className="text-bad">{p}</p>)}
                            {agent.reachable && (
                                <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-muted-foreground">
                                    <dt>Address</dt><dd className="text-foreground">{agentCfg?.url || (agentCfg?.from_environment ? 'from the environment file' : '—')}</dd>
                                    <dt>Customers on</dt><dd className="font-mono text-foreground">{agent.parent_iface}</dd>
                                    <dt>Traffic server</dt><dd className="text-foreground">{agent.traffic_url || 'off'}</dd>
                                    <dt>PPPoE / DHCP</dt><dd className="text-foreground">{agent.pppoe_plugin} · {agent.dhcp_client}</dd>
                                </dl>
                            )}
                        </div>
                    )}
                    <div className="mt-5 border-t border-border-soft pt-4">
                        <button onClick={() => { if (confirm('Remove every loadtest- account and plan from billing and the routers?')) cleanup.mutate(); }}
                                disabled={!!running || cleanup.isPending}
                                className="text-[13px] font-semibold text-bad disabled:opacity-40">
                            {cleanup.isPending ? 'Cleaning up…' : 'Clean up test accounts'}
                        </button>
                        <p className="mt-1 text-[12px] text-faint">Only needed if a test was cut off (e.g. the server restarted).</p>
                    </div>
                </Panel>
            </div>

            {shown && <TestView test={shown} onStop={() => stop.mutate(shown.id)} stopping={stop.isPending} />}

            <Panel>
                <PanelHeader title="Past tests" subtitle="Click one to see it" />
                {testsLoading ? <Skeleton className="h-24 w-full" /> : !tests?.length ? (
                    <EmptyState message="No load tests yet." />
                ) : (
                    <div className="-mx-1 overflow-x-auto">
                        <table className="w-full border-collapse text-[13.5px]">
                            <thead>
                                <tr>
                                    {['When', 'Router', 'Customers', 'Minutes', 'CPU peak', 'Logins ok / failed', 'p95 login', 'Status'].map((c) => (
                                        <th key={c} className="border-b border-border px-3 pb-2.5 text-left text-[11.5px] font-semibold uppercase tracking-[0.06em] text-faint">{c}</th>
                                    ))}
                                </tr>
                            </thead>
                            <tbody>
                                {tests.map((t) => (
                                    <tr key={t.id} onClick={() => setSelected(t.id)}
                                        className={`cursor-pointer border-b border-border-soft last:border-0 hover:bg-secondary/60 ${t.id === shownId ? 'bg-secondary/60' : ''}`}>
                                        <td className="px-3 py-2.5">{formatDateEAT(t.created_at, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })}</td>
                                        <td className="px-3 py-2.5 text-foreground">{t.router_name}</td>
                                        <td className="num px-3 py-2.5">{t.params.pppoe} PPPoE · {t.params.hotspot} hotspot{t.params.traffic ? ' · traffic' : ''}{t.params.churn ? ' · churn' : ''}</td>
                                        <td className="num px-3 py-2.5">{t.params.minutes}</td>
                                        <td className="num px-3 py-2.5">{t.summary.cpu_peak != null ? `${t.summary.cpu_peak}%` : '—'}</td>
                                        <td className="num px-3 py-2.5">{t.summary.logins_ok ?? '—'} / {t.summary.logins_failed ?? '—'}</td>
                                        <td className="num px-3 py-2.5">{t.summary.login_p95_ms != null ? `${(t.summary.login_p95_ms / 1000).toFixed(1)} s` : '—'}</td>
                                        <td className="px-3 py-2.5">
                                            <span className={`rounded-full px-2 py-0.5 text-[12px] font-semibold ${STATUS_TONE[t.status] || 'bg-warn-bg text-warn'}`}>{t.status}</span>
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
            </Panel>
        </div>
    );
}

function TestView({ test, onStop, stopping }: { test: Test; onStop: () => void; stopping: boolean }) {
    const timeline = test.timeline || [];
    const last = timeline[timeline.length - 1] || ({} as Point);
    const s = test.summary || {};
    const active = ACTIVE.includes(test.status);
    const pppoeTarget = s.pppoe_target ?? test.params.pppoe;
    const hotspotTarget = s.hotspot_target ?? test.params.hotspot;
    const reasons = Object.entries(s.failure_reasons || {}).sort((a, b) => b[1] - a[1]);
    const fmtT = (v: number) => mmss(v);

    return (
        <div className="space-y-[18px]">
            <Panel>
                <PanelHeader
                    title={`Test on ${test.router_name}`}
                    subtitle={`${test.params.pppoe} PPPoE + ${test.params.hotspot} hotspot · ${test.params.minutes} min · ${test.params.ramp_per_second}/s`
                        + `${test.params.traffic ? ` · ${test.params.traffic_mbps} Mbps each` : ''}${test.params.churn ? ` · churn ${test.params.hold_min}–${test.params.hold_max}s` : ''}`}
                    action={
                        <div className="flex items-center gap-3">
                            <Chip>{test.status}{active && last.t != null ? ` · ${mmss(last.t)}` : ''}</Chip>
                            {['queued', 'preparing', 'running'].includes(test.status) && (
                                <button onClick={onStop} disabled={stopping}
                                        className="h-9 rounded-full bg-red-700 px-4 text-[13px] font-semibold text-white disabled:opacity-50">
                                    Stop
                                </button>
                            )}
                        </div>
                    }
                />
                {test.error && <p className="mb-3 text-[13.5px] text-bad">{test.error}</p>}
                <div className="grid grid-cols-1 gap-[18px] sm:grid-cols-2 xl:grid-cols-4">
                    <KpiCard highlight label="PPPoE up" icon={Users}
                             value={`${(active ? last.pppoe_up : s.pppoe_up_peak) ?? 0} / ${pppoeTarget}`}
                             footnote={active ? 'connected now' : 'most at once'} />
                    <KpiCard label="Hotspot up" icon={Users}
                             value={`${(active ? last.hotspot_up : s.hotspot_up_peak) ?? 0} / ${hotspotTarget}`}
                             footnote={active ? 'logged in now' : 'most at once'} />
                    <KpiCard label="Router CPU" icon={Cpu} value={`${(active ? last.cpu : s.cpu_peak) ?? '—'}`} unit="%"
                             footnote={`peak ${s.cpu_peak ?? '—'}% · avg ${s.cpu_avg ?? '—'}% · memory peak ${s.memory_peak ?? '—'}%`} />
                    <KpiCard label="Logins" icon={Gauge}
                             value={`${s.logins_ok ?? 0}`} unit={`ok · ${s.logins_failed ?? 0} failed`}
                             footnote={`login time p50 ${s.login_p50_ms != null ? (s.login_p50_ms / 1000).toFixed(1) : '—'} s · p95 ${s.login_p95_ms != null ? (s.login_p95_ms / 1000).toFixed(1) : '—'} s`
                                 + (s.churn_cycles ? ` · ${s.churn_cycles} reconnects` : '')} />
                </div>
            </Panel>

            {timeline.length > 1 && (
                <div className="grid grid-cols-1 gap-[18px] xl:grid-cols-2">
                    <Panel>
                        <PanelHeader title="Customers connected" subtitle="Seen by the agent, by elapsed time" />
                        <LineTrend data={timeline} xKey="t" formatX={fmtT}
                                   series={[{ key: 'pppoe_up', name: 'PPPoE', color: SERIES_COLORS[0] },
                                            { key: 'hotspot_up', name: 'Hotspot', color: SERIES_COLORS[1] }]} />
                        <Legend items={[['PPPoE', SERIES_COLORS[0], `${last.pppoe_up ?? 0} / ${pppoeTarget}`],
                                        ['Hotspot', SERIES_COLORS[1], `${last.hotspot_up ?? 0} / ${hotspotTarget}`]]} />
                    </Panel>
                    <Panel>
                        <PanelHeader title="Router load" subtitle="CPU and memory, %" />
                        <LineTrend data={timeline} xKey="t" formatX={fmtT} yMax={100} formatTooltip={(v) => `${v}%`}
                                   series={[{ key: 'cpu', name: 'CPU', color: SERIES_COLORS[0] },
                                            { key: 'memory_pct', name: 'Memory', color: SERIES_COLORS[1] }]} />
                        <Legend items={[['CPU', SERIES_COLORS[0], `${last.cpu ?? '—'}%`],
                                        ['Memory', SERIES_COLORS[1], `${last.memory_pct ?? '—'}%`]]} />
                    </Panel>
                    {test.params.traffic && (
                        <Panel className="xl:col-span-2">
                            <PanelHeader title="Throughput through the router" subtitle={`Mbps · peak ${s.mbps_peak ?? '—'} · average ${s.mbps_avg ?? '—'}`} />
                            <AreaTrend data={timeline.map((p) => ({ ...p, mbps: p.mbps ?? 0 }))} xKey="t" yKey="mbps" name="Mbps"
                                       formatX={fmtT} formatTooltip={(v) => `${v} Mbps`} />
                        </Panel>
                    )}
                </div>
            )}

            <div className="grid grid-cols-1 gap-[18px] xl:grid-cols-2">
                <Panel>
                    <PanelHeader title="Why logins failed" subtitle="As the agent saw it" />
                    {!reasons.length ? <EmptyState message="No failures." /> : (
                        <ul className="space-y-2 text-[13.5px]">
                            {reasons.map(([reason, n]) => (
                                <li key={reason} className="flex justify-between gap-4">
                                    <span className="text-foreground">{reason}</span><span className="num font-semibold">{n}</span>
                                </li>
                            ))}
                        </ul>
                    )}
                </Panel>
                <Panel>
                    <PanelHeader title="Steps" subtitle="Preparing, running and cleaning up" />
                    <div className="max-h-64 space-y-1 overflow-y-auto text-[13px]">
                        {(test.log || []).map((l, i) => (
                            <p key={i}><span className="text-faint">{formatDateEAT(l.t, { hour: '2-digit', minute: '2-digit', second: '2-digit' })}</span>{' '}
                                <span className="text-foreground">{l.m}</span></p>
                        ))}
                        {active && <p className="flex items-center gap-2 text-faint"><Activity className="h-3.5 w-3.5 animate-pulse" /> working…</p>}
                    </div>
                </Panel>
            </div>
        </div>
    );
}

function Legend({ items }: { items: [string, string, string][] }) {
    return (
        <ul className="mt-3 flex flex-wrap gap-x-5 gap-y-1 text-[13px]">
            {items.map(([name, color, value]) => (
                <li key={name} className="flex items-center gap-2">
                    <span className="h-0.5 w-4 rounded" style={{ background: color }} />
                    <span className="text-foreground">{name}</span>
                    <span className="num font-semibold text-foreground">{value}</span>
                </li>
            ))}
        </ul>
    );
}
