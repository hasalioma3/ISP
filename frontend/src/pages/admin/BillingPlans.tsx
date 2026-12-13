import { useRef, useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { billingAPI, adminAPI } from '../../services/api';
import { Plus, Pencil, Trash2, X, Package, Download, Upload } from 'lucide-react';
import toast from 'react-hot-toast';
import { downloadBlob } from '../../utils/downloadBlob';
import { formatPlanDuration } from '../../components/savanna/format';
import FreeTrialCard from '../../components/FreeTrialCard';

const emptyForm = {
    name: '', description: '', service_type: 'pppoe',
    download_speed: 5, upload_speed: 5, price: '', currency: 'KES',
    duration_value: 30, duration_unit: 'days',
    data_limit_gb: '', fup_limit_gb: '', fup_download_speed: '', fup_upload_speed: '',
    daily_fup_limit_gb: '', daily_fup_download_speed: '', daily_fup_upload_speed: '',
    mikrotik_profile: '', is_active: true, is_promo: false, routers: [] as number[],
};

export default function BillingPlans() {
    const queryClient = useQueryClient();
    const [isFormOpen, setIsFormOpen] = useState(false);
    const [editingId, setEditingId] = useState<number | null>(null);
    const [form, setForm] = useState<any>(emptyForm);
    const [importResult, setImportResult] = useState<any>(null);
    const fileInputRef = useRef<HTMLInputElement>(null);

    const { data: plans, isLoading, isError } = useQuery({
        queryKey: ['billing-plans'],
        queryFn: async () => {
            const res = await billingAPI.getPlans();
            return res.data.results || res.data;
        }
    });

    const { data: routers } = useQuery({
        queryKey: ['routers'],
        queryFn: async () => {
            const res = await adminAPI.getRouters();
            return res.data.results || res.data;
        }
    });

    const resetForm = () => {
        setForm(emptyForm);
        setEditingId(null);
        setIsFormOpen(false);
    };

    const createMutation = useMutation({
        mutationFn: (data: any) => billingAPI.createPlan(data),
        onSuccess: () => {
            toast.success('Plan created');
            queryClient.invalidateQueries({ queryKey: ['billing-plans'] });
            resetForm();
        },
        onError: (err: any) => toast.error(formatError(err) || 'Failed to create plan')
    });

    const updateMutation = useMutation({
        mutationFn: ({ id, data }: { id: number; data: any }) => billingAPI.updatePlan(id, data),
        onSuccess: () => {
            toast.success('Plan updated');
            queryClient.invalidateQueries({ queryKey: ['billing-plans'] });
            resetForm();
        },
        onError: (err: any) => toast.error(formatError(err) || 'Failed to update plan')
    });

    const deleteMutation = useMutation({
        mutationFn: (id: number) => billingAPI.deletePlan(id),
        onSuccess: () => {
            toast.success('Plan deleted');
            queryClient.invalidateQueries({ queryKey: ['billing-plans'] });
        },
        onError: (err: any) => toast.error(formatError(err) || 'Failed to delete plan')
    });

    const openEdit = (plan: any) => {
        setForm({
            name: plan.name, description: plan.description || '', service_type: plan.service_type,
            download_speed: plan.download_speed, upload_speed: plan.upload_speed, price: plan.price,
            currency: plan.currency, duration_value: plan.duration_value, duration_unit: plan.duration_unit,
            data_limit_gb: plan.data_limit_gb ?? '', mikrotik_profile: plan.mikrotik_profile,
            fup_limit_gb: plan.fup_limit_gb ?? '',
            fup_download_speed: plan.fup_download_speed ?? '',
            fup_upload_speed: plan.fup_upload_speed ?? '',
            daily_fup_limit_gb: plan.daily_fup_limit_gb ?? '',
            daily_fup_download_speed: plan.daily_fup_download_speed ?? '',
            daily_fup_upload_speed: plan.daily_fup_upload_speed ?? '',
            is_active: plan.is_active, is_promo: plan.is_promo ?? false, routers: plan.routers || [],
        });
        setEditingId(plan.id);
        setIsFormOpen(true);
    };

    const handleSubmit = (e: React.FormEvent) => {
        e.preventDefault();
        const payload = {
            ...form,
            data_limit_gb: form.data_limit_gb === '' ? null : form.data_limit_gb,
            fup_limit_gb: form.fup_limit_gb === '' ? null : form.fup_limit_gb,
            fup_download_speed: form.fup_download_speed === '' ? null : form.fup_download_speed,
            fup_upload_speed: form.fup_upload_speed === '' ? null : form.fup_upload_speed,
            // Daily FUP is PPPoE-only; other plan types always send it blank.
            daily_fup_limit_gb: form.service_type !== 'pppoe' || form.daily_fup_limit_gb === '' ? null : form.daily_fup_limit_gb,
            daily_fup_download_speed: form.service_type !== 'pppoe' || form.daily_fup_download_speed === '' ? null : form.daily_fup_download_speed,
            daily_fup_upload_speed: form.service_type !== 'pppoe' || form.daily_fup_upload_speed === '' ? null : form.daily_fup_upload_speed,
        };
        if (editingId) {
            updateMutation.mutate({ id: editingId, data: payload });
        } else {
            createMutation.mutate(payload);
        }
    };

    const toggleRouter = (id: number) => {
        setForm((f: any) => ({
            ...f,
            routers: f.routers.includes(id) ? f.routers.filter((r: number) => r !== id) : [...f.routers, id],
        }));
    };

    const importMutation = useMutation({
        mutationFn: (file: File) => billingAPI.importPlansCSV(file),
        onSuccess: (res) => {
            setImportResult(res.data);
            queryClient.invalidateQueries({ queryKey: ['billing-plans'] });
            if (res.data.created_count > 0) toast.success(`Imported ${res.data.created_count} plan(s)`);
            if (res.data.error_count > 0) toast.error(`${res.data.error_count} row(s) failed`);
        },
        onError: (err: any) => toast.error(formatError(err) || 'Import failed'),
    });

    const handleDownloadTemplate = async () => {
        const res = await billingAPI.downloadPlanTemplate();
        downloadBlob(res.data, 'billing_plans_template.csv');
    };

    const handleFileSelected = (e: React.ChangeEvent<HTMLInputElement>) => {
        const file = e.target.files?.[0];
        if (file) importMutation.mutate(file);
        e.target.value = '';
    };

    return (
        <div>
            <div className="flex flex-wrap justify-between items-center gap-3 mb-6">
                <h1 className="text-2xl font-bold">Billing Plans</h1>
                <div className="flex flex-wrap gap-2">
                    <button
                        onClick={handleDownloadTemplate}
                        className="flex items-center px-4 py-2 border border-input text-foreground/80 rounded-lg hover:bg-secondary transition text-sm font-medium"
                    >
                        <Download className="h-4 w-4 mr-2" /> Download Template
                    </button>
                    <input ref={fileInputRef} type="file" accept=".csv" className="hidden" onChange={handleFileSelected} />
                    <button
                        onClick={() => fileInputRef.current?.click()}
                        disabled={importMutation.isPending}
                        className="flex items-center px-4 py-2 border border-input text-foreground/80 rounded-lg hover:bg-secondary transition text-sm font-medium disabled:opacity-50"
                    >
                        <Upload className="h-4 w-4 mr-2" /> {importMutation.isPending ? 'Importing...' : 'Import CSV'}
                    </button>
                    <button
                        onClick={() => { resetForm(); setIsFormOpen(true); }}
                        className="flex items-center px-4 py-2 bg-primary text-white rounded-lg hover:bg-primary/90 transition"
                    >
                        <Plus className="h-4 w-4 mr-2" /> Add Plan
                    </button>
                </div>
            </div>

            <FreeTrialCard plans={plans} />

            {importResult && (
                <div className="mb-6 bg-card rounded-2xl shadow-sm border border-border p-4">
                    <div className="flex justify-between items-start mb-2">
                        <h3 className="text-sm font-bold text-foreground">
                            Import Results: {importResult.created_count} created, {importResult.error_count} failed
                        </h3>
                        <button onClick={() => setImportResult(null)} className="text-muted-foreground hover:text-muted-foreground">
                            <X className="h-4 w-4" />
                        </button>
                    </div>
                    {importResult.errors?.length > 0 && (
                        <ul className="text-sm text-red-600 space-y-1 mt-2">
                            {importResult.errors.map((e: any, idx: number) => (
                                <li key={idx}>Row {e.row} ({e.name}): {e.error}</li>
                            ))}
                        </ul>
                    )}
                </div>
            )}

            {isFormOpen && (
                <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4">
                    <div className="bg-card rounded-xl shadow-xl w-full max-w-lg max-h-[90vh] overflow-y-auto">
                        <div className="flex justify-between items-center p-5 border-b">
                            <h2 className="text-lg font-semibold">{editingId ? 'Edit Plan' : 'Add Plan'}</h2>
                            <button onClick={resetForm} className="p-1 text-muted-foreground hover:text-muted-foreground">
                                <X className="h-5 w-5" />
                            </button>
                        </div>
                        <form onSubmit={handleSubmit} className="p-5 space-y-4">
                            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                                <div className="sm:col-span-2">
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Name</label>
                                    <input required className="w-full border rounded-lg px-3 py-2 text-sm" value={form.name}
                                        onChange={e => setForm({ ...form, name: e.target.value })} />
                                </div>
                                <div className="sm:col-span-2">
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Description</label>
                                    <textarea className="w-full border rounded-lg px-3 py-2 text-sm" rows={2} value={form.description}
                                        onChange={e => setForm({ ...form, description: e.target.value })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Service Type</label>
                                    <select className="w-full border rounded-lg px-3 py-2 text-sm" value={form.service_type}
                                        onChange={e => setForm({ ...form, service_type: e.target.value })}>
                                        <option value="pppoe">PPPoE</option>
                                        <option value="hotspot">Hotspot</option>
                                        <option value="static">Static IP</option>
                                    </select>
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">MikroTik Profile Name</label>
                                    <input required className="w-full border rounded-lg px-3 py-2 text-sm" value={form.mikrotik_profile}
                                        onChange={e => setForm({ ...form, mikrotik_profile: e.target.value })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Download (Mbps)</label>
                                    <input type="number" required min={1} className="w-full border rounded-lg px-3 py-2 text-sm" value={form.download_speed}
                                        onChange={e => setForm({ ...form, download_speed: Number(e.target.value) })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Upload (Mbps)</label>
                                    <input type="number" required min={1} className="w-full border rounded-lg px-3 py-2 text-sm" value={form.upload_speed}
                                        onChange={e => setForm({ ...form, upload_speed: Number(e.target.value) })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Price (KES)</label>
                                    <input type="number" required min={0} step="0.01" className="w-full border rounded-lg px-3 py-2 text-sm" value={form.price}
                                        onChange={e => setForm({ ...form, price: e.target.value })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Data Limit (GB, e.g. 0.5 = 500 MB, blank=unlimited)</label>
                                    <input type="number" min={0} step="0.001" className="w-full border rounded-lg px-3 py-2 text-sm" value={form.data_limit_gb}
                                        onChange={e => setForm({ ...form, data_limit_gb: e.target.value })} />
                                </div>
                                <div className="sm:col-span-2 border-t border-border pt-4">
                                    <h3 className="text-sm font-semibold text-foreground">Optional Fair Usage Policy</h3>
                                    <p className="text-xs text-muted-foreground mt-1">After this usage, the subscriber is throttled until renewal. Leave all fields blank to disable FUP; when a data cap is set, FUP must be lower.</p>
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">FUP Threshold (GB)</label>
                                    <input type="number" min={1} className="w-full border rounded-lg px-3 py-2 text-sm" value={form.fup_limit_gb}
                                        onChange={e => setForm({ ...form, fup_limit_gb: e.target.value })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">FUP Download (Mbps)</label>
                                    <input type="number" min={1} className="w-full border rounded-lg px-3 py-2 text-sm" value={form.fup_download_speed}
                                        onChange={e => setForm({ ...form, fup_download_speed: e.target.value })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">FUP Upload (Mbps)</label>
                                    <input type="number" min={1} className="w-full border rounded-lg px-3 py-2 text-sm" value={form.fup_upload_speed}
                                        onChange={e => setForm({ ...form, fup_upload_speed: e.target.value })} />
                                </div>
                                {form.service_type === 'pppoe' && (
                                    <>
                                        <div className="sm:col-span-2 border-t border-border pt-4">
                                            <h3 className="text-sm font-semibold text-foreground">Optional daily FUP (PPPoE)</h3>
                                            <p className="text-xs text-muted-foreground mt-1">Once a subscriber uses this much in one day, they drop to the daily speeds until midnight, then return to full speed automatically. Leave all three blank to turn it off.</p>
                                        </div>
                                        <div>
                                            <label className="block text-sm font-medium text-foreground/80 mb-1">Daily limit (GB per day)</label>
                                            <input type="number" min={0.1} step="0.1" className="w-full border rounded-lg px-3 py-2 text-sm" value={form.daily_fup_limit_gb}
                                                onChange={e => setForm({ ...form, daily_fup_limit_gb: e.target.value })} />
                                        </div>
                                        <div>
                                            <label className="block text-sm font-medium text-foreground/80 mb-1">Daily FUP download (Mbps)</label>
                                            <input type="number" min={1} className="w-full border rounded-lg px-3 py-2 text-sm" value={form.daily_fup_download_speed}
                                                onChange={e => setForm({ ...form, daily_fup_download_speed: e.target.value })} />
                                        </div>
                                        <div>
                                            <label className="block text-sm font-medium text-foreground/80 mb-1">Daily FUP upload (Mbps)</label>
                                            <input type="number" min={1} className="w-full border rounded-lg px-3 py-2 text-sm" value={form.daily_fup_upload_speed}
                                                onChange={e => setForm({ ...form, daily_fup_upload_speed: e.target.value })} />
                                        </div>
                                    </>
                                )}
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Duration</label>
                                    <input type="number" required min={1} className="w-full border rounded-lg px-3 py-2 text-sm" value={form.duration_value}
                                        onChange={e => setForm({ ...form, duration_value: Number(e.target.value) })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Duration Unit</label>
                                    <select className="w-full border rounded-lg px-3 py-2 text-sm" value={form.duration_unit}
                                        onChange={e => setForm({ ...form, duration_unit: e.target.value })}>
                                        <option value="minutes">Minutes</option>
                                        <option value="hours">Hours</option>
                                        <option value="days">Days</option>
                                        <option value="months">Months</option>
                                    </select>
                                </div>
                                <div className="sm:col-span-2">
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Apply to Routers (blank = all active routers)</label>
                                    <div className="flex flex-wrap gap-2">
                                        {routers?.map((r: any) => (
                                            <label key={r.id} className={`flex items-center px-3 py-1.5 rounded-lg border text-sm cursor-pointer ${form.routers.includes(r.id) ? 'bg-primary/10 border-primary/40 text-primary' : 'border-input text-muted-foreground'
                                                }`}>
                                                <input type="checkbox" className="mr-2" checked={form.routers.includes(r.id)}
                                                    onChange={() => toggleRouter(r.id)} />
                                                {r.name}
                                            </label>
                                        ))}
                                    </div>
                                </div>
                                <div className="sm:col-span-2 flex items-center gap-2">
                                    <input type="checkbox" id="is_active" checked={form.is_active}
                                        onChange={e => setForm({ ...form, is_active: e.target.checked })} />
                                    <label htmlFor="is_active" className="text-sm text-foreground/80">Active (visible to customers)</label>
                                </div>
                                <div className="sm:col-span-2 flex items-center gap-2">
                                    <input type="checkbox" id="is_promo" checked={form.is_promo}
                                        onChange={e => setForm({ ...form, is_promo: e.target.checked })} />
                                    <label htmlFor="is_promo" className="text-sm text-foreground/80">Promo plan (a device can redeem only one promo voucher per week)</label>
                                </div>
                            </div>
                            <div className="flex justify-end gap-3 pt-2 border-t">
                                <button type="button" onClick={resetForm} className="px-4 py-2 text-sm font-medium text-foreground/80 hover:bg-accent rounded-lg">
                                    Cancel
                                </button>
                                <button
                                    type="submit"
                                    disabled={createMutation.isPending || updateMutation.isPending}
                                    className="px-4 py-2 text-sm font-medium text-white bg-primary hover:bg-primary/90 rounded-lg disabled:opacity-50"
                                >
                                    {editingId ? 'Save Changes' : 'Create Plan'}
                                </button>
                            </div>
                        </form>
                    </div>
                </div>
            )}

            <div className="bg-card rounded-2xl shadow-sm border border-border overflow-hidden">
                <div className="overflow-x-auto">
                    <table className="min-w-full divide-y divide-border">
                        <thead className="bg-secondary">
                            <tr>
                                <th className="px-6 py-3 text-left text-xs font-medium text-muted-foreground uppercase">Plan</th>
                                <th className="px-6 py-3 text-left text-xs font-medium text-muted-foreground uppercase">Type</th>
                                <th className="px-6 py-3 text-left text-xs font-medium text-muted-foreground uppercase">Speed</th>
                                <th className="px-6 py-3 text-left text-xs font-medium text-muted-foreground uppercase">Price</th>
                                <th className="px-6 py-3 text-left text-xs font-medium text-muted-foreground uppercase">Duration</th>
                                <th className="px-6 py-3 text-left text-xs font-medium text-muted-foreground uppercase">Status</th>
                                <th className="px-6 py-3 text-right text-xs font-medium text-muted-foreground uppercase">Actions</th>
                            </tr>
                        </thead>
                        <tbody className="bg-card divide-y divide-border">
                            {isLoading ? (
                                <tr><td colSpan={7} className="text-center py-8 text-muted-foreground">Loading...</td></tr>
                            ) : isError ? (
                                <tr><td colSpan={7} className="text-center py-8 text-red-600">Failed to load plans.</td></tr>
                            ) : plans?.length === 0 ? (
                                <tr><td colSpan={7} className="text-center py-8 text-muted-foreground">No plans yet.</td></tr>
                            ) : plans?.map((plan: any) => (
                                <tr key={plan.id} className="hover:bg-secondary">
                                    <td className="px-6 py-4">
                                        <div className="flex items-center">
                                            <Package className="h-4 w-4 text-muted-foreground mr-2" />
                                            <div>
                                                <p className="text-sm font-medium text-foreground">{plan.name}</p>
                                                <p className="text-xs text-muted-foreground">{plan.mikrotik_profile}</p>
                                            </div>
                                        </div>
                                    </td>
                                    <td className="px-6 py-4">
                                        <span className="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-primary/10 text-primary uppercase">
                                            {plan.service_type}
                                        </span>
                                    </td>
                                    <td className="px-6 py-4 text-sm text-muted-foreground">{plan.download_speed}/{plan.upload_speed} Mbps</td>
                                    <td className="px-6 py-4 text-sm font-medium text-foreground">KES {Number(plan.price).toLocaleString()}</td>
                                    <td className="px-6 py-4 text-sm text-muted-foreground">{formatPlanDuration(plan)}</td>
                                    <td className="px-6 py-4">
                                        <span className={`inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium ${plan.is_active ? 'bg-green-100 text-green-800' : 'bg-gray-100 text-muted-foreground'
                                            }`}>
                                            {plan.is_active ? 'Active' : 'Inactive'}
                                        </span>
                                    </td>
                                    <td className="px-6 py-4 text-right">
                                        <div className="flex justify-end gap-2">
                                            <button onClick={() => openEdit(plan)} className="p-2 text-muted-foreground hover:text-primary hover:bg-primary/10 rounded-lg">
                                                <Pencil className="h-4 w-4" />
                                            </button>
                                            <button
                                                onClick={() => { if (confirm(`Delete plan "${plan.name}"?`)) deleteMutation.mutate(plan.id); }}
                                                className="p-2 text-muted-foreground hover:text-red-600 hover:bg-red-50 rounded-lg"
                                            >
                                                <Trash2 className="h-4 w-4" />
                                            </button>
                                        </div>
                                    </td>
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </div>
            </div>
        </div>
    );
}

function formatError(err: any): string | null {
    const data = err?.response?.data;
    if (!data) return null;
    if (typeof data === 'string') {
        const contentType = err?.response?.headers?.['content-type'] || '';
        if (contentType.includes('text/html') || /<(?:!doctype html|html\b)/i.test(data)) {
            return 'The server returned an HTML error. Check the backend logs and try again.';
        }
        return data;
    }
    if (data.error) return data.error;
    const first = Object.values(data).flat()[0];
    return typeof first === 'string' ? first : null;
}
