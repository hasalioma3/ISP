import { useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import toast from 'react-hot-toast';
import { MapPin, Users, Wallet, Wifi } from 'lucide-react';
import { accessPointsAPI, adminAPI, analyticsAPI, hotspotLocationsAPI } from '../../services/api';
import { useAuthStore } from '../../store/authStore';
import {
    Chip, EmptyState, KpiCard, Panel, PanelHeader, ShellHeader, Skeleton,
    formatCompact, formatCount, formatDateEAT, formatKES, timeAgo,
} from '../../components/savanna';
import PeriodPicker, { periodLabel, thisMonth, type Period } from '../../components/PeriodPicker';
import { RankBars, SERIES_COLORS, SERIES_OTHER, StackedBars, type StackSeries } from '../../components/savanna/charts';


type SpotRow = {
    key: string;
    on_wifi: number;
    router: number | null;
    router_name: string;
    hotspot_server: string;
    name: string;
    named: boolean;
    online_now: number;
    users: number;
    data_gb: number;
    last_used: string | null;
    sales_count: number;
    sales_amount: number;
    sales_at_purchase: number;
    access_points: string[];
    voucher_count: number;
    voucher_value: number;
    total_value: number;
};

type ServerRow = {
    router: number;
    router_name: string;
    router_reachable: boolean;
    hotspot_server: string;
    interface: string;
    disabled: boolean;
    location_id: number | null;
    location_name: string | null;
    location_access_points: number;
};

/**
 * Hotspot spots: what each one is used for and what it brings in. A spot
 * is one hotspot server on one router; naming them is the second panel.
 * Money is for admin/sales, naming for admin/technician (superusers both).
 */
export default function HotspotLocations() {
    const user = useAuthStore((s) => s.user);
    const role = user?.role || '';
    const canSeeReport = !!user?.is_superuser || ['admin', 'sales'].includes(role);
    const canName = !!user?.is_superuser || ['admin', 'technician'].includes(role);
    // The current calendar month by default; any period can be picked.
    const [period, setPeriod] = useState<Period>(thisMonth);
    const [openSpot, setOpenSpot] = useState<string | null>(null);

    const { start, end } = period;
    const { data: report, isLoading } = useQuery({
        queryKey: ['hotspot-locations-report', start, end],
        queryFn: async () => (await analyticsAPI.getHotspotLocations({ start_date: start, end_date: end })).data as Report,
        enabled: canSeeReport,
        refetchInterval: 60_000,
    });

    const rows = report?.results || [];
    const unused = report?.not_used_yet;
    const best = rows.find((r) => r.total_value > 0);
    const chart = useMemo(() => buildChart(report), [report]);
    const opened = rows.find((r) => r.key === openSpot);

    return (
        <div className="space-y-[18px]">
            <ShellHeader
                title="Hotspot sites"
                subtitle="Income, usage and devices per hotspot site"
                actions={canSeeReport ? (
                    // One period for everything on the page.
                    <PeriodPicker value={period} onChange={setPeriod} />
                ) : undefined}
            />

            {canSeeReport && (
                <>
                    <div className="grid grid-cols-1 gap-[18px] sm:grid-cols-2 xl:grid-cols-4">
                        <KpiCard highlight label={`Collected · ${periodLabel(period)}`} icon={Wallet} loading={isLoading}
                                 value={formatKES(report?.totals.total_value)} footnote="M-Pesa, cash & vouchers"
                                 sparkline={chart.totals} />
                        <KpiCard label="Top site" icon={MapPin} loading={isLoading}
                                 value={best ? best.name : '—'}
                                 footnote={best ? `${formatKES(best.total_value)} · ${Math.round((best.total_value / (report?.totals.total_value || 1)) * 100)}% of income` : 'no sales yet'} />
                        <KpiCard label="Online now" icon={Wifi} loading={isLoading} value={formatCount(report?.totals.online_now)}
                                 unit="signed in" footnote={`${rows.reduce((a, r) => a + r.on_wifi, 0)} on polled access points`} />
                        <KpiCard label={`Data · ${periodLabel(period)}`} icon={Users} loading={isLoading}
                                 value={report ? report.totals.data_gb.toFixed(1) : '—'} unit="GB" footnote="across all sites" />
                    </div>

                    <div className="grid grid-cols-1 gap-[18px] xl:grid-cols-3">
                        <Panel className="xl:col-span-2">
                            <PanelHeader
                                title="Income per site"
                                subtitle={`${report?.trend.bucket === 'week' ? 'Weekly' : 'Daily'}, KES · sales and vouchers, by where they were bought`}
                            />
                            {isLoading ? <Skeleton className="h-[280px] w-full" /> : !chart.series.length ? (
                                <EmptyState message="No income in this period." />
                            ) : (
                                <>
                                    <StackedBars
                                        data={chart.points}
                                        xKey="date"
                                        series={chart.series}
                                        formatX={(v: string) => formatDateEAT(`${v}T12:00:00+03:00`, { day: '2-digit', month: 'short' })}
                                        formatY={(v) => formatCompact(v)}
                                        formatTooltip={(v) => formatKES(v)}
                                    />
                                    <ul className="mt-4 flex flex-wrap gap-x-5 gap-y-2 text-[13px]">
                                        {chart.series.map((s) => (
                                            <li key={s.key} className="flex items-center gap-2">
                                                <span className="h-2.5 w-2.5 rounded-sm" style={{ background: s.color }} />
                                                <span className="text-foreground">{s.name}</span>
                                                <span className="num font-semibold text-foreground">{formatKES(s.total)}</span>
                                            </li>
                                        ))}
                                    </ul>
                                </>
                            )}
                        </Panel>
                        <Panel>
                            <PanelHeader title="Which site earns most" subtitle={`Total income, ${periodLabel(period)}`} />
                            {isLoading ? <Skeleton className="h-[240px] w-full" /> : !chart.series.length ? (
                                <EmptyState message="No income in this period." />
                            ) : (
                                <RankBars
                                    data={chart.series.map((s) => ({ name: s.name, value: s.total, color: s.color }))}
                                    formatValue={(v) => formatKES(v)}
                                />
                            )}
                        </Panel>
                    </div>

                    <Panel>
                        <PanelHeader
                            title="By site"
                            subtitle="Click a site to see the devices on it now. A sale counts where the buyer was when paying (from the access points), else where it was first used."
                        />
                        {isLoading ? (
                            <div className="space-y-2">{[...Array(5)].map((_, i) => <Skeleton key={i} className="h-12 w-full" />)}</div>
                        ) : !rows.length ? (
                            <EmptyState message="No hotspot usage or sales in this period." />
                        ) : (
                            <div className="-mx-1 overflow-x-auto">
                                <table className="w-full border-collapse text-[13.5px]">
                                    <thead>
                                        <tr>
                                            {['Site', 'Online', 'Users', 'Data', 'Sales', 'Vouchers', 'Total', 'Last used'].map((c, i) => (
                                                <th key={c} className={`border-b border-border px-3 pb-2.5 text-[11.5px] font-semibold uppercase tracking-[0.06em] text-faint ${i === 0 ? 'text-left' : 'text-right'}`}>{c}</th>
                                            ))}
                                        </tr>
                                    </thead>
                                    <tbody>
                                        {rows.map((r) => (
                                            <tr key={r.key} onClick={() => setOpenSpot(openSpot === r.key ? null : r.key)}
                                                className={`cursor-pointer border-b border-border-soft last:border-0 hover:bg-secondary/60 ${openSpot === r.key ? 'bg-secondary/60' : ''}`}>
                                                <td className="px-3 py-3">
                                                    <p className="flex items-center gap-2 font-semibold text-foreground">
                                                        {chart.colorOf[r.key] && <span className="h-2.5 w-2.5 shrink-0 rounded-sm" style={{ background: chart.colorOf[r.key] }} />}
                                                        {r.name}
                                                    </p>
                                                    <p className="text-[12px] text-faint">
                                                        {r.router_name}
                                                        {r.access_points.length > 0
                                                            ? ` · ${r.access_points.join(', ')}`
                                                            : ` · ${r.hotspot_server || 'server not recorded'}`}
                                                        {!r.named && r.hotspot_server && <span className="ml-1.5 text-warn">not named yet</span>}
                                                    </p>
                                                </td>
                                                <td className="num px-3 py-3 text-right">
                                                    {r.online_now ? <Chip>{r.online_now}</Chip> : <span className="text-faint">0</span>}
                                                    {r.on_wifi > 0 && <p className="text-[12px] text-faint">{r.on_wifi} on Wi-Fi</p>}
                                                </td>
                                                <td className="num px-3 py-3 text-right text-muted-foreground">{formatCount(r.users)}</td>
                                                <td className="num px-3 py-3 text-right text-muted-foreground">{r.data_gb.toFixed(2)} GB</td>
                                                <td className="num px-3 py-3 text-right text-muted-foreground">
                                                    {formatKES(r.sales_amount)}
                                                    <p className="text-[12px] text-faint" title="Placed by where the buyer's device was when paying; the rest by where it was first used">
                                                        {r.sales_count} sale{r.sales_count === 1 ? '' : 's'}{r.sales_at_purchase ? ` · ${r.sales_at_purchase} at purchase` : ''}
                                                    </p>
                                                </td>
                                                <td className="num px-3 py-3 text-right text-muted-foreground">
                                                    {formatKES(r.voucher_value)}<p className="text-[12px] text-faint">{r.voucher_count} redeemed</p>
                                                </td>
                                                <td className="num px-3 py-3 text-right font-semibold text-foreground">{formatKES(r.total_value)}</td>
                                                <td className="px-3 py-3 text-right text-[12.5px] text-faint">{r.last_used ? timeAgo(r.last_used) : '—'}</td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        )}
                        {unused && (unused.sales_count > 0 || unused.voucher_count > 0) && (
                            <p className="mt-3 text-[12.5px] text-muted-foreground">
                                Not used yet: {unused.sales_count} sale(s) ({formatKES(unused.sales_amount)}) and {unused.voucher_count} voucher(s)
                                ({formatKES(unused.voucher_value)}) bought in this period haven't been used, so they have no site yet. They're included in the total above.
                            </p>
                        )}
                    </Panel>

                    {opened && <SiteDevices spot={opened} start={start} onClose={() => setOpenSpot(null)} />}
                </>
            )}

            {canName && <AccessPoints />}
            {canName && <NameSpots />}
        </div>
    );
}

type Report = {
    results: SpotRow[];
    totals: { total_value: number; sales_amount: number; voucher_value: number; data_gb: number; online_now: number };
    not_used_yet: { sales_count: number; sales_amount: number; voucher_count: number; voucher_value: number };
    trend: { bucket: 'day' | 'week'; points: { date: string; values: Record<string, number> }[] };
};

/**
 * Chart data: the five biggest earners each get a fixed series colour and
 * the rest (plus income not placed at any site yet) fold into "Other", so
 * there are never more than six. Colours go to those five in the order of
 * their keys, not their rank: a site keeps its colour when the period
 * changes the ranking.
 */
function buildChart(report?: Report) {
    const empty = { series: [] as (StackSeries & { total: number })[], points: [] as Record<string, any>[],
                    totals: [] as number[], colorOf: {} as Record<string, string> };
    if (!report) return empty;
    const totals: Record<string, number> = {};
    report.trend.points.forEach((p) => Object.entries(p.values).forEach(([k, v]) => { totals[k] = (totals[k] || 0) + v; }));
    const names = Object.fromEntries(report.results.map((r) => [r.key, r.name]));
    const top = Object.keys(totals).filter((k) => k !== 'not-used' && totals[k] > 0)
        .sort((a, b) => totals[b] - totals[a]).slice(0, 5);
    const colorOf = Object.fromEntries([...top].sort().map((k, i) => [k, SERIES_COLORS[i]]));
    const series: (StackSeries & { total: number })[] = top.map((k) => ({ key: k, name: names[k] || k, color: colorOf[k], total: totals[k] }));
    const otherTotal = Object.entries(totals).filter(([k]) => !top.includes(k)).reduce((a, [, v]) => a + v, 0);
    if (otherTotal > 0) series.push({ key: 'other', name: 'Other', color: SERIES_OTHER, total: otherTotal });
    const points = report.trend.points.map((p) => {
        const row: Record<string, any> = { date: p.date };
        top.forEach((k) => { row[k] = p.values[k] || 0; });
        row.other = Object.entries(p.values).filter(([k]) => !top.includes(k)).reduce((a, [, v]) => a + v, 0);
        return row;
    });
    return {
        series, points, colorOf,
        totals: report.trend.points.map((p) => Object.values(p.values).reduce((a, v) => a + v, 0)),
    };
}

/** "9h 20m", "3 days", "12 min" until a future time. */
function timeUntil(iso: string) {
    const mins = Math.max(0, Math.round((new Date(iso).getTime() - Date.now()) / 60_000));
    if (mins < 60) return `${mins} min`;
    if (mins < 48 * 60) return `${Math.floor(mins / 60)}h ${mins % 60}m`;
    return `${Math.round(mins / 1440)} days`;
}

type SiteDevice = {
    mac: string;
    access_point: string | null;
    connected_since: string | null;
    signed_in: boolean;
    ip_address: string | null;
    session_data_mb: number | null;
    customer: { id: number; username: string; name: string; phone: string } | null;
    plan: { name: string; price: number; active: boolean; expires: string; data_used_gb: number; data_limit_gb: number | null } | null;
    data_in_range_gb: number;
    paid_in_range: number;
    paid_all_time: number;
};

/** The devices at one site right now, each with what its owner bought, used and paid. */
function SiteDevices({ spot, start, onClose }: { spot: SpotRow; start: string; onClose: () => void }) {
    const { data, isLoading } = useQuery({
        queryKey: ['hotspot-site-devices', spot.key, start],
        queryFn: async () => (await analyticsAPI.getHotspotSiteDevices({ spot: spot.key, start_date: start })).data as {
            results: SiteDevice[];
            access_points: string[];
        },
        refetchInterval: 30_000,
    });
    const devices = data?.results || [];
    const paid = devices.reduce((a, d) => a + d.paid_in_range, 0);
    return (
        <Panel>
            <PanelHeader
                title={`Devices at ${spot.name} now`}
                subtitle={`${devices.length} device(s)${data?.access_points.length ? ` on ${data.access_points.join(', ')}` : ''} · their owners paid ${formatKES(paid)} in this period`}
                action={<button onClick={onClose} className="text-[13px] font-semibold text-primary">Close</button>}
            />
            {isLoading ? (
                <div className="space-y-2">{[...Array(3)].map((_, i) => <Skeleton key={i} className="h-12 w-full" />)}</div>
            ) : !devices.length ? (
                <EmptyState message="No devices here right now." />
            ) : (
                <div className="-mx-1 overflow-x-auto">
                    <table className="w-full border-collapse text-[13.5px]">
                        <thead>
                            <tr>
                                {['Device', 'Customer', 'Plan bought', 'Data used', 'Paid', 'Status'].map((c, i) => (
                                    <th key={c} className={`border-b border-border px-3 pb-2.5 text-[11.5px] font-semibold uppercase tracking-[0.06em] text-faint ${i >= 3 && i <= 4 ? 'text-right' : 'text-left'}`}>{c}</th>
                                ))}
                            </tr>
                        </thead>
                        <tbody>
                            {devices.map((d) => (
                                <tr key={d.mac} className="border-b border-border-soft last:border-0">
                                    <td className="px-3 py-3">
                                        <p className="font-mono text-[12.5px] text-foreground">{d.mac}</p>
                                        <p className="text-[12px] text-faint">
                                            {[d.access_point, d.ip_address, d.connected_since ? `since ${timeAgo(d.connected_since)}` : null].filter(Boolean).join(' · ')}
                                        </p>
                                    </td>
                                    <td className="px-3 py-3">
                                        {d.customer ? (
                                            <>
                                                <p className="font-semibold text-foreground">{d.customer.name}</p>
                                                <p className="text-[12px] text-faint">{[d.customer.username !== d.customer.name ? d.customer.username : null, d.customer.phone].filter(Boolean).join(' · ')}</p>
                                            </>
                                        ) : <span className="text-faint">Hasn't bought on this device</span>}
                                    </td>
                                    <td className="px-3 py-3">
                                        {d.plan ? (
                                            <>
                                                <p className="text-foreground">{d.plan.name} <span className="text-faint">· {formatKES(d.plan.price)}</span></p>
                                                <p className={`text-[12px] ${d.plan.active ? 'text-faint' : 'text-bad'}`}>
                                                    {d.plan.active ? `expires in ${timeUntil(d.plan.expires)}` : 'expired'}
                                                </p>
                                            </>
                                        ) : <span className="text-faint">—</span>}
                                    </td>
                                    <td className="num px-3 py-3 text-right text-muted-foreground">
                                        {d.plan ? (
                                            <>
                                                <span className="font-semibold text-foreground">{d.plan.data_used_gb.toFixed(2)} GB</span>
                                                {d.plan.data_limit_gb ? ` of ${d.plan.data_limit_gb} GB` : ''}
                                                <p className="text-[12px] text-faint">on this plan{d.session_data_mb != null ? ` · ${d.session_data_mb} MB this session` : ''}</p>
                                            </>
                                        ) : '—'}
                                    </td>
                                    <td className="num px-3 py-3 text-right">
                                        {d.customer ? (
                                            <>
                                                <span className="font-semibold text-foreground">{formatKES(d.paid_in_range)}</span>
                                                <p className="text-[12px] text-faint">{formatKES(d.paid_all_time)} all time</p>
                                            </>
                                        ) : '—'}
                                    </td>
                                    <td className="px-3 py-3">
                                        {d.signed_in
                                            ? <span className="rounded-full bg-ok-bg px-2 py-0.5 text-[12px] font-semibold text-ok">Online</span>
                                            : <span className="rounded-full bg-chip px-2 py-0.5 text-[12px] font-semibold text-muted-foreground">On Wi-Fi, not signed in</span>}
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
            )}
        </Panel>
    );
}

/** Give each hotspot server on each router a spot name. */
function NameSpots() {
    const queryClient = useQueryClient();
    const { data: servers, isLoading } = useQuery({
        queryKey: ['hotspot-servers'],
        queryFn: async () => (await hotspotLocationsAPI.servers()).data as ServerRow[],
    });
    const [drafts, setDrafts] = useState<Record<string, string>>({});
    const keyOf = (s: ServerRow) => `${s.router}:${s.hotspot_server}`;

    const save = useMutation({
        mutationFn: async (s: ServerRow) => {
            const name = (drafts[keyOf(s)] ?? s.location_name ?? '').trim();
            if (!name) {
                if (!s.location_id) return;
                // A spot with access points stays (they still place devices
                // there); only its link to this hotspot server goes.
                if (s.location_access_points > 0) await hotspotLocationsAPI.update(s.location_id, { hotspot_server: '' });
                else await hotspotLocationsAPI.remove(s.location_id);
                return;
            }
            if (s.location_id) await hotspotLocationsAPI.update(s.location_id, { name });
            else await hotspotLocationsAPI.create({ router: s.router, hotspot_server: s.hotspot_server, name });
        },
        onSuccess: () => {
            toast.success('Saved');
            setDrafts({});
            queryClient.invalidateQueries({ queryKey: ['hotspot-servers'] });
            queryClient.invalidateQueries({ queryKey: ['hotspot-locations-report'] });
        },
        onError: (e: any) => toast.error(e.response?.data?.hotspot_server?.[0] || e.response?.data?.name?.[0] || 'Could not save'),
    });

    const unreachable = Array.from(new Set((servers || []).filter((s) => !s.router_reachable).map((s) => s.router_name)));

    return (
        <Panel>
            <PanelHeader
                title="Spots by hotspot server"
                subtitle="Only for spots on their own interface or VLAN. Spots sharing one are told apart by their access points (above). Clear a name to remove it."
            />
            {isLoading ? (
                <div className="space-y-2">{[...Array(3)].map((_, i) => <Skeleton key={i} className="h-11 w-full" />)}</div>
            ) : !servers?.length ? (
                <EmptyState message="No hotspot servers found on your routers yet." />
            ) : (
                <div className="divide-y divide-border-soft">
                    {servers.map((s) => {
                        const k = keyOf(s);
                        const value = drafts[k] ?? s.location_name ?? '';
                        const dirty = value.trim() !== (s.location_name ?? '');
                        return (
                            <div key={k} className="flex flex-wrap items-center gap-3 py-3">
                                <div className="min-w-[200px] flex-1">
                                    <p className="font-semibold text-foreground">{s.hotspot_server}</p>
                                    <p className="text-[12px] text-faint">
                                        {s.router_name}{s.interface ? ` · ${s.interface}` : ''}{s.disabled ? ' · disabled' : ''}
                                    </p>
                                </div>
                                <input
                                    value={value}
                                    onChange={(e) => setDrafts((d) => ({ ...d, [k]: e.target.value }))}
                                    placeholder="e.g. Market stage"
                                    className="h-10 w-full max-w-[260px] rounded-full border border-input bg-background px-4 text-[13.5px] text-foreground outline-none focus:ring-2 focus:ring-ring"
                                />
                                <button
                                    disabled={!dirty || save.isPending}
                                    onClick={() => save.mutate(s)}
                                    className="h-10 rounded-full bg-primary px-5 text-[13px] font-semibold text-primary-foreground disabled:opacity-40"
                                >
                                    Save
                                </button>
                            </div>
                        );
                    })}
                </div>
            )}
            {unreachable.length > 0 && (
                <p className="mt-3 text-[12.5px] text-muted-foreground">
                    Couldn't reach {unreachable.join(', ')} just now; only spots already seen in usage are listed for {unreachable.length === 1 ? 'it' : 'them'}.
                </p>
            )}
        </Panel>
    );
}

type AP = {
    id: number;
    location: number;
    location_name: string;
    name: string;
    kind: string;
    kind_display: string;
    ip_address: string;
    use_https: boolean;
    username: string;
    is_active: boolean;
    last_polled_at: string | null;
    last_ok_at: string | null;
    last_error: string;
    client_count: number;
};

const emptyForm = {
    location: '' as string, newLocation: '', router: '', kind: 'airos', name: '', ip_address: '', use_https: true,
    username: 'ubnt', password: '',
};

/**
 * The access points broadcasting the hotspot. Each is polled every minute
 * for the devices on it; that is what tells apart spots that share one
 * router port, and places a sale where the buyer was when paying.
 */
function AccessPoints() {
    const queryClient = useQueryClient();
    const { data: aps, isLoading } = useQuery({
        queryKey: ['access-points'],
        queryFn: async () => (await accessPointsAPI.list()).data as AP[],
        refetchInterval: 60_000,
    });
    const { data: locations } = useQuery({
        queryKey: ['hotspot-location-list'],
        queryFn: async () => (await hotspotLocationsAPI.list()).data as { id: number; name: string; router_name: string }[],
    });
    const { data: routers } = useQuery({
        queryKey: ['routers-for-spots'],
        queryFn: async () => {
            const data = (await adminAPI.getRouters()).data;
            return (Array.isArray(data) ? data : data.results || []) as { id: number; name: string }[];
        },
    });
    const [form, setForm] = useState(emptyForm);
    const [open, setOpen] = useState(false);
    const refresh = () => {
        queryClient.invalidateQueries({ queryKey: ['access-points'] });
        queryClient.invalidateQueries({ queryKey: ['hotspot-location-list'] });
        queryClient.invalidateQueries({ queryKey: ['hotspot-servers'] });
        queryClient.invalidateQueries({ queryKey: ['hotspot-locations-report'] });
    };
    const errorText = (e: any) => {
        const d = e.response?.data;
        if (!d) return 'Could not save';
        if (typeof d === 'string') return d;
        const first = Object.entries(d)[0];
        return first ? `${first[0]}: ${Array.isArray(first[1]) ? first[1][0] : first[1]}` : 'Could not save';
    };

    const add = useMutation({
        mutationFn: async () => {
            let location = Number(form.location);
            if (form.location === 'new') {
                location = (await hotspotLocationsAPI.create({
                    router: Number(form.router), hotspot_server: '', name: form.newLocation.trim(),
                })).data.id;
            }
            const ap = (await accessPointsAPI.create({
                location, name: form.name.trim(), kind: form.kind, ip_address: form.ip_address.trim(),
                use_https: form.use_https, username: form.username.trim(), password: form.password,
            })).data as AP;
            return (await accessPointsAPI.test(ap.id)).data as { success: boolean; clients?: number; error?: string };
        },
        onSuccess: (result) => {
            if (result.success) toast.success(`Added · ${result.clients} device(s) connected now`);
            else toast.error(`Added, but the first poll failed: ${result.error}`);
            setForm(emptyForm);
            setOpen(false);
            refresh();
        },
        onError: (e) => toast.error(errorText(e)),
    });
    const test = useMutation({
        mutationFn: async (id: number) => (await accessPointsAPI.test(id)).data as { success: boolean; clients?: number; error?: string },
        onSuccess: (r) => {
            if (r.success) toast.success(`${r.clients} device(s) connected`);
            else toast.error(r.error || 'Failed');
            refresh();
        },
    });
    const remove = useMutation({
        mutationFn: async (id: number) => accessPointsAPI.remove(id),
        onSuccess: () => { toast.success('Removed'); refresh(); },
    });

    const input = 'h-10 rounded-full border border-input bg-background px-4 text-[13.5px] text-foreground outline-none focus:ring-2 focus:ring-ring';
    const canSubmit = form.name.trim() && form.ip_address.trim() && form.username.trim() && form.password
        && (form.location === 'new' ? form.newLocation.trim() && form.router : form.location);

    return (
        <Panel>
            <PanelHeader
                title="Access points"
                subtitle="Each unit is asked every minute which devices are on it. It needs a fixed IP this server can reach."
                action={
                    <button onClick={() => setOpen((o) => !o)} className="h-9 rounded-full bg-primary px-4 text-[13px] font-semibold text-primary-foreground">
                        {open ? 'Close' : 'Add access point'}
                    </button>
                }
            />
            {open && (
                <div className="mb-5 grid grid-cols-1 gap-3 rounded-2xl bg-secondary/60 p-4 sm:grid-cols-2">
                    <select className={input} value={form.location} onChange={(e) => setForm({ ...form, location: e.target.value })}>
                        <option value="">Spot…</option>
                        {(locations || []).map((l) => <option key={l.id} value={l.id}>{l.name} ({l.router_name})</option>)}
                        <option value="new">+ New spot</option>
                    </select>
                    {form.location === 'new' ? (
                        <div className="flex gap-2">
                            <input className={`${input} min-w-0 flex-1`} placeholder="Spot name, e.g. Market" value={form.newLocation}
                                   onChange={(e) => setForm({ ...form, newLocation: e.target.value })} />
                            <select className={input} value={form.router} onChange={(e) => setForm({ ...form, router: e.target.value })}>
                                <option value="">Router…</option>
                                {(routers || []).map((r) => <option key={r.id} value={r.id}>{r.name}</option>)}
                            </select>
                        </div>
                    ) : <div className="hidden sm:block" />}
                    <select className={input} value={form.kind} onChange={(e) => {
                        // Factory defaults: airOS answers on https with user "ubnt",
                        // a standalone EAP on http with user "admin".
                        const airos = e.target.value === 'airos';
                        setForm({ ...form, kind: e.target.value, use_https: airos, username: airos ? 'ubnt' : 'admin' });
                    }}>
                        <option value="airos">Ubiquiti NanoStation (airOS)</option>
                        <option value="tplink_eap">TP-Link EAP110-Outdoor (standalone)</option>
                    </select>
                    <div className="hidden sm:block" />
                    <input className={input} placeholder="Unit name, e.g. Market NanoStation" value={form.name}
                           onChange={(e) => setForm({ ...form, name: e.target.value })} />
                    <input className={input} placeholder="IP address, e.g. 10.5.50.20" value={form.ip_address}
                           onChange={(e) => setForm({ ...form, ip_address: e.target.value })} />
                    <input className={input} placeholder="Username" value={form.username}
                           onChange={(e) => setForm({ ...form, username: e.target.value })} />
                    <input className={input} type="password" placeholder="Password" value={form.password}
                           onChange={(e) => setForm({ ...form, password: e.target.value })} />
                    <label className="flex items-center gap-2 text-[13px] text-muted-foreground">
                        <input type="checkbox" checked={form.use_https} onChange={(e) => setForm({ ...form, use_https: e.target.checked })} />
                        HTTPS (on for airOS, off for TP-Link by default)
                    </label>
                    <div className="flex items-center justify-end gap-3">
                        <button disabled={!canSubmit || add.isPending} onClick={() => add.mutate()}
                                className="h-10 rounded-full bg-primary px-5 text-[13px] font-semibold text-primary-foreground disabled:opacity-40">
                            {add.isPending ? 'Adding…' : 'Add and test'}
                        </button>
                    </div>
                </div>
            )}
            {isLoading ? (
                <div className="space-y-2">{[...Array(3)].map((_, i) => <Skeleton key={i} className="h-11 w-full" />)}</div>
            ) : !aps?.length ? (
                <EmptyState message="No access points yet. Add the units that broadcast your hotspot." />
            ) : (
                <div className="divide-y divide-border-soft">
                    {aps.map((ap) => (
                        <div key={ap.id} className="flex flex-wrap items-center gap-3 py-3">
                            <div className="min-w-[200px] flex-1">
                                <p className="font-semibold text-foreground">{ap.name}</p>
                                <p className="text-[12px] text-faint">{ap.location_name} · {ap.ip_address} · {ap.kind_display}</p>
                            </div>
                            <div className="min-w-[180px] text-[12.5px]">
                                {ap.last_error ? (
                                    <span className="text-bad">{ap.last_error}</span>
                                ) : ap.last_ok_at ? (
                                    <span className="text-ok">{ap.client_count} device(s) · {timeAgo(ap.last_ok_at)}</span>
                                ) : (
                                    <span className="text-faint">not polled yet</span>
                                )}
                            </div>
                            <button onClick={() => test.mutate(ap.id)} disabled={test.isPending}
                                    className="h-9 rounded-full border border-input px-4 text-[13px] font-semibold text-foreground disabled:opacity-40">
                                Test
                            </button>
                            <button onClick={() => { if (confirm(`Remove ${ap.name}? Its past sightings go too.`)) remove.mutate(ap.id); }}
                                    className="h-9 rounded-full px-3 text-[13px] font-semibold text-bad">
                                Remove
                            </button>
                        </div>
                    ))}
                </div>
            )}
        </Panel>
    );
}
