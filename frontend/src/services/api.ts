import axios from 'axios';

// Use relative path by default to leverage Nginx proxy
const API_BASE_URL = import.meta.env.VITE_API_URL || '/api';

// Create axios instance
const api = axios.create({
    baseURL: API_BASE_URL,
    headers: {
        'Content-Type': 'application/json',
    },
});

// Builds a multipart form from a plain data object plus an attachment file
// -- only used where a record can carry a file (expenses, inventory
// purchases), and only when a file is actually attached (plain JSON is
// lighter and keeps working for every other edit).
function toFormData(data: Record<string, any>, file?: File | null) {
    const form = new FormData();
    Object.entries(data).forEach(([key, value]) => {
        if (value !== undefined && value !== null) form.append(key, value as any);
    });
    if (file) form.append('attachment', file);
    return form;
}

// Request interceptor to add auth token
api.interceptors.request.use(
    (config) => {
        const token = localStorage.getItem('access_token');
        if (token) {
            config.headers.Authorization = `Bearer ${token}`;
        }
        return config;
    },
    (error) => Promise.reject(error)
);

// Response interceptor for error handling
api.interceptors.response.use(
    (response) => response,
    async (error) => {
        if (error.response?.status === 401) {
            // Clear tokens and redirect to login
            localStorage.removeItem('access_token');
            localStorage.removeItem('refresh_token');
            window.location.href = '/login';
        }
        return Promise.reject(error);
    }
);

/**
 * The renewal portal's calls, made either with a renewal pass (from the
 * router's /renew?t= link: renew and pay only, never stored as a login and
 * never sent to the login page on a 401/403) or, for a customer who is
 * properly signed in, through the normal client.
 */
