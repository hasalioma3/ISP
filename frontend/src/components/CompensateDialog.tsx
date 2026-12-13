import { useState } from 'react';
import { toast } from 'react-hot-toast';
import { Loader2, X } from 'lucide-react';
import { adminAPI } from '../services/api';

/**
 * Add days to PPPoE customers' end dates to make up for downtime on our
 * side: the ticked subscribers, or every PPPoE customer. Running plans move
 * out by the days given; ones that expired fewer days ago than that are
 * switched back on; older ones stay expired. No payment is recorded.
 */
export default function CompensateDialog({ ids, onClose, onDone }: {
    ids: number[];
    onClose: () => void;
    onDone: () => void;
}) {
    const [days, setDays] = useState('1');
    const [scope, setScope] = useState<'selected' | 'all'>(ids.length ? 'selected' : 'all');
    const [reason, setReason] = useState('');
    const [notify, setNotify] = useState(true);
    const [busy, setBusy] = useState(false);

    const n = Number(days);
    const valid = Number.isInteger(n) && n >= 1 && n <= 90;
    const who = scope === 'all' ? 'every PPPoE customer' : `${ids.length} ticked customer${ids.length === 1 ? '' : 's'}`;

    const submit = async () => {
        if (!valid) return;
        if (!window.confirm(`Add ${n} day${n === 1 ? '' : 's'} to ${who}?${notify ? ' Each one gets a message with their new end date.' : ''}`)) return;
        setBusy(true);
        try {
            const res = await adminAPI.compensate({
                days: n, notify, reason: reason.trim() || undefined,
                ...(scope === 'all' ? { all: true } : { customer_ids: ids }),
            });
            toast.success(res.data.message, { duration: 8000 });
            onDone();
        } catch (err: any) {
            toast.error(err.response?.data?.error || 'Could not extend the subscriptions');
        } finally {
            setBusy(false);
        }
    };

    return (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4" role="dialog" aria-modal="true">
            <div className="w-full max-w-md rounded-xl bg-card shadow-xl">
                <div className="flex items-start justify-between border-b p-5">
                    <div>
                        <h3 className="text-lg font-bold">Compensate for downtime</h3>
                        <p className="text-sm text-muted-foreground">Add days to PPPoE customers' end dates. No payment is recorded.</p>
                    </div>
                    <button onClick={onClose} aria-label="Close" className="p-1 text-muted-foreground hover:text-foreground">
                        <X className="h-5 w-5" />
                    </button>
                </div>
                <div className="space-y-4 p-5">
                    <fieldset className="space-y-2">
                        <legend className="mb-1 text-sm font-medium text-foreground/80">Who</legend>
                        <label className={`flex items-center gap-2 text-sm ${ids.length ? '' : 'opacity-50'}`}>
                            <input type="radio" name="scope" checked={scope === 'selected'} disabled={!ids.length}
                                onChange={() => setScope('selected')} />
                            The {ids.length} ticked customer{ids.length === 1 ? '' : 's'}
                        </label>
                        <label className="flex items-center gap-2 text-sm">
                            <input type="radio" name="scope" checked={scope === 'all'} onChange={() => setScope('all')} />
                            All PPPoE customers
                        </label>
                    </fieldset>
                    <div>
                        <label htmlFor="comp-days" className="mb-1 block text-sm font-medium text-foreground/80">Days to add</label>
                        <input id="comp-days" type="number" min={1} max={90} value={days}
                            onChange={(e) => setDays(e.target.value)}
                            className="w-28 rounded-lg border px-3 py-2" />
                    </div>
                    <div>
                        <label htmlFor="comp-reason" className="mb-1 block text-sm font-medium text-foreground/80">Reason (for the log)</label>
                        <input id="comp-reason" type="text" maxLength={200} placeholder="e.g. Fibre cut on 12 Dec"
                            value={reason} onChange={(e) => setReason(e.target.value)}
                            className="w-full rounded-lg border px-3 py-2" />
                    </div>
                    <label className="flex items-start gap-2 text-sm text-foreground/80">
                        <input type="checkbox" className="mt-0.5" checked={notify} onChange={(e) => setNotify(e.target.checked)} />
                        <span>Tell each customer their new end date (SMS/WhatsApp)</span>
                    </label>
                    <p className="text-xs text-muted-foreground">
                        Running plans move out by the days given. Plans that expired fewer days ago than that are switched
                        back on; older ones stay expired.
                    </p>
                </div>
                <div className="flex justify-end gap-2 border-t p-4">
                    <button onClick={onClose} className="rounded-lg border px-4 py-2 text-sm font-medium">Cancel</button>
                    <button onClick={submit} disabled={!valid || busy}
                        className="flex items-center gap-2 rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground disabled:opacity-50">
                        {busy && <Loader2 className="h-4 w-4 animate-spin" />}
                        Add {valid ? n : ''} day{n === 1 ? '' : 's'}
                    </button>
                </div>
            </div>
        </div>
    );
}
