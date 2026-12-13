import { useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { adminAPI } from '../../services/api';
import { toast } from 'react-hot-toast';
import { BookOpen, ChevronDown, Download, Loader2, Router as RouterIcon, ShieldCheck, ShieldAlert, Plus, Pencil, Trash2, X, Wifi } from 'lucide-react';
import { useAuthStore } from '../../store/authStore';
import RouterStatusBadge from '../../components/RouterStatusBadge';
import GuideMarkdown, { parseGuide } from '../../components/GuideMarkdown';
// The one copy of the guide (also readable in the repo).
import resetGuide from '../../content/mikrotik-reset-setup.md?raw';
import wireguardGuide from '../../content/mikrotik-wireguard-setup.md?raw';
import wireguardScript from '../../content/mikrotik-wireguard-setup.rsc?raw';

type ActionKey = 'backup' | 'sync_profiles' | 'sync_users' | 'enable_wan_access' | 'disable_wan_access' | 'enable_mgmt_vlan' | 'disable_mgmt_vlan' | 'restart' | 'sync_hotspot_login_page' | 'enable_renewal_portal' | 'disable_renewal_portal';

const ACTIONS: { key: ActionKey; label: string; description: string; className: string }[] = [
    {
        key: 'backup',
        label: 'Backup Config',
        description: 'Read-only snapshot of what provisioning would touch. Makes no changes.',
        className: 'bg-gray-600 hover:bg-gray-700',
    },
    {
        key: 'sync_profiles',
        label: 'Sync Profiles',
        description: 'Push all Billing Plans to this router as PPPoE/Hotspot profiles.',
        className: 'bg-primary hover:bg-primary/90',
    },
    {
        key: 'sync_users',
        label: 'Sync Users',
        description: 'Push all active subscriptions to this router as secrets/users.',
        className: 'bg-green-600 hover:bg-green-700',
    },
    {
        key: 'sync_hotspot_login_page',
        label: 'Sync Hotspot Login Page',
        description: 'Uploads the portal redirect page and points the Hotspot profile to the correct router storage folder, without changing other router settings.',
        className: 'bg-cyan-600 hover:bg-cyan-700',
    },
    {
        key: 'enable_wan_access',
        label: 'Enable WAN Management Access',
        description: 'Opens Winbox + SSH on this router’s WAN interface, scoped to whatever subnet it’s currently on (the upstream router that gives it internet) — and all private networks (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16) from any interface, so you can reach this router’s admin tools from any LAN or while on the VPN. Also checks that the Winbox/SSH services are enabled and allow-listed, and lets those networks reach devices behind the router. Public addresses stay blocked. RouterOS blocks this from WAN by default.',
        className: 'bg-amber-600 hover:bg-amber-700',
    },
    {
        key: 'disable_wan_access',
        label: 'Disable WAN Management Access',
        description: 'Removes the rules the action above added, closing WAN-side access to Winbox/SSH again.',
        className: 'bg-gray-500 hover:bg-gray-600',
    },
    {
        key: 'enable_mgmt_vlan',
        label: 'Enable Radio Management VLAN',
        description: 'Creates a separate management network for radios/APs: a VLAN on the customer bridge with its own subnet and DHCP, outside the Hotspot (no login or bypass needed). VLAN ID and subnet are picked automatically from what’s free on this router. Reachable from your LAN and VPN (UniFi Teleport, 192.168.2.0/24 by default), blocked from customers. Then set each radio’s Management VLAN to the ID shown.',
        className: 'bg-indigo-600 hover:bg-indigo-700',
    },
    {
        key: 'disable_mgmt_vlan',
        label: 'Remove Radio Management VLAN',
        description: 'Removes the management VLAN and everything the action above added. Radios still set to use the VLAN become unreachable until switched back.',
        className: 'bg-gray-500 hover:bg-gray-600',
    },
    {
        key: 'enable_renewal_portal',
        label: 'Enable Expired PPPoE Renewal Portal',
        description: 'When a PPPoE plan runs out, the customer stays connected but can only open the renewal page (their phone or laptop shows “Sign in to network”). They are signed in automatically, can renew or change plan, use loyalty points and pay by M-Pesa, and are back online seconds after paying. Adds a PPP profile, firewall/NAT rules and turns on the router’s web proxy (closed to everyone but expired customers). Customers already expired are moved onto it now. Re-run after changing the portal URL.',
        className: 'bg-emerald-600 hover:bg-emerald-700',
    },
    {
        key: 'disable_renewal_portal',
        label: 'Disable Renewal Portal',
        description: 'Back to cutting expired PPPoE customers off completely. Removes everything the action above added.',
        className: 'bg-gray-500 hover:bg-gray-600',
    },
    {
        key: 'restart',
        label: 'Restart Router',
        description: 'Reboots this router. Connected customers lose service for a minute or two.',
        className: 'bg-red-600 hover:bg-red-700',
    },
];

const runAction = (id: number, key: ActionKey) => {
    switch (key) {
        case 'backup': return adminAPI.backupRouter(id);
        case 'sync_profiles': return adminAPI.syncRouterProfiles(id);
        case 'sync_users': return adminAPI.syncRouterUsers(id);
        case 'sync_hotspot_login_page': return adminAPI.syncHotspotLoginPage(id);
        case 'enable_wan_access': return adminAPI.enableWanAccess(id);
        case 'disable_wan_access': return adminAPI.disableWanAccess(id);
        case 'enable_mgmt_vlan': return adminAPI.enableMgmtVlan(id);
        case 'disable_mgmt_vlan': return adminAPI.disableMgmtVlan(id);
        case 'enable_renewal_portal': return adminAPI.enableRenewalPortal(id);
        case 'disable_renewal_portal': return adminAPI.disableRenewalPortal(id);
        case 'restart': return adminAPI.restartRouter(id);
    }
};

const DEFAULT_PORTAL_URL = import.meta.env.VITE_DEFAULT_PORTAL_URL || '';

const emptyForm = {
    name: '',
    ip_address: '',
    username: '',
    password: '',
    port: 8728,
    use_ssl: false,
    hotspot_subnet: '10.5.50.0/24',
    pppoe_subnet: '10.5.60.0/24',
    dns_servers: '8.8.8.8,8.8.4.4',
    portal_url: DEFAULT_PORTAL_URL,
    uplink_mbps: '',
    location: '',
    notes: '',
    is_active: true,
};

export default function MikroTikSync() {
    const user = useAuthStore((state) => state.user);
    const canManage = !!user?.is_superuser || user?.role === 'admin';
    const ADMIN_ONLY_ACTIONS: ActionKey[] = ['backup', 'enable_wan_access', 'disable_wan_access', 'enable_mgmt_vlan', 'disable_mgmt_vlan', 'restart', 'sync_hotspot_login_page', 'enable_renewal_portal', 'disable_renewal_portal'];
    const visibleActions = canManage ? ACTIONS : ACTIONS.filter((a) => !ADMIN_ONLY_ACTIONS.includes(a.key));
    const [loadingKey, setLoadingKey] = useState<string | null>(null);
    const [logsByRouter, setLogsByRouter] = useState<Record<number, string[]>>({});

    // Add/Edit Router modal
    const [formOpen, setFormOpen] = useState(false);
    const [editingId, setEditingId] = useState<number | null>(null);
    const [formData, setFormData] = useState<typeof emptyForm>(emptyForm);
    const [formSaving, setFormSaving] = useState(false);
    const [testResult, setTestResult] = useState<any[] | null>(null);
    const [testLoading, setTestLoading] = useState(false);
    const [testError, setTestError] = useState<string | null>(null);

    // Provision credentials modal
    const [provisionRouter, setProvisionRouter] = useState<any | null>(null);
    const [provisionUsername, setProvisionUsername] = useState('');
    const [provisionPassword, setProvisionPassword] = useState('');
    const [provisionPortalUrl, setProvisionPortalUrl] = useState('');
    const [provisionSubmitting, setProvisionSubmitting] = useState(false);
    const isSuperuser = !!user?.is_superuser;
    const [resetRouter, setResetRouter] = useState<any | null>(null);
    const [resetConfirm, setResetConfirm] = useState('');
    const [resetSubnet, setResetSubnet] = useState('192.168.88.0/24');
    const [resetSubmitting, setResetSubmitting] = useState(false);

    // Scheduled backup/update modal
    type TaskSchedule = { frequency: string; time: string };
    const [scheduleRouter, setScheduleRouter] = useState<any | null>(null);
    const [schedule, setSchedule] = useState<Record<'backup' | 'update', TaskSchedule>>({
        backup: { frequency: 'off', time: '03:00' },
        update: { frequency: 'off', time: '04:00' },
    });
    const [scheduleLoading, setScheduleLoading] = useState(false);
    const [scheduleSaving, setScheduleSaving] = useState(false);

    const openScheduleModal = async (router: any) => {
        setScheduleRouter(router);
        setScheduleLoading(true);
        try {
            const res = await adminAPI.getMaintenanceSchedule(router.id);
            const s = res.data.schedules;
            setSchedule({
                backup: { frequency: s.backup.frequency, time: s.backup.time || '03:00' },
                update: { frequency: s.update.frequency, time: s.update.time || '04:00' },
            });
        } catch (err: any) {
            toast.error(err.response?.data?.error || 'Could not read current schedule from router');
        } finally {
            setScheduleLoading(false);
        }
    };

    const submitSchedule = async () => {
        if (!scheduleRouter) return;
        setScheduleSaving(true);
        try {
            const res = await adminAPI.setMaintenanceSchedule(scheduleRouter.id, schedule);
            applyResult(scheduleRouter.id, res.data, 'Schedule');
            setScheduleRouter(null);
        } catch (err: any) {
            toast.error(err.response?.data?.error || 'Failed to save schedule');
        } finally {
            setScheduleSaving(false);
        }
    };

    const { data: routers, isLoading, isError, refetch } = useQuery({
        queryKey: ['admin-routers'],
        queryFn: async () => {
            const res = await adminAPI.getRouters();
            return res.data.results || res.data;
        },
        // The list is read from the DB (never from the routers), so it loads
        // instantly even with a router down; re-reading it picks up the
        // online/offline state the background usage poll records.
        refetchInterval: 15000,
    });

    const applyResult = (routerId: number, data: any, label: string) => {
        const { success, failed, error, snapshot } = data;
        if (error) {
            toast.error(error);
            setLogsByRouter((prev) => ({ ...prev, [routerId]: [`Error: ${error}`] }));
        } else if (snapshot) {
            toast.success('Snapshot captured');
            setLogsByRouter((prev) => ({
                ...prev,
                [routerId]: [`Snapshot captured with ${Object.keys(snapshot).length} resource types recorded.`],
            }));
        } else {
            const newLogs = [
                ...(success ?? []).map((msg: string) => `Success: ${msg}`),
                ...(failed ?? []).map((msg: string) => `Failed: ${msg}`),
            ];
            setLogsByRouter((prev) => ({ ...prev, [routerId]: newLogs }));
            if (!failed || failed.length === 0) {
                toast.success(`${label} completed successfully`);
            } else {
                toast.error(`${label} completed with ${failed.length} error(s)`);
            }
        }
    };

    // Sync Users runs in the background on the server (it can outlast the
    // web request timeout), so poll its stored result until it's done.
    const waitForUserSync = async (routerId: number) => {
        setLogsByRouter((prev) => ({ ...prev, [routerId]: ['Syncing users in the background... this can take a few minutes.'] }));
        const deadline = Date.now() + 20 * 60 * 1000;
        while (Date.now() < deadline) {
            await new Promise((resolve) => setTimeout(resolve, 3000));
            const { data } = await adminAPI.getSyncUsersStatus(routerId);
            if (data.status === 'running') continue;
            if (data.status === 'error') {
                applyResult(routerId, { error: data.error || 'Sync users failed', failed: data.failed }, 'sync_users');
            } else {
                applyResult(routerId, data, 'sync_users');
            }
            return;
        }
        toast.error('Sync users is still running -- check back in a few minutes.');
    };

    const handleAction = async (routerId: number, action: ActionKey) => {
        if (action === 'restart' && !window.confirm('Restart this router? Connected customers will lose service for a minute or two.')) return;
        if (action === 'enable_mgmt_vlan' && !window.confirm('Add a radio management VLAN (with DHCP, NAT and firewall rules) to this router? Customer traffic is not affected. A config snapshot is taken first.')) return;
        if (action === 'enable_renewal_portal' && !window.confirm('Turn on the renewal portal for expired PPPoE customers on this router? Customers already expired are moved onto it now (their connection drops for a few seconds and comes back walled off). A config snapshot is taken first.')) return;
        if (action === 'disable_renewal_portal' && !window.confirm('Turn the renewal portal off? Expired PPPoE customers on it are disconnected completely, as before.')) return;
        if (action === 'disable_mgmt_vlan' && !window.confirm('Remove the radio management VLAN? Any radio set to use it becomes unreachable until its Management VLAN is turned off.')) return;
        const loadingId = `${routerId}-${action}`;
        setLoadingKey(loadingId);
        try {
            const response = await runAction(routerId, action);
            if (action === 'sync_users' && response.data.running) {
                await waitForUserSync(routerId);
            } else {
                applyResult(routerId, response.data, action);
            }
            refetch();
        } catch (err: any) {
            const message = err.response?.data?.error || `Failed to run ${action}`;
            toast.error(message);
            setLogsByRouter((prev) => ({ ...prev, [routerId]: [`System Error: ${message}`] }));
        } finally {
            setLoadingKey(null);
        }
    };

    const openCreateForm = () => {
        setEditingId(null);
        setFormData(emptyForm);
        setTestResult(null);
        setTestError(null);
        setFormOpen(true);
    };

    const openEditForm = (router: any) => {
        setEditingId(router.id);
        setFormData({
            name: router.name ?? '',
            ip_address: router.ip_address ?? '',
            username: router.username ?? '',
            password: '',
            port: router.port ?? 8728,
            use_ssl: router.use_ssl ?? false,
            hotspot_subnet: router.hotspot_subnet ?? '10.5.50.0/24',
            pppoe_subnet: router.pppoe_subnet ?? '10.5.60.0/24',
            dns_servers: router.dns_servers ?? '8.8.8.8,8.8.4.4',
            portal_url: router.portal_url ?? DEFAULT_PORTAL_URL,
            uplink_mbps: router.uplink_mbps != null ? String(router.uplink_mbps) : '',
            location: router.location ?? '',
            notes: router.notes ?? '',
            is_active: router.is_active ?? true,
        });
        setTestResult(null);
        setTestError(null);
        setFormOpen(true);
    };

    const closeForm = () => setFormOpen(false);

    const handleTestConnection = async () => {
        if (!formData.ip_address || !formData.username || !formData.password) {
            toast.error('IP address, username and password are required to test the connection.');
            return;
        }
        setTestLoading(true);
        setTestResult(null);
        setTestError(null);
        try {
            const res = await adminAPI.testRouterConnection({
                ip_address: formData.ip_address,
                username: formData.username,
                password: formData.password,
                port: formData.port,
                use_ssl: formData.use_ssl,
            });
            setTestResult(res.data.interfaces);
        } catch (err: any) {
            setTestError(err.response?.data?.error || 'Connection failed');
        } finally {
            setTestLoading(false);
        }
    };

    const handleFormSubmit = async () => {
        setFormSaving(true);
        try {
            const payload: any = { ...formData };
            payload.uplink_mbps = formData.uplink_mbps === '' ? null : Number(formData.uplink_mbps);
            if (editingId && !payload.password) {
                delete payload.password; // keep existing password on edit if left blank
            }
            if (editingId) {
                await adminAPI.updateRouter(editingId, payload);
                toast.success('Router updated');
            } else {
                await adminAPI.createRouter(payload);
                toast.success('Router added');
            }
            setFormOpen(false);
            refetch();
        } catch (err: any) {
            const data = err.response?.data;
            const message = typeof data === 'object' ? Object.values(data).flat().join(' ') : 'Failed to save router';
            toast.error(message || 'Failed to save router');
        } finally {
            setFormSaving(false);
        }
    };

    const handleDelete = async (router: any) => {
        if (!window.confirm(`Delete router "${router.name}"? This only removes it from the app, not from the router itself.`)) return;
        try {
            await adminAPI.deleteRouter(router.id);
            toast.success('Router deleted');
            refetch();
        } catch (err: any) {
            toast.error(err.response?.data?.error || 'Failed to delete router');
        }
    };

    const openProvisionModal = (router: any) => {
        setProvisionRouter(router);
        setProvisionUsername(router.username ?? '');
        setProvisionPassword('');
        setProvisionPortalUrl(router.portal_url ?? DEFAULT_PORTAL_URL);
    };

    const closeProvisionModal = () => setProvisionRouter(null);

    const submitFactoryReset = async () => {
        if (!resetRouter || resetConfirm.trim() !== resetRouter.name) return;
        setResetSubmitting(true);
        try {
            const response = await adminAPI.factoryResetRouter(resetRouter.id, resetConfirm.trim(), resetSubnet.trim());
            applyResult(resetRouter.id, response.data, 'factory_reset');
            refetch();
            setResetRouter(null);
        } catch (err: any) {
            const message = err.response?.data?.error || 'Failed to reset the router';
            toast.error(message);
            setLogsByRouter((prev) => ({ ...prev, [resetRouter.id]: [`System Error: ${message}`] }));
        } finally {
            setResetSubmitting(false);
        }
    };

    const submitProvision = async () => {
        if (!provisionRouter) return;
        if (!provisionUsername || !provisionPassword) {
            toast.error('Username and password are required to provision.');
            return;
        }
        setProvisionSubmitting(true);
        try {
            const response = await adminAPI.provisionRouter(provisionRouter.id, provisionUsername, provisionPassword, provisionPortalUrl);
            applyResult(provisionRouter.id, response.data, 'provision');
            refetch();
            setProvisionRouter(null);
        } catch (err: any) {
            const message = err.response?.data?.error || 'Failed to provision router';
            toast.error(message);
            setLogsByRouter((prev) => ({ ...prev, [provisionRouter.id]: [`System Error: ${message}`] }));
        } finally {
            setProvisionSubmitting(false);
        }
    };

    return (
        <div className="max-w-5xl mx-auto">
            <div className="flex flex-wrap items-center justify-between gap-3 mb-6">
                <h1 className="text-2xl font-bold">MikroTik Routers</h1>
                {canManage && (
                    <button
                        onClick={openCreateForm}
                        className="flex items-center gap-2 bg-primary hover:bg-primary/90 text-white text-sm font-medium py-2 px-4 rounded"
                    >
                        <Plus className="h-4 w-4" /> Add Router
                    </button>
                )}
            </div>

            {!isLoading && (
                <SetupGuide
                    markdown={resetGuide}
                    storageKey="network-reset-guide-open"
                    defaultOpen={routers?.length === 0}
                    title="Setting up a router after a reset"
                    subtitle="Commands to paste into the router so this portal can reach it, then the buttons to press here."
                />
            )}
            {!isLoading && isSuperuser && (
                <SetupGuide
                    markdown={wireguardGuide}
                    storageKey="network-wireguard-guide-open"
                    defaultOpen={false}
                    title="Reaching a remote router over WireGuard"
                    subtitle="For a router at another site: connect it to the office VPN, then add it here by its VPN address."
                    action={
                        <button onClick={downloadWireguardScript}
                            className="mb-5 inline-flex items-center gap-2 rounded bg-primary px-4 py-2 text-sm font-medium text-white hover:bg-primary/90">
                            <Download className="h-4 w-4" /> Download the setup script (mikrotik-wireguard-setup.rsc)
                        </button>
                    }
                />
            )}

            {isLoading ? (
                <div className="flex justify-center items-center py-16 text-muted-foreground">
                    <Loader2 className="h-6 w-6 animate-spin mr-2" />
                    Loading routers...
                </div>
            ) : isError ? (
                <div className="text-center py-16 text-red-500">Failed to load routers.</div>
            ) : routers?.length === 0 ? (
                <div className="text-center py-16 text-muted-foreground">
                    No routers configured yet. Click "Add Router" to get started.
                </div>
            ) : (
                <div className="space-y-6">
                    {routers?.map((router: any) => (
                        <div key={router.id} className="bg-card rounded-2xl shadow-sm border border-border p-6">
                            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-4">
                                <div className="flex items-center gap-3">
                                    <RouterIcon className="h-6 w-6 text-muted-foreground" />
                                    <div>
                                        <h2 className="text-lg font-semibold">{router.name}</h2>
                                        <p className="text-sm text-muted-foreground">{router.ip_address}</p>
                                    </div>
                                </div>
                                <div className="flex items-center gap-2 text-sm">
                                    <RouterStatusBadge router={router} />
                                    {router.provisioned ? (
                                        <span className="flex items-center gap-1 text-green-600 bg-green-50 px-3 py-1 rounded-full">
                                            <ShieldCheck className="h-4 w-4" /> Provisioned
                                        </span>
                                    ) : (
                                        <span className="flex items-center gap-1 text-amber-600 bg-amber-50 px-3 py-1 rounded-full">
                                            <ShieldAlert className="h-4 w-4" /> Not provisioned
                                        </span>
                                    )}
                                    {router.expired_portal_enabled && (
                                        <span className="flex items-center gap-1 text-emerald-700 bg-emerald-50 px-3 py-1 rounded-full" title="Expired PPPoE customers get the renewal page instead of being cut off">
                                            Renewal portal on
                                        </span>
                                    )}
                                    {canManage && (
                                        <>
                                            <button onClick={() => openEditForm(router)} title="Edit" className="p-2 text-muted-foreground hover:text-primary hover:bg-primary/10 rounded-lg">
                                                <Pencil className="h-4 w-4" />
                                            </button>
                                            <button onClick={() => handleDelete(router)} title="Delete" className="p-2 text-muted-foreground hover:text-red-600 hover:bg-red-50 rounded-lg">
                                                <Trash2 className="h-4 w-4" />
                                            </button>
                                        </>
                                    )}
                                </div>
                            </div>

                            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 mb-4">
                                {canManage && (
                                    <button
                                        title="Full bootstrap: IP pools, DHCP, NAT, Hotspot server + profile, PPPoE server, walled garden, plan profiles. Asks for router login each time."
                                        onClick={() => openProvisionModal(router)}
                                        disabled={loadingKey !== null}
                                        className="py-2 px-3 rounded text-white text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed bg-primary hover:bg-primary/90"
                                    >
                                        Provision
                                    </button>
                                )}
                                {canManage && (
                                    <button
                                        title="Schedule automatic config backups and RouterOS updates. Runs on the router itself."
                                        onClick={() => openScheduleModal(router)}
                                        disabled={loadingKey !== null}
                                        className="py-2 px-3 rounded text-white text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed bg-teal-600 hover:bg-teal-700"
                                    >
                                        Schedule Backup & Updates
                                    </button>
                                )}
                                {isSuperuser && (
                                    <button
                                        title="Wipe the router's configuration and hotspot files for a fresh Provision, keeping its users and the portal's access, with automatic internet and a new management network."
                                        onClick={() => { setResetRouter(router); setResetConfirm(''); setResetSubnet('192.168.88.0/24'); }}
                                        disabled={loadingKey !== null}
                                        className="py-2 px-3 rounded text-white text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed bg-red-700 hover:bg-red-800"
                                    >
                                        Factory Reset (keep access)
                                    </button>
                                )}
                                {visibleActions.map((a) => {
                                    const key = `${router.id}-${a.key}`;
                                    const isLoading = loadingKey === key;
                                    return (
                                        <button
                                            key={a.key}
                                            title={a.description}
                                            onClick={() => handleAction(router.id, a.key)}
                                            disabled={loadingKey !== null}
                                            className={`py-2 px-3 rounded text-white text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${a.className}`}
                                        >
                                            {isLoading ? 'Running...' : a.label}
                                        </button>
                                    );
                                })}
                            </div>

                            {logsByRouter[router.id]?.length > 0 && (
                                <div className="bg-gray-900 text-gray-100 p-4 rounded-lg shadow-inner max-h-64 overflow-y-auto">
                                    <div className="space-y-1 font-mono text-xs">
                                        {logsByRouter[router.id].map((log, index) => (
                                            <div key={index} className={log.startsWith('Failed') || log.startsWith('Error') || log.startsWith('System Error') ? 'text-red-400' : 'text-green-400'}>
                                                {log}
                                            </div>
                                        ))}
                                    </div>
                                </div>
                            )}
                        </div>
                    ))}
                </div>
            )}

            {/* Add/Edit Router modal */}
            {formOpen && (
                <div className="fixed inset-0 bg-black/50 z-50 flex items-center justify-center p-4">
                    <div className="bg-card rounded-xl shadow-xl w-full max-w-lg max-h-[90vh] overflow-y-auto">
                        <div className="flex items-center justify-between p-5 border-b">
                            <h2 className="text-lg font-semibold">{editingId ? 'Edit Router' : 'Add Router'}</h2>
                            <button onClick={closeForm} className="p-1 text-muted-foreground hover:text-muted-foreground">
                                <X className="h-5 w-5" />
                            </button>
                        </div>
                        <div className="p-5 space-y-4">
                            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                                <div className="sm:col-span-2">
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Name</label>
                                    <input className="w-full border rounded px-3 py-2 text-sm" value={formData.name}
                                        onChange={(e) => setFormData({ ...formData, name: e.target.value })} />
                                </div>
                                <div className="sm:col-span-2">
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">IP Address</label>
                                    <input className="w-full border rounded px-3 py-2 text-sm" value={formData.ip_address}
                                        onChange={(e) => setFormData({ ...formData, ip_address: e.target.value })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Username</label>
                                    <input className="w-full border rounded px-3 py-2 text-sm" value={formData.username}
                                        onChange={(e) => setFormData({ ...formData, username: e.target.value })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">
                                        Password {editingId && <span className="text-muted-foreground font-normal">(leave blank to keep)</span>}
                                    </label>
                                    <input type="password" className="w-full border rounded px-3 py-2 text-sm" value={formData.password}
                                        onChange={(e) => setFormData({ ...formData, password: e.target.value })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">API Port</label>
                                    <input type="number" className="w-full border rounded px-3 py-2 text-sm" value={formData.port}
                                        onChange={(e) => setFormData({ ...formData, port: Number(e.target.value) })} />
                                </div>
                                <div className="flex items-center gap-2 pt-6">
                                    <input type="checkbox" id="use_ssl" checked={formData.use_ssl}
                                        onChange={(e) => setFormData({ ...formData, use_ssl: e.target.checked })} />
                                    <label htmlFor="use_ssl" className="text-sm text-foreground/80">Use SSL/TLS for API</label>
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Hotspot Subnet</label>
                                    <input className="w-full border rounded px-3 py-2 text-sm" value={formData.hotspot_subnet}
                                        onChange={(e) => setFormData({ ...formData, hotspot_subnet: e.target.value })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">PPPoE Subnet</label>
                                    <input className="w-full border rounded px-3 py-2 text-sm" value={formData.pppoe_subnet}
                                        onChange={(e) => setFormData({ ...formData, pppoe_subnet: e.target.value })} />
                                </div>
                                <div className="sm:col-span-2">
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">DNS Servers</label>
                                    <input className="w-full border rounded px-3 py-2 text-sm" value={formData.dns_servers}
                                        onChange={(e) => setFormData({ ...formData, dns_servers: e.target.value })} />
                                </div>
                                <div>
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Uplink Capacity (Mbps)</label>
                                    <input type="number" min="1" placeholder="e.g. 100" className="w-full border rounded px-3 py-2 text-sm" value={formData.uplink_mbps}
                                        onChange={(e) => setFormData({ ...formData, uplink_mbps: e.target.value })} />
                                    <p className="text-xs text-muted-foreground mt-1">
                                        Optional -- enables headroom % on the Network Ops bandwidth trend report.
                                    </p>
                                </div>
                                <div className="sm:col-span-2">
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Captive Portal URL</label>
                                    <input className="w-full border rounded px-3 py-2 text-sm" value={formData.portal_url}
                                        onChange={(e) => setFormData({ ...formData, portal_url: e.target.value })} />
                                    <p className="text-xs text-muted-foreground mt-1">
                                        Where the router's Hotspot login page redirects unauthenticated clients.
                                    </p>
                                </div>
                                <div className="sm:col-span-2">
                                    <label className="block text-sm font-medium text-foreground/80 mb-1">Location</label>
                                    <input className="w-full border rounded px-3 py-2 text-sm" value={formData.location}
                                        onChange={(e) => setFormData({ ...formData, location: e.target.value })} />
                                </div>
                            </div>

                            <div className="border-t pt-4">
                                <button
                                    onClick={handleTestConnection}
                                    disabled={testLoading}
                                    className="flex items-center gap-2 text-sm font-medium text-primary hover:text-primary disabled:opacity-50"
                                >
                                    <Wifi className="h-4 w-4" /> {testLoading ? 'Testing connection...' : 'Test Connection & List Interfaces'}
                                </button>
                                <p className="text-xs text-muted-foreground mt-1">
                                    Confirms the router is reachable with these credentials and shows real interface names,
                                    so you can check they match the server's configured provisioning interface before saving.
                                </p>
                                {testError && <p className="text-sm text-red-600 mt-2">{testError}</p>}
                                {testResult && (
                                    <div className="mt-2 bg-secondary border rounded p-3 text-xs font-mono max-h-32 overflow-y-auto">
                                        {testResult.length === 0 ? (
                                            <p className="text-muted-foreground">No interfaces returned.</p>
                                        ) : testResult.map((i: any) => (
                                            <div key={i.name}>
                                                {i.name} <span className="text-muted-foreground">({i.type}, {i.disabled ? 'disabled' : i.running ? 'running' : 'not running'})</span>
                                            </div>
                                        ))}
                                    </div>
                                )}
                            </div>
                        </div>
                        <div className="flex justify-end gap-3 p-5 border-t bg-secondary rounded-b-xl">
                            <button onClick={closeForm} className="px-4 py-2 text-sm font-medium text-foreground/80 hover:bg-accent rounded">
                                Cancel
                            </button>
                            <button
                                onClick={handleFormSubmit}
                                disabled={formSaving}
                                className="px-4 py-2 text-sm font-medium text-white bg-primary hover:bg-primary/90 rounded disabled:opacity-50"
                            >
                                {formSaving ? 'Saving...' : editingId ? 'Save Changes' : 'Add Router'}
                            </button>
                        </div>
                    </div>
                </div>
            )}

            {/* Scheduled backup/update modal */}
            {scheduleRouter && (
                <div className="fixed inset-0 bg-black/50 z-50 flex items-center justify-center p-4">
                    <div className="bg-card rounded-xl shadow-xl w-full max-w-md">
                        <div className="flex items-center justify-between p-5 border-b">
                            <h2 className="text-lg font-semibold">Schedule "{scheduleRouter.name}"</h2>
                            <button onClick={() => setScheduleRouter(null)} className="p-1 text-muted-foreground">
                                <X className="h-5 w-5" />
                            </button>
                        </div>
                        <div className="p-5 space-y-5">
                            {scheduleLoading ? (
                                <div className="flex items-center text-muted-foreground text-sm">
                                    <Loader2 className="h-4 w-4 animate-spin mr-2" /> Reading current schedule...
                                </div>
                            ) : (
                                (['backup', 'update'] as const).map((task) => (
                                    <div key={task}>
                                        <label className="block text-sm font-medium text-foreground/80 mb-1">
                                            {task === 'backup' ? 'Config backup' : 'RouterOS update (reboots if one is installed)'}
                                        </label>
                                        <div className="flex gap-2">
                                            <select className="flex-1 border rounded px-3 py-2 text-sm" value={schedule[task].frequency}
                                                onChange={(e) => setSchedule({ ...schedule, [task]: { ...schedule[task], frequency: e.target.value } })}>
                                                <option value="off">Off</option>
                                                <option value="daily">Daily</option>
                                                <option value="weekly">Weekly</option>
                                                <option value="monthly">Monthly</option>
                                            </select>
                                            <input type="time" className="border rounded px-3 py-2 text-sm" value={schedule[task].time}
                                                disabled={schedule[task].frequency === 'off'}
                                                onChange={(e) => setSchedule({ ...schedule, [task]: { ...schedule[task], time: e.target.value } })} />
                                        </div>
                                    </div>
                                ))
                            )}
                            <p className="text-xs text-muted-foreground">
                                Time uses the router's clock. Backups are saved on the router as isp-auto-backup.backup (overwritten each run).
                                Updates take a backup first, then install and reboot.
                            </p>
                        </div>
                        <div className="flex justify-end gap-3 p-5 border-t bg-secondary rounded-b-xl">
                            <button onClick={() => setScheduleRouter(null)} className="px-4 py-2 text-sm font-medium text-foreground/80 hover:bg-accent rounded">
                                Cancel
                            </button>
                            <button onClick={submitSchedule} disabled={scheduleSaving || scheduleLoading}
                                className="px-4 py-2 text-sm font-medium text-white bg-primary hover:bg-primary/90 rounded disabled:opacity-50">
                                {scheduleSaving ? 'Saving...' : 'Save'}
                            </button>
                        </div>
                    </div>
                </div>
            )}

            {/* Provision credentials modal */}
            {provisionRouter && (
                <div className="fixed inset-0 bg-black/50 z-50 flex items-center justify-center p-4">
                    <div className="bg-card rounded-xl shadow-xl w-full max-w-sm">
                        <div className="flex items-center justify-between p-5 border-b">
                            <h2 className="text-lg font-semibold">Provision "{provisionRouter.name}"</h2>
                            <button onClick={closeProvisionModal} className="p-1 text-muted-foreground hover:text-muted-foreground">
                                <X className="h-5 w-5" />
                            </button>
                        </div>
                        <div className="p-5 space-y-4">
                            <p className="text-sm text-muted-foreground">
                                This writes real configuration to the router. Enter its current login to confirm before proceeding.
                            </p>
                            <div>
                                <label className="block text-sm font-medium text-foreground/80 mb-1">Username</label>
                                <input className="w-full border rounded px-3 py-2 text-sm" value={provisionUsername}
                                    onChange={(e) => setProvisionUsername(e.target.value)} autoFocus />
                            </div>
                            <div>
                                <label className="block text-sm font-medium text-foreground/80 mb-1">Password</label>
                                <input type="password" className="w-full border rounded px-3 py-2 text-sm" value={provisionPassword}
                                    onChange={(e) => setProvisionPassword(e.target.value)} />
                            </div>
                            <div>
                                <label className="block text-sm font-medium text-foreground/80 mb-1">Captive Portal URL</label>
                                <input className="w-full border rounded px-3 py-2 text-sm" value={provisionPortalUrl}
                                    onChange={(e) => setProvisionPortalUrl(e.target.value)}
                                    onKeyDown={(e) => e.key === 'Enter' && submitProvision()} />
                                <p className="text-xs text-muted-foreground mt-1">
                                    Written into the router's Hotspot login page as a redirect target.
                                </p>
                            </div>
                        </div>
                        <div className="flex justify-end gap-3 p-5 border-t bg-secondary rounded-b-xl">
                            <button onClick={closeProvisionModal} className="px-4 py-2 text-sm font-medium text-foreground/80 hover:bg-accent rounded">
                                Cancel
                            </button>
                            <button
                                onClick={submitProvision}
                                disabled={provisionSubmitting}
                                className="px-4 py-2 text-sm font-medium text-white bg-primary hover:bg-primary/90 rounded disabled:opacity-50"
                            >
                                {provisionSubmitting ? 'Provisioning...' : 'Provision'}
                            </button>
                        </div>
                    </div>
                </div>
            )}

            {resetRouter && (
                <div className="fixed inset-0 bg-black/50 z-50 flex items-center justify-center p-4">
                    <div className="bg-card rounded-xl shadow-xl w-full max-w-lg">
                        <div className="flex items-center justify-between p-5 border-b">
                            <h2 className="text-lg font-semibold">Factory reset "{resetRouter.name}"</h2>
                            <button onClick={() => setResetRouter(null)} className="p-1 text-muted-foreground">
                                <X className="h-5 w-5" />
                            </button>
                        </div>
                        <div className="p-5 space-y-4 text-sm">
                            <div>
                                <p className="font-semibold text-foreground mb-1">Kept</p>
                                <ul className="list-disc pl-5 text-muted-foreground space-y-0.5">
                                    <li>The router's users, including this portal's login, and its name</li>
                                    <li>The portal access rules from the reset guide (API, Winbox, SSH, ping from private networks)</li>
                                    <li>WireGuard tunnels (e.g. the VPN a remote router is reached through), with their addresses, routes and firewall/NAT rules</li>
                                </ul>
                            </div>
                            <div>
                                <p className="font-semibold text-foreground mb-1">Wiped</p>
                                <ul className="list-disc pl-5 text-muted-foreground space-y-0.5">
                                    <li>Everything else, including the default bridge and DHCP server: hotspot, PPPoE server and secrets, pools, NAT, queues and firewall</li>
                                    <li>All hotspot files and folders (login page and the rest)</li>
                                    <li>Every customer on this router is offline until you provision and sync again</li>
                                </ul>
                            </div>
                            <div>
                                <p className="font-semibold text-foreground mb-1">Set up fresh</p>
                                <ul className="list-disc pl-5 text-muted-foreground space-y-0.5">
                                    <li>Internet on ether1 set to automatic (DHCP). If it has a static address now, reserve its address on the uplink so the portal still finds it</li>
                                    <li><span className="font-mono">management_bridge</span> with every other port, a DHCP server and DNS for the network below. Provision later moves every other port (ether3 and up, SFP, Wi-Fi) to the hotspot, leaving ether2 for management</li>
                                </ul>
                            </div>
                            <div>
                                <label className="block font-medium text-foreground/80 mb-1">Management network</label>
                                <input className="w-full border rounded px-3 py-2 font-mono" value={resetSubnet}
                                    onChange={(e) => setResetSubnet(e.target.value)} placeholder="192.168.88.0/24" />
                                <p className="text-xs text-muted-foreground mt-1">
                                    The router takes the first address (e.g. 192.168.88.1); devices on its ports get the rest by DHCP.
                                    Must not overlap the hotspot or PPPoE networks or the uplink the router's WAN is on.
                                </p>
                            </div>
                            <p className="text-muted-foreground">
                                A full configuration backup is saved first; nothing happens if it can't be. The router restarts and is
                                back in 1–2 minutes. Then: <span className="font-semibold text-foreground">Test Connection</span>,{' '}
                                <span className="font-semibold text-foreground">Provision</span>,{' '}
                                <span className="font-semibold text-foreground">Sync Profiles</span>,{' '}
                                <span className="font-semibold text-foreground">Sync Users</span>, and re-enable the renewal portal / WAN
                                management if you use them.
                            </p>
                            <div>
                                <label className="block font-medium text-foreground/80 mb-1">
                                    Type <span className="font-mono">{resetRouter.name}</span> to confirm
                                </label>
                                <input className="w-full border rounded px-3 py-2" value={resetConfirm} autoFocus
                                    onChange={(e) => setResetConfirm(e.target.value)}
                                    onKeyDown={(e) => e.key === 'Enter' && submitFactoryReset()} />
                            </div>
                        </div>
                        <div className="flex justify-end gap-3 p-5 border-t bg-secondary rounded-b-xl">
                            <button onClick={() => setResetRouter(null)} className="px-4 py-2 text-sm font-medium text-foreground/80 hover:bg-accent rounded">
                                Cancel
                            </button>
                            <button
                                onClick={submitFactoryReset}
                                disabled={resetSubmitting || resetConfirm.trim() !== resetRouter.name || !resetSubnet.trim()}
                                className="px-4 py-2 text-sm font-medium text-white bg-red-700 hover:bg-red-800 rounded disabled:opacity-50"
                            >
                                {resetSubmitting ? 'Backing up and resetting...' : 'Reset router'}
                            </button>
                        </div>
                    </div>
                </div>
            )}
        </div>
    );
}

/** The WireGuard setup script, bundled with the page (one copy, in
 * src/content), handed over as a file to drag into the router's Files. */
function downloadWireguardScript() {
    const url = URL.createObjectURL(new Blob([wireguardScript], { type: 'text/plain' }));
    const a = document.createElement('a');
    a.href = url;
    a.download = 'mikrotik-wireguard-setup.rsc';
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * A setup guide shown on the Network page so it's at hand while setting a
 * router up ("after a reset", "over WireGuard"). Folded away once read (the
 * choice is remembered per guide), and open by itself when `defaultOpen`.
 */
function SetupGuide({ markdown, storageKey, defaultOpen, title, subtitle, action }: {
    markdown: string; storageKey: string; defaultOpen: boolean; title: string; subtitle: string; action?: React.ReactNode;
}) {
    const blocks = useMemo(() => parseGuide(markdown), [markdown]);
    const steps = blocks.filter((b): b is Extract<typeof b, { kind: 'h' }> => b.kind === 'h' && b.level === 2);
    const [open, setOpen] = useState(() => {
        const saved = localStorage.getItem(storageKey);
        return saved === null ? defaultOpen : saved === '1';
    });
    const toggle = () => {
        localStorage.setItem(storageKey, open ? '0' : '1');
        setOpen(!open);
    };
    return (
        <div className="mb-6 rounded-2xl border border-border bg-card shadow-sm">
            <button onClick={toggle} className="flex w-full items-center justify-between gap-3 p-5 text-left">
                <span className="flex items-center gap-3">
                    <BookOpen className="h-5 w-5 text-primary" />
                    <span>
                        <span className="block font-semibold text-foreground">{title}</span>
                        <span className="block text-sm text-muted-foreground">{subtitle}</span>
                    </span>
                </span>
                <ChevronDown className={`h-5 w-5 shrink-0 text-muted-foreground transition-transform ${open ? 'rotate-180' : ''}`} />
            </button>
            {open && (
                <div className="border-t border-border px-5 pb-6 pt-4">
                    {action}
                    <nav className="mb-5 flex flex-wrap gap-2" aria-label="Guide steps">
                        {steps.map((h) => (
                            <a key={h.id} href={`#${h.id}`}
                               onClick={(e) => { e.preventDefault(); document.getElementById(h.id)?.scrollIntoView({ behavior: 'smooth' }); }}
                               className="rounded-full bg-secondary px-3 py-1 text-[12.5px] font-semibold text-foreground hover:bg-secondary/70">
                                {h.text}
                            </a>
                        ))}
                    </nav>
                    <GuideMarkdown blocks={blocks} />
                </div>
            )}
        </div>
    );
}
