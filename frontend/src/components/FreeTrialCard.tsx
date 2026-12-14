import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import toast from 'react-hot-toast';
import { Gift } from 'lucide-react';
import { adminAPI } from '../services/api';
import FreeTrialUses from './FreeTrialUses';

/**
 * Hotspot free trial settings (admin): on/off, how many minutes, how often
 * one device/phone may take it, and which hotspot plan's speed it uses.
 * Guests start it from the captive portal's "Try free" button.
 */
export default function FreeTrialCard({ plans }: { plans: any[] | undefined }) {
    const queryClient = useQueryClient();
    const { data } = useQuery({
        queryKey: ['free-trial-settings'],
        queryFn: async () => (await adminAPI.getFreeTrialSettings()).data,
    });
    const [form, setForm] = useState({ enabled: false, minutes: '30', every_days: '1', plan: '' });
    useEffect(() => {
        if (data) setForm({
            enabled: data.enabled, minutes: String(data.minutes), every_days: String(data.every_days),
            plan: data.plan ? String(data.plan) : '',
        });
    }, [data]);

    const save = useMutation({
        mutationFn: () => adminAPI.updateFreeTrialSettings({
            enabled: form.enabled, minutes: Number(form.minutes), every_days: Number(form.every_days),
            plan: form.plan ? Number(form.plan) : null,
        }),
        onSuccess: (res) => {
            queryClient.setQueryData(['free-trial-settings'], res.data);
            toast.success(res.data.enabled ? `Free trial on: ${res.data.minutes} minutes` : 'Free trial saved (off)');
        },
        onError: (err: any) => toast.error(err.response?.data?.error || 'Could not save the free trial'),
    });

    const hotspotPlans = (plans || []).filter((p) => p.service_type === 'hotspot');
    const every = Number(form.every_days);

    return (
        <div className="mb-6 rounded-2xl border border-border bg-card p-5 shadow-sm">
            <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
                <div className="flex items-start gap-3">
                    <Gift className="mt-0.5 h-5 w-5 text-primary" />
                    <div>
                        <h2 className="text-base font-bold text-foreground">Hotspot free trial</h2>
                        <p className="text-sm text-muted-foreground">
                            Guests tap "Try free" on the WiFi login page and get connected for a few minutes.
                            {data && ` Used ${data.used_today} time${data.used_today === 1 ? '' : 's'} today, ${data.used_last_7_days} in the last 7 days.`}
                        </p>
                    </div>
                </div>
                <label className="flex items-center gap-2 text-sm font-semibold">
                    <input type="checkbox" checked={form.enabled} onChange={(e) => setForm({ ...form, enabled: e.target.checked })} />
                    Offer a free trial
                </label>
            </div>
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                <div>
                    <label htmlFor="ft-minutes" className="mb-1 block text-sm font-medium text-foreground/80">Minutes given</label>
                    <input id="ft-minutes" type="number" min={1} max={1440} value={form.minutes}
                        onChange={(e) => setForm({ ...form, minutes: e.target.value })}
                        className="w-full rounded-lg border px-3 py-2" />
                </div>
                <div>
                    <label htmlFor="ft-every" className="mb-1 block text-sm font-medium text-foreground/80">One trial every (days)</label>
                    <input id="ft-every" type="number" min={0} max={365} value={form.every_days}
                        onChange={(e) => setForm({ ...form, every_days: e.target.value })}
                        className="w-full rounded-lg border px-3 py-2" />
                    <p className="mt-1 text-xs text-muted-foreground">
                        {every === 0 ? 'Only once ever per device and phone number.'
                            : `Each device and phone number can take one trial every ${every} day${every === 1 ? '' : 's'}.`}
                    </p>
                </div>
                <div>
                    <label htmlFor="ft-plan" className="mb-1 block text-sm font-medium text-foreground/80">Speed (from plan)</label>
                    <select id="ft-plan" value={form.plan} onChange={(e) => setForm({ ...form, plan: e.target.value })}
                        className="w-full rounded-lg border px-3 py-2">
                        <option value="">Choose a hotspot plan...</option>
                        {hotspotPlans.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
                    </select>
                    <p className="mt-1 text-xs text-muted-foreground">Uses that plan's speed and routers; its price is ignored.</p>
                </div>
            </div>
            <div className="mt-4 flex justify-end">
                <button onClick={() => save.mutate()} disabled={save.isPending}
                    className="rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground disabled:opacity-50">
                    {save.isPending ? 'Saving...' : 'Save free trial'}
                </button>
            </div>
            <FreeTrialUses />
        </div>
    );
}