export function renewClient(pass?: string) {
    const c = pass
        ? axios.create({ baseURL: API_BASE_URL, headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${pass}` } })
        : api;
    return {
        summary: () => c.get('/billing/renew/summary/'),
        plans: () => c.get('/billing/plans/'),
        quote: (planId: number, useBalance: boolean) =>
            c.get('/billing/purchase-quote/', { params: { plan_id: planId, ...(useBalance ? { use_balance: 1 } : {}) } }),
        payFromBalance: (planId: number) => c.post('/billing/purchase-with-balance/', { plan_id: planId }),
        initiatePayment: (data: { plan_id: number; phone_number: string; use_balance?: boolean }) =>
            c.post('/payments/initiate/', data),
        paymentStatus: (id: number) => c.get(`/payments/status/${id}/`),
        loyalty: () => c.get('/loyalty/me/'),
        redeemPoints: (points: number) => c.post('/loyalty/me/', { points }),
    };
}
export type RenewClient = ReturnType<typeof renewClient>;

// Auth API
export const authAPI = {
    login: (data: any) => api.post('/customers/login/', data),
    getProfile: () => api.get('/customers/profile/'),
    updateProfile: (data: any) => api.put('/customers/profile/update/', data),
    changePassword: (data: { old_password: string; new_password: string }) =>
        api.post('/customers/profile/change-password/', data),
};

// Billing API
export const billingAPI = {
    getPlans: () => api.get('/billing/plans/'),
    createPlan: (data: any) => api.post('/billing/plans/', data),
    updatePlan: (id: number, data: any) => api.patch(`/billing/plans/${id}/`, data),
    deletePlan: (id: number) => api.delete(`/billing/plans/${id}/`),
    getCurrentSubscription: () => api.get('/billing/subscriptions/current/'),
    purchaseWithBalance: (planId: number) => api.post('/billing/purchase-with-balance/', { plan_id: planId }),
    // Full price, or only the top-up when switching from another active plan.
    // useBalance nets the account balance (e.g. redeemed loyalty points) off the amount due.
    purchaseQuote: (planId: number, useBalance = false) =>
        api.get('/billing/purchase-quote/', { params: { plan_id: planId, ...(useBalance ? { use_balance: 1 } : {}) } }),
    // Renewal portal: trade the router's /renew?t= token for a renew-and-pay-only pass.
    // Plain axios: a stale link must not trip the 401 -> /login redirect.
    renewSession: (token: string) => axios.post(`${API_BASE_URL}/billing/renew/session/`, { token }),
    getSubscriptions: () => api.get('/billing/subscriptions/'),
    getTransactions: () => api.get('/billing/transactions/'),
    getUsage: () => api.get('/billing/usage/'),
    // { plan_totals, totals }: current plan period and all-time usage.
    getUsageSummary: () => api.get('/billing/usage/summary/'),
    downloadPlanTemplate: () => api.get('/billing/plans/csv-template/', { responseType: 'blob' }),
    importPlansCSV: (file: File) => {
        const formData = new FormData();
        formData.append('file', file);
        return api.post('/billing/plans/import-csv/', formData, { headers: { 'Content-Type': 'multipart/form-data' } });
    },
    downloadPppoeTemplate: () => api.get('/billing/pppoe-import-template/', { responseType: 'blob' }),
    importPppoeCSV: (file: File) => {
        const formData = new FormData();
        formData.append('file', file);
        return api.post('/billing/pppoe-import/', formData, { headers: { 'Content-Type': 'multipart/form-data' } });
    },
};

// Network API (customer-facing subset)
export const networkAPI = {
    getMySession: () => api.get('/network/my-session/'),
};

// Payment API
export const paymentAPI = {
    initiatePayment: (data: { plan_id: number; phone_number: string; mac_address?: string; use_balance?: boolean }) =>
        api.post('/payments/initiate/', data),
    getPaymentStatus: (paymentRequestId: number) =>
        api.get(`/payments/status/${paymentRequestId}/`),
    getPaymentRequests: () => api.get('/payments/requests/'),
    reactivateSession: (mpesaCode: string, macAddress?: string) =>
        api.post('/payments/reactivate/', { mpesa_code: mpesaCode, mac_address: macAddress }),
};

// Hotspot free trial, from the captive portal (public).
export const freeTrialAPI = {
    get: () => api.get('/billing/free-trial/'),
    claim: (mac: string, phoneNumber: string) => api.post('/billing/free-trial/', { mac, phone_number: phoneNumber }),
};

// Voucher API
export const voucherAPI = {
    getBatches: () => api.get('/billing/batches/'),
    generate: (data: { quantity: number; value?: number; plan_id?: number | string; note?: string }) =>
        api.post('/billing/vouchers/generate/', data),
    redeem: (code: string, macAddress?: string) =>
        api.post('/billing/vouchers/redeem/', { code, mac_address: macAddress }),
    send: (voucherId: number, data: { recipient: string; channel: 'sms' | 'whatsapp' | 'telegram' }) =>
        api.post(`/billing/vouchers/${voucherId}/send/`, data),
    salesContacts: () => api.get('/billing/batches/sales-contacts/'),
    sendBatch: (batchId: number, data: { phones: string[]; emails: string[]; channels: string[] }) =>
        api.post(`/billing/batches/${batchId}/send/`, data),
};

// Backups, Google Drive, migration checks (superadmins only)
export const backupAPI = {
    list: () => api.get('/backups/'),
    runNow: () => api.post('/backups/'),
    download: (id: number) => api.get(`/backups/${id}/`, { responseType: 'blob', timeout: 0 }),
    remove: (id: number, remote = false) => api.delete(`/backups/${id}/`, { params: remote ? { remote: 1 } : undefined }),
    upload: (id: number, target: 'gdrive' | 'nas' = 'gdrive') => api.post(`/backups/${id}/upload/`, { target }),
    getSettings: () => api.get('/backups/settings/'),
    updateSettings: (data: Record<string, unknown>) => api.patch('/backups/settings/', data),
    connectDrive: () => api.post('/backups/gdrive/'),
    pollDrive: () => api.put('/backups/gdrive/'),
    disconnectDrive: () => api.delete('/backups/gdrive/'),
    testDrive: () => api.post('/backups/gdrive/test/'),
    // Takes the unsaved form values so the NAS can be tested before saving.
    testNas: (data: Record<string, unknown>) => api.post('/backups/nas/test/', data, { timeout: 120000 }),
    migrationCheck: () => api.get('/backups/migration-check/', { timeout: 120000 }),
    // Restore: upload an archive (or pick one on the server), then poll the job by its token.
    restoreGuide: () => api.get('/backups/restore-guide/', { params: { format: 'json' } }),
    downloadRestoreGuide: () => api.get('/backups/restore-guide/', { responseType: 'blob' }),
    restoreUpload: (file: File, passphrase: string, confirm: string, onProgress?: (pct: number) => void) => {
        const fd = new FormData();
        fd.append('file', file);
        fd.append('passphrase', passphrase);
        fd.append('confirm', confirm);
        return api.post('/backups/restore/', fd, {
            headers: { 'Content-Type': 'multipart/form-data' }, timeout: 0,
            onUploadProgress: (e) => onProgress?.(e.total ? Math.round((e.loaded / e.total) * 100) : 0),
        });
    },
    restoreExisting: (id: number, passphrase: string, confirm: string) => api.post(`/backups/${id}/restore/`, { passphrase, confirm }),
    restoreStatus: (token: string) => api.get(`/backups/restore/${token}/`),
    removeRestoreExtracted: (token: string) => api.delete(`/backups/restore/${token}/extracted/`),
};

// Audit log (superadmins only)
export const auditAPI = {
    getLogs: (params: Record<string, string | number | undefined>) => api.get('/audit/logs/', { params }),
    getFacets: (params: Record<string, string | number | undefined>) => api.get('/audit/logs/facets/', { params }),
};

// Notifications (SMS/WhatsApp/Telegram settings, test-send, promo broadcast)
export const notificationAPI = {
    getSettings: () => api.get('/notifications/settings/'),
    updateSettings: (data: any) => api.patch('/notifications/settings/', data),
    // Message templates: system wording overrides + saved promotional texts.
    getTemplates: () => api.get('/notifications/templates/'),
    saveSystemTemplate: (key: string, body: string) => api.put(`/notifications/templates/system/${key}/`, { body }),
    resetSystemTemplate: (key: string) => api.delete(`/notifications/templates/system/${key}/`),
    createPromoTemplate: (data: { name: string; body: string }) => api.post('/notifications/templates/promo/', data),
    updatePromoTemplate: (id: number, data: { name?: string; body?: string }) => api.patch(`/notifications/templates/promo/${id}/`, data),
    deletePromoTemplate: (id: number) => api.delete(`/notifications/templates/promo/${id}/`),
    previewTemplate: (body: string) => api.post('/notifications/templates/preview/', { body }),
    sendDailyReportNow: () => api.post('/notifications/daily-report/send-now/'),
    // Delivery report over every outgoing message, and resending one.
    getReport: (params: Record<string, string | number | undefined>) => api.get('/notifications/report/', { params }),
    resendMessage: (id: number) => api.post(`/notifications/log/${id}/resend/`),
    testSend: (data: { channel: 'sms' | 'whatsapp' | 'telegram' | 'email'; recipient: string; message?: string }) =>
        api.post('/notifications/test-send/', data),
    getWhatsAppStatus: () => api.get('/notifications/whatsapp/status/'),
    broadcast: (data: { message: string; channels: string[]; service_type?: string; dry_run?: boolean }) =>
        api.post('/notifications/promo-broadcast/', data),
};

// Analytics API
export const analyticsAPI = {
    getDashboardStats: () => api.get('/analytics/dashboard/'),
    getDashboardExtra: () => api.get('/analytics/dashboard/extra/'),
    // Just the live payments feed (cheap; polled every 15s on the dashboard).
    getDashboardFeed: () => api.get('/analytics/dashboard/extra/', { params: { section: 'payments' } }),
    getIncomeReport: (params?: any) => api.get('/analytics/income/', { params }),
    downloadIncomeReport: (params?: any) =>
        api.get('/analytics/income/', { params: { ...params, export: 'csv' }, responseType: 'blob' }),
    getVoucherUsageReport: (params?: any) => api.get('/analytics/voucher-usage/', { params }),
    downloadVoucherUsageReport: (params?: any) =>
        api.get('/analytics/voucher-usage/', { params: { ...params, export: 'csv' }, responseType: 'blob' }),
    getUsageReport: () => api.get('/analytics/usage/'),
    getUsageChart: () => api.get('/analytics/usage-chart/'),
    getDailyUsage: (params: { start_date: string; end_date: string }) => api.get('/analytics/usage-daily/', { params }),
    getDayBreakdown: (kind: 'revenue' | 'usage', date: string) =>
        api.get('/analytics/day-breakdown/', { params: { kind, date } }),
    getExpiringToday: (page: number, pageSize?: number) =>
        api.get('/analytics/expiring-today/', { params: { page, page_size: pageSize } }),
    getRecentActivity: () => api.get('/analytics/recent-activity/'),
    // PPPoE subscribers currently throttled by a FUP (admin, sales, technician).
    getFupClients: () => api.get('/analytics/fup-clients/'),
    // Per hotspot spot: usage, sales and vouchers for a date range (admin, sales).
    getHotspotLocations: (params: { start_date: string; end_date: string }) =>
        api.get('/analytics/hotspot-locations/', { params }),
    // Devices at one site now, with what their owners bought, used and paid.
    getHotspotSiteDevices: (params: { spot: string; start_date: string }) =>
        api.get('/analytics/hotspot-locations/devices/', { params }),
    getRecentPayments: (page: number, pageSize?: number, range?: { start_date?: string; end_date?: string }) =>
        api.get('/analytics/recent-payments/', { params: { page, page_size: pageSize, ...range } }),
    getRouterBandwidthTrend: (params: { router: number; period?: string; date?: string }) =>
        api.get('/analytics/router-bandwidth/', { params }),
    getChurnForecast: (days?: number) =>
        api.get('/analytics/churn-forecast/', { params: { days } }),
    getDataUsage: (params: {
        period?: string; date?: string; search?: string; router?: string;
        type?: string; sort?: string; limit?: number;
    }) => api.get('/analytics/data-usage/', { params }),
};

// Admin Management API
// Router load tests (superadmin; see backend services/loadtest.py).
export const loadTestAPI = {
    list: () => api.get('/network/load-tests/'),
    get: (id: number) => api.get(`/network/load-tests/${id}/`),
    start: (data: Record<string, unknown>) => api.post('/network/load-tests/', data),
    stop: (id: number) => api.post(`/network/load-tests/${id}/stop/`),
    agent: () => api.get('/network/load-tests/agent/'),
    agentSettings: () => api.get('/network/load-tests/agent-settings/'),
    saveAgentSettings: (data: { url: string; token?: string }) => api.put('/network/load-tests/agent-settings/', data),
    cleanup: () => api.post('/network/load-tests/cleanup/'),
};

// Naming hotspot spots (router + hotspot server).
export const hotspotLocationsAPI = {
    list: () => api.get('/network/hotspot-locations/'),
    servers: () => api.get('/network/hotspot-locations/servers/'),
    create: (data: { router: number; hotspot_server: string; name: string; notes?: string }) =>
        api.post('/network/hotspot-locations/', data),
    update: (id: number, data: { name?: string; notes?: string; hotspot_server?: string }) =>
        api.patch(`/network/hotspot-locations/${id}/`, data),
    remove: (id: number) => api.delete(`/network/hotspot-locations/${id}/`),
};

// TR-069 customer routers (GenieACS).
export const cpeDeviceAPI = {
    getDevices: (params?: { brand?: string; is_online?: boolean; unlinked?: boolean; search?: string; page?: number; page_size?: number }) =>
        api.get('/tr069/devices/', { params }),
    getDevice: (id: number) => api.get(`/tr069/devices/${id}/`),
    acsInfo: () => api.get('/tr069/devices/acs_info/'),
    updateDevice: (id: number, data: any) => api.patch(`/tr069/devices/${id}/`, data),
    deleteDevice: (id: number) => api.delete(`/tr069/devices/${id}/`),
    linkCustomer: (id: number, customerId: number) => api.post(`/tr069/devices/${id}/link_customer/`, { customer_id: customerId }),
    unlinkCustomer: (id: number) => api.post(`/tr069/devices/${id}/unlink_customer/`),
    pushPppoe: (id: number) => api.post(`/tr069/devices/${id}/push_pppoe/`),
    reboot: (id: number) => api.post(`/tr069/devices/${id}/reboot/`),
    factoryReset: (id: number) => api.post(`/tr069/devices/${id}/factory_reset/`),
    setWifi: (id: number, data: { ssid: string; password: string }) => api.post(`/tr069/devices/${id}/set_wifi/`, data),
    getDiagnostics: (id: number) => api.get(`/tr069/devices/${id}/diagnostics/`),
};

// Access points broadcasting the hotspot, polled for connected devices.
export const accessPointsAPI = {
    list: () => api.get('/network/access-points/'),
    create: (data: Record<string, unknown>) => api.post('/network/access-points/', data),
    update: (id: number, data: Record<string, unknown>) => api.patch(`/network/access-points/${id}/`, data),
    remove: (id: number) => api.delete(`/network/access-points/${id}/`),
    test: (id: number) => api.post(`/network/access-points/${id}/test/`),
};

export const adminAPI = {
    // Subscribers
    getSubscribers: (params?: { search?: string; service_type?: string; status?: string; expiring?: string; plan?: string; ordering?: string; sort?: string; router?: string; is_new?: string; page?: number; page_size?: number }) =>
        api.get('/customers/subscribers/', { params }),
    // Tab counts (all/active/expiring/expired/suspended/new) under the same filters as the list.
    getSubscriberSummary: (params?: { search?: string; service_type?: string; plan?: string; router?: string }) =>
        api.get('/customers/subscribers/summary/', { params }),
    bulkStkReminder: (ids: number[]) => api.post('/customers/subscribers/bulk-stk-reminder/', { ids }),
    // Add days to PPPoE customers' end dates (downtime compensation): ticked ids, or all.
    compensate: (data: { days: number; customer_ids?: number[]; all?: boolean; notify: boolean; reason?: string }) =>
        api.post('/customers/subscribers/compensate/', data),
    getFreeTrialSettings: () => api.get('/billing/free-trial/settings/'),
    getFreeTrialUses: (params: { page?: number; search?: string; start_date?: string; end_date?: string }) =>
        api.get('/billing/free-trial/uses/', { params }),
    updateFreeTrialSettings: (data: { enabled?: boolean; minutes?: number; every_days?: number; plan?: number | null }) =>
        api.patch('/billing/free-trial/settings/', data),
    // Message subscribers on one or more channels: their payment reminder, or
    // `message` (with {first_name} etc.); preview=true returns the text without sending.
    bulkMessage: (ids: number[], channels: string[], opts: { message?: string; preview?: boolean } = {}) =>
        api.post('/customers/subscribers/bulk-reminder/', { ids, channels, ...opts }),
    // One subscriber's live session (byte counters) straight from their router.
    getSubscriberLive: (id: number) => api.get(`/customers/subscribers/${id}/live/`),
    getSubscriber: (id: number) => api.get(`/customers/subscribers/${id}/`),
    updateSubscriber: (id: number, data: any) => api.patch(`/customers/subscribers/${id}/`, data),
    getSubscriberUsage: (id: number) => api.get(`/customers/subscribers/${id}/usage/`),
    updatePppoeCredentials: (id: number, data: { pppoe_username: string; pppoe_password: string }) =>
        api.post(`/customers/subscribers/${id}/pppoe-credentials/`, data),
    topUpSubscriber: (id: number, planId: number, staticIpAddress?: string) =>
        api.post(`/customers/subscribers/${id}/topup/`, { plan_id: planId, static_ip_address: staticIpAddress }),
    // Superadmin only: move the latest subscription's expiry (reactivating it if expired).
    extendSubscriber: (id: number, expiryDate: string) =>
        api.post(`/customers/subscribers/${id}/extend/`, { expiry_date: expiryDate }),
    addSubscriberBalance: (id: number, amount: number) =>
        api.post(`/customers/subscribers/${id}/add_balance/`, { amount }),
    switchSubscriberPlan: (id: number, planId: number) =>
        api.post(`/customers/subscribers/${id}/switch_plan/`, { plan_id: planId }),

    // Staff
    getStaff: () => api.get('/customers/staff/'),
    createStaff: (data: any) => api.post('/customers/staff/', data),
    updateStaff: (id: number, data: any) => api.patch(`/customers/staff/${id}/`, data),
    deleteStaff: (id: number) => api.delete(`/customers/staff/${id}/`),

    // Routers
    getRouters: () => api.get('/network/routers/'),
    createRouter: (data: any) => api.post('/network/routers/', data),
    updateRouter: (id: number, data: any) => api.patch(`/network/routers/${id}/`, data),
    deleteRouter: (id: number) => api.delete(`/network/routers/${id}/`),
    provisionRouter: (id: number, username: string, password: string, portalUrl?: string) =>
        api.post(`/network/routers/${id}/provision/`, { username, password, portal_url: portalUrl }),
    syncHotspotLoginPage: (id: number) => api.post(`/network/routers/${id}/sync_hotspot_login_page/`),
    backupRouter: (id: number) => api.post(`/network/routers/${id}/backup/`),
    syncRouterProfiles: (id: number) => api.post(`/network/routers/${id}/sync_profiles/`),
    syncRouterUsers: (id: number) => api.post(`/network/routers/${id}/sync_users/`),
    getSyncUsersStatus: (id: number) => api.get(`/network/routers/${id}/sync_users_status/`),
    enableWanAccess: (id: number) => api.post(`/network/routers/${id}/enable_wan_access/`),
    disableWanAccess: (id: number) => api.post(`/network/routers/${id}/disable_wan_access/`),
    enableMgmtVlan: (id: number) => api.post(`/network/routers/${id}/enable_mgmt_vlan/`),
    disableMgmtVlan: (id: number) => api.post(`/network/routers/${id}/disable_mgmt_vlan/`),
    enableRenewalPortal: (id: number) => api.post(`/network/routers/${id}/enable_renewal_portal/`),
    disableRenewalPortal: (id: number) => api.post(`/network/routers/${id}/disable_renewal_portal/`),
    restartRouter: (id: number) => api.post(`/network/routers/${id}/restart/`),
    // Superadmin: reset keeping users and portal access, DHCP internet, a fresh management network; wipes the hotspot files.
    factoryResetRouter: (id: number, confirm: string, managementSubnet: string) =>
        api.post(`/network/routers/${id}/factory_reset/`, { confirm, management_subnet: managementSubnet }),
    getMaintenanceSchedule: (id: number) => api.get(`/network/routers/${id}/maintenance_schedule/`),
    setMaintenanceSchedule: (id: number, data: any) => api.post(`/network/routers/${id}/maintenance_schedule/`, data),
    getRouterHealth: (routerId?: number) => api.get('/network/routers/health/', { params: routerId ? { router: routerId } : undefined }),
    testRouterConnection: (data: { ip_address: string; username: string; password: string; port?: number; use_ssl?: boolean }) =>
        api.post('/network/routers/test_connection/', data),

    // Online Users
    getOnlineUsers: (type?: 'hotspot' | 'pppoe' | 'static') => api.get('/network/online-users/', { params: { type } }),
    syncOnlineUsers: () => api.post('/network/online-users/'),
    disconnectUser: (sessionId: number) => api.post(`/network/online-users/${sessionId}/disconnect/`),

    // Manual Actions
    manualSubscribe: (data: any) => api.post('/billing/manual-subscribe/', data),

    // Payments
    // Assign an open till payment; with planId the money activates that plan.
    assignC2BPayment: (paymentId: number, customerId: number, planId?: number,
                       link?: { phone: string; slot: 'primary' | 'secondary' }) =>
        api.post(`/payments/c2b/${paymentId}/assign/`, {
            customer_id: customerId, plan_id: planId,
            ...(link?.phone ? { link_phone: link.phone, phone_slot: link.slot } : {}),
        }),
};

// Site Settings (branding: company name + logo)
export const siteSettingsAPI = {
    get: () => api.get('/settings/site/'),
    update: (data: { company_name?: string; logo?: File; support_phone?: string }) => {
        const form = new FormData();
        if (data.company_name !== undefined) form.append('company_name', data.company_name);
        if (data.support_phone !== undefined) form.append('support_phone', data.support_phone);
        if (data.logo) form.append('logo', data.logo);
        return api.patch('/settings/site/', form, { headers: { 'Content-Type': 'multipart/form-data' } });
    },
};

// Accounting (expenses, other income, profit dashboard)
export const accountingAPI = {
    getExpenses: (params?: { search?: string; category?: string; ordering?: string; page?: number; page_size?: number }) =>
        api.get('/accounting/expenses/', { params }),
    createExpense: (data: any, file?: File | null) =>
        file
            ? api.post('/accounting/expenses/', toFormData(data, file), { headers: { 'Content-Type': 'multipart/form-data' } })
            : api.post('/accounting/expenses/', data),
    updateExpense: (id: number, data: any, file?: File | null) =>
        file
            ? api.patch(`/accounting/expenses/${id}/`, toFormData(data, file), { headers: { 'Content-Type': 'multipart/form-data' } })
            : api.patch(`/accounting/expenses/${id}/`, data),
    deleteExpense: (id: number) => api.delete(`/accounting/expenses/${id}/`),
    // Charge an expense (e.g. a router sold with the plan) to a customer's account -- taken from their balance.
    chargeExpense: (id: number, data: { customer_id: number; amount?: string }) => api.post(`/accounting/expenses/${id}/charge/`, data),
    unchargeExpense: (id: number) => api.post(`/accounting/expenses/${id}/uncharge/`),

    getOtherIncome: (params?: { search?: string; category?: string; ordering?: string; page?: number; page_size?: number }) =>
        api.get('/accounting/other-income/', { params }),
    createOtherIncome: (data: any) => api.post('/accounting/other-income/', data),
    updateOtherIncome: (id: number, data: any) => api.patch(`/accounting/other-income/${id}/`, data),
    deleteOtherIncome: (id: number) => api.delete(`/accounting/other-income/${id}/`),

    getDashboard: (startDate?: string, endDate?: string) =>
        api.get('/accounting/dashboard/', { params: { start_date: startDate, end_date: endDate } }),
};

// Inventory (items, purchases, usage, stock dashboard)
export const inventoryAPI = {
    getItems: (params?: { search?: string; category?: string; is_active?: boolean; ordering?: string; page?: number; page_size?: number }) =>
        api.get('/inventory/items/', { params }),
    createItem: (data: any) => api.post('/inventory/items/', data),
    updateItem: (id: number, data: any) => api.patch(`/inventory/items/${id}/`, data),
    deleteItem: (id: number) => api.delete(`/inventory/items/${id}/`),

    getPurchases: (params?: { search?: string; item?: number; ordering?: string; page?: number; page_size?: number }) =>
        api.get('/inventory/purchases/', { params }),
    createPurchase: (data: any, file?: File | null) =>
        file
            ? api.post('/inventory/purchases/', toFormData(data, file), { headers: { 'Content-Type': 'multipart/form-data' } })
            : api.post('/inventory/purchases/', data),
    updatePurchase: (id: number, data: any, file?: File | null) =>
        file
            ? api.patch(`/inventory/purchases/${id}/`, toFormData(data, file), { headers: { 'Content-Type': 'multipart/form-data' } })
            : api.patch(`/inventory/purchases/${id}/`, data),
    deletePurchase: (id: number) => api.delete(`/inventory/purchases/${id}/`),

    getUsages: (params?: { search?: string; item?: number; customer?: number; ordering?: string; page?: number; page_size?: number }) =>
        api.get('/inventory/usages/', { params }),
    createUsage: (data: any) => api.post('/inventory/usages/', data),
    updateUsage: (id: number, data: any) => api.patch(`/inventory/usages/${id}/`, data),
    deleteUsage: (id: number) => api.delete(`/inventory/usages/${id}/`),

    getDashboard: () => api.get('/inventory/dashboard/'),
};

export default api;

// Data archive (Settings -> Archive, superadmins)
export const archiveAPI = {
    getSettings: (params?: { months?: number }) => api.get('/archive/settings/', { params }),
    updateSettings: (data: Record<string, unknown>) => api.put('/archive/settings/', data),
    runs: () => api.get('/archive/runs/'),
    runNow: () => api.post('/archive/runs/'),
    download: (id: number) => api.get(`/archive/runs/${id}/`, { responseType: 'blob' }),
    restore: (id: number) => api.post(`/archive/runs/${id}/`),
    remove: (id: number) => api.delete(`/archive/runs/${id}/`),
};

// Loyalty programme
export const loyaltyAPI = {
    getSettings: () => api.get('/loyalty/settings/'),
    updateSettings: (data: Record<string, unknown>) => api.put('/loyalty/settings/', data),
    overview: (params?: { search?: string }) => api.get('/loyalty/overview/', { params }),
    customer: (id: number) => api.get(`/loyalty/customers/${id}/`),
    act: (id: number, data: { action: 'redeem' | 'adjust'; points: number; reason?: string }) =>
        api.post(`/loyalty/customers/${id}/`, data),
    mine: () => api.get('/loyalty/me/'),
    redeemMine: (points: number) => api.post('/loyalty/me/', { points }),
};

// Customer invoices + KRA eTIMS
export const invoiceAPI = {
    getSettings: () => api.get('/invoicing/settings/'),
    updateSettings: (data: Record<string, unknown>) => api.put('/invoicing/settings/', data),
    etims: (action: 'initialize' | 'register_item') => api.post('/invoicing/settings/etims/', { action }),
    preview: (template: string) => api.get('/invoicing/templates/preview/', { params: { template }, responseType: 'blob' }),
    list: (params?: Record<string, unknown>) => api.get('/invoicing/invoices/', { params }),
    create: (data: Record<string, unknown>) => api.post('/invoicing/invoices/', data),
    fromTransaction: (data: Record<string, unknown>) => api.post('/invoicing/invoices/from-transaction/', data),
    payments: (params?: Record<string, unknown>) => api.get('/invoicing/payments/', { params }),
    get: (id: number) => api.get(`/invoicing/invoices/${id}/`),
    update: (id: number, data: Record<string, unknown>) => api.patch(`/invoicing/invoices/${id}/`, data),
    pdf: (id: number, template?: string) =>
        api.get(`/invoicing/invoices/${id}/pdf/`, { params: { template }, responseType: 'blob' }),
    action: (id: number, action: string, extra?: Record<string, unknown>) =>
        api.post(`/invoicing/invoices/${id}/action/`, { action, ...extra }),
    mine: () => api.get('/invoicing/mine/'),
    myPdf: (id: number) => api.get(`/invoicing/mine/${id}/pdf/`, { responseType: 'blob' }),
};

export const topHotspotUsers = (params: { period: string; by?: string; date?: string }) =>
    api.get('/analytics/top-hotspot-users/', { params });
