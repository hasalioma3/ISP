import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { ArrowLeft, ArrowRight, Search } from 'lucide-react';
import { adminAPI } from '../services/api';
import PeriodPicker, { periodLabel, thisMonth, type Period } from './PeriodPicker';

/** Who took the hotspot free trial, and whether each went on to buy a package. */
export default function FreeTrialUses() {
    const [period, setPeriod] = useState<Period>(thisMonth());
    const [searchTerm, setSearchTerm] = useState('');
    const [search, setSearch] = useState('');
    const [page, setPage] = useState(1);

    useEffect(() => {
        const t = setTimeout(() => { setSearch(searchTerm.trim()); setPage(1); }, 300);
        return () => clearTimeout(t);
    }, [searchTerm]);
    useEffect(() => { setPage(1); }, [period]);

    const { data, isLoading } = useQuery({
        queryKey: ['free-trial-uses', period, search, page],
        queryFn: async () => (await adminAPI.getFreeTrialUses({
            page, search: search || undefined,
            start_date: period.start || undefined, end_date: period.end || undefined,
        })).data,
    });

    const rows: any[] = data?.results || [];
    const count = data?.count ?? 0;
    const bought = data?.bought_after ?? 0;
    const rate = count ? Math.round((bought / count) * 100) : 0;

    return (
        <div className="mt-5 border-t border-border pt-5">
            <div className="mb-3 flex flex-wrap items-end justify-between gap-3">
                <div>
                    <h3 className="text-sm font-bold text-foreground">Who used the trial</h3>
                    <p className="text-xs text-muted-foreground">
                        {periodLabel(period)}: {count} trial{count === 1 ? '' : 's'}, {bought} bought a package afterwards
                        {count ? ` (${rate}%)` : ''}.
                    </p>
                </div>
                <div className="flex h-9 items-center gap-2 rounded-full border border-input bg-card px-3">
                    <Search className="h-4 w-4 text-muted-foreground" />
                    <input
                        type="text" aria-label="Search trials" placeholder="Phone, device or account"
                        value={searchTerm} onChange={(e) => setSearchTerm(e.target.value)}
                        className="w-48 bg-transparent text-[13px] focus:outline-none"
                    />
                </div>
            </div>
            <div className="mb-3"><PeriodPicker value={period} onChange={setPeriod} allowAll /></div>

            <div className="overflow-x-auto rounded-lg border border-border">
                <table className="w-full text-[13px]">
                    <thead className="bg-secondary text-left text-muted-foreground">
                        <tr>
                            <th className="px-3 py-2 font-medium">When</th>
                            <th className="px-3 py-2 font-medium">Phone</th>
                            <th className="px-3 py-2 font-medium">Device (MAC)</th>
                            <th className="px-3 py-2 font-medium">Account</th>
                            <th className="px-3 py-2 text-right font-medium">Minutes</th>
                            <th className="px-3 py-2 font-medium">Bought after?</th>
                        </tr>
                    </thead>
                    <tbody>
                        {isLoading ? (
                            <tr><td colSpan={6} className="px-3 py-6 text-center text-muted-foreground">Loading…</td></tr>
                        ) : rows.length === 0 ? (
                            <tr><td colSpan={6} className="px-3 py-6 text-center text-muted-foreground">No trials in this period.</td></tr>
                        ) : rows.map((r) => (
                            <tr key={r.id} className="border-t border-border-soft">
                                <td className="px-3 py-2 whitespace-nowrap">
                                    {new Date(r.when).toLocaleString('en-GB', { timeZone: 'Africa/Nairobi', dateStyle: 'medium', timeStyle: 'short' })}
                                </td>
                                <td className="px-3 py-2 num">{r.phone_number}</td>
                                <td className="px-3 py-2 font-mono text-[12px]">{r.mac_address}</td>
                                <td className="px-3 py-2">{r.customer || '—'}</td>
                                <td className="px-3 py-2 text-right num">{r.minutes}</td>
                                <td className="px-3 py-2">
                                    {r.bought_after
                                        ? <span className="rounded-full bg-ok-bg px-2 py-0.5 text-[12px] font-semibold text-ok">Yes</span>
                                        : <span className="text-muted-foreground">No</span>}
                                </td>
                            </tr>
                        ))}
                    </tbody>
                </table>
            </div>

            {(data?.pages ?? 1) > 1 && (
                <div className="mt-3 flex items-center justify-end gap-3 text-[13px] text-muted-foreground">
                    Page {page} of {data.pages}
                    <button onClick={() => setPage((p) => Math.max(1, p - 1))} disabled={page <= 1} aria-label="Previous page"
                        className="grid h-8 w-8 place-items-center rounded-full border border-input disabled:opacity-40">
                        <ArrowLeft className="h-4 w-4" />
                    </button>
                    <button onClick={() => setPage((p) => p + 1)} disabled={page >= data.pages} aria-label="Next page"
                        className="grid h-8 w-8 place-items-center rounded-full border border-input disabled:opacity-40">
                        <ArrowRight className="h-4 w-4" />
                    </button>
                </div>
            )}
        </div>
    );
}
