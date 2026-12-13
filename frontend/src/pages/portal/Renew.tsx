import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import toast from 'react-hot-toast';
import { billingAPI, renewClient, type RenewClient } from '../../services/api';
import { useAuthStore } from '../../store/authStore';
import { useSiteSettings } from '../../hooks/useSiteSettings';
import { filterSelfServicePlans } from '../../utils/plans';
import { MpesaPayCard, type PayState } from '../../components/savanna/MpesaPayCard';
import { formatAmount, formatDateEAT, formatPlanDuration } from '../../components/savanna/format';

/*
 * Renewal portal for expired PPPoE customers. Their router keeps them
 * connected on a walled-off session and redirects web traffic here as
 * /renew?t=<token> (backend: apps/network/services/renew_portal.py). The
 * token is traded for a normal session straight away -- they're on their
 * own line, so no password -- and removed from the address bar. Without a
 * token (opened by hand, or the link has gone stale) it asks them to sign
 * in and comes back here.
 *
 * One column, phone-first: the page usually opens in the OS's small
 * "Sign in to network" window.
 */

const svg = { width: 20, height: 20, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 1.8, strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const, 'aria-hidden': true };
const Spinner = ({ className = '' }: { className?: string }) => (
    <svg {...svg} className={`animate-spin ${className}`}><path d="M21 12a9 9 0 1 1-6.22-8.56" /></svg>
);
const CheckIcon = () => <svg {...svg} width={36} height={36} strokeWidth={2.4}><path d="M20 6 9 17l-5-5" /></svg>;
const StarIcon = () => <svg {...svg}><path d="m12 2 3.09 6.26L22 9.27l-5 4.87 1.18 6.88L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01z" /></svg>;

type Stage = 'signing-in' | 'need-login' | 'ready';

// The renewal pass lives in sessionStorage, never in the login store: it
// may only renew and pay, and it goes when the tab (or the OS's sign-in
// window) closes.
const PASS_KEY = 'isp-renew-pass';
type StoredPass = { pass: string; exp: number; name: string };
function loadPass(): StoredPass | null {
    try {
        const p = JSON.parse(sessionStorage.getItem(PASS_KEY) || 'null') as StoredPass | null;
        return p && p.exp > Date.now() + 30_000 ? p : null;
    } catch {
        return null;
    }
}

export default function Renew() {
    const [searchParams] = useSearchParams();
    const navigate = useNavigate();
    const queryClient = useQueryClient();
    const { data: site } = useSiteSettings();
    const isAuthenticated = useAuthStore((s) => s.isAuthenticated);
    const user = useAuthStore((s) => s.user);

    const token = searchParams.get('t');
    // The router can only redirect to an http:// address; s=1 means the
    // portal runs on https, so move there before the link is used (and
    // before any pass is sent anywhere).
    const upgrading = searchParams.get('s') === '1' && window.location.protocol === 'http:';
    useEffect(() => {
        if (upgrading) window.location.replace(`https://${window.location.host}${window.location.pathname}${window.location.search}`);
    }, [upgrading]);
    const [pass, setPass] = useState<StoredPass | null>(() => loadPass());
    const [stage, setStage] = useState<Stage>(token ? 'signing-in' : pass || isAuthenticated ? 'ready' : 'need-login');
    const tried = useRef(false);

    useEffect(() => {
        if (!token || upgrading || tried.current) return;
        tried.current = true;
        billingAPI.renewSession(token)
            .then((res) => {
                const stored = { pass: res.data.pass, exp: Date.now() + res.data.expires_in * 1000, name: res.data.first_name };
                sessionStorage.setItem(PASS_KEY, JSON.stringify(stored));
                queryClient.removeQueries({ queryKey: ['renew'] });
                setPass(stored);
                setStage('ready');
            })
            .catch(() => setStage(loadPass() || useAuthStore.getState().isAuthenticated ? 'ready' : 'need-login'))
            // Out of the address bar (and history).
            .finally(() => navigate('/renew', { replace: true }));
    }, [token, upgrading, navigate, queryClient]);

    // A pass wins over a login on this device: the link came from this line.
    const client = useMemo(() => renewClient(pass?.pass), [pass]);
    const forgetPass = () => {
        sessionStorage.removeItem(PASS_KEY);
        queryClient.removeQueries({ queryKey: ['renew'] });
        setPass(null);
        setStage(useAuthStore.getState().isAuthenticated ? 'ready' : 'need-login');
    };

    const company = site?.company_name || 'Internet';

    const band = (title: React.ReactNode) => (
        <div className="relative overflow-hidden rounded-b-[40px] bg-band px-5 pb-28 pt-6 text-white">
            <span className="pointer-events-none absolute -right-8 top-36 h-24 w-24 rounded-full bg-sunset/40" aria-hidden="true" />
            <div className="mx-auto max-w-[440px]">
                <div className="flex items-center gap-3">
                    {site?.logo ? (
                        <img src={site.logo} alt="" className="h-12 w-12 rounded-full bg-white object-contain p-1" />
                    ) : (
                        <span className="grid h-12 w-12 place-items-center rounded-full bg-sunset text-[20px] font-extrabold">{company[0]}</span>
                    )}
                    <span className="text-[20px] font-extrabold tracking-tight">{company}</span>
                </div>
                <h1 className="mt-8 text-[34px] font-extrabold leading-[1.08] tracking-tight">{title}</h1>
            </div>
        </div>
    );

    if (stage === 'signing-in' || upgrading) {
        return (
            <div className="grid min-h-screen place-items-center bg-band p-6 text-white">
                <div className="text-center">
                    <Spinner className="mx-auto mb-4 h-10 w-10 text-sunset" />
                    <p className="text-[18px] font-bold">Finding your account…</p>
                </div>
            </div>
        );
    }

    if (stage === 'need-login') {
        return (
            <div className="min-h-screen bg-background">
                {band(<>Your internet plan<br />has <span className="text-[#F4C542]">ended.</span></>)}
                <main className="relative mx-auto -mt-20 max-w-[440px] px-5 pb-10">
                    <section className="rounded-card border border-border bg-card p-6 shadow-card">
                        <h2 className="text-[18px] font-bold text-foreground">Sign in to renew</h2>
                        <p className="mt-1 text-[14px] text-muted-foreground">
                            Use the username and password on your account. You'll come straight back here to pay.
                        </p>
                        <p className="mt-2 text-[13px] text-muted-foreground">
                            On your home internet? Open any website (one starting with http://) and you'll be brought
                            back here without signing in.
                        </p>
                        <Link to="/login?next=/renew" className="mt-5 flex h-12 w-full items-center justify-center rounded-full bg-primary text-[15px] font-semibold text-primary-foreground">
                            Sign in
                        </Link>
                    </section>
                    <Help phone={site?.support_phone} />
                </main>
            </div>
        );
    }

    return (
        <RenewForm
            key={pass ? 'pass' : 'account'}
            client={client}
            viaPass={!!pass}
            band={band}
            supportPhone={site?.support_phone}
            name={pass?.name || user?.first_name || user?.username || ''}
            onPassExpired={forgetPass}
            onNotMe={forgetPass}
        />
    );
}

function Help({ phone }: { phone?: string }) {
    if (!phone) return null;
    return (
        <p className="mt-6 text-center text-[14px] text-faint">
            Need help? <a className="font-semibold text-primary" href={`tel:${phone.replace(/\s/g, '')}`}>{phone}</a>
        </p>
    );
}

function RenewForm({ client, viaPass, band, supportPhone, name, onPassExpired, onNotMe }: {
    client: RenewClient;
    /** Opened from the router's link: renew-and-pay only, not signed in. */
    viaPass: boolean;
    band: (title: React.ReactNode) => JSX.Element;
    supportPhone?: string;
    name: string;
    onPassExpired: () => void;
    onNotMe: () => void;
}) {
    const queryClient = useQueryClient();
    const mode = viaPass ? 'pass' : 'account';

    // The pass lasts an hour; once it's refused, start over (sign in, or
    // open any http:// page for a fresh link).
    const watch = <T,>(p: Promise<T>) => p.catch((err) => {
        if (viaPass && [401, 403].includes(err.response?.status)) onPassExpired();
        throw err;
    });

    const { data: summary } = useQuery({
        queryKey: ['renew', mode, 'summary'],
        queryFn: async () => (await watch(client.summary())).data,
    });
    const { data: plans } = useQuery({
        queryKey: ['renew', mode, 'plans', summary?.service_type],
        enabled: !!summary,
        queryFn: async () => {
            const res = await watch(client.plans());
            return filterSelfServicePlans(res.data.results || res.data, summary?.service_type) as any[];
        },
    });
    const { data: loyalty } = useQuery({
        queryKey: ['renew', mode, 'loyalty'],
        queryFn: async () => (await watch(client.loyalty())).data,
    });

    const [planId, setPlanId] = useState<number | null>(null);
    const [useBalance, setUseBalance] = useState(true);
    const [payState, setPayState] = useState<PayState>('idle');
    const [payMessage, setPayMessage] = useState('');
    const [requestId, setRequestId] = useState<number | null>(null);
    const [redeeming, setRedeeming] = useState(false);
    const [done, setDone] = useState(false);

    // Their last plan, if it's still on sale; otherwise the first one.
    useEffect(() => {
        if (planId || !plans?.length) return;
        const last = summary?.last_plan?.id;
        setPlanId(plans.some((p) => p.id === last) ? last : plans[0].id);
    }, [plans, summary, planId]);

    const plan = useMemo(() => plans?.find((p) => p.id === planId), [plans, planId]);
    const { data: quote, isFetching: quoting } = useQuery({
        queryKey: ['renew', mode, 'quote', planId, useBalance],
        enabled: !!planId,
        queryFn: async () => (await watch(client.quote(planId as number, useBalance))).data,
    });
    const balance = Number(summary?.account_balance ?? 0);
    const amountDue = Number(quote?.amount_due ?? plan?.price ?? 0);
    const isRenewal = !!summary?.last_plan && summary.last_plan.id === planId;

    // Wait for the STK result.
    useEffect(() => {
        if (!requestId || payState !== 'pending') return;
        const started = Date.now();
        const timer = setInterval(async () => {
            try {
                const { status } = (await client.paymentStatus(requestId)).data;
                if (status === 'completed') {
                    clearInterval(timer);
                    setPayState('success');
                    setDone(true);
                } else if (status === 'failed' || status === 'timeout' || status === 'cancelled') {
                    clearInterval(timer);
                    setPayState('failed');
                    setPayMessage('The payment did not go through. You can try again.');
                } else if (Date.now() - started > 3 * 60 * 1000) {
                    clearInterval(timer);
                    setPayState('failed');
                    setPayMessage("We haven't heard back from M-Pesa yet. If you paid, this page will catch up; otherwise try again.");
                }
            } catch { /* keep polling */ }
        }, 3000);
        return () => clearInterval(timer);
    }, [requestId, payState, client]);

    const refreshMoney = () => {
        for (const part of ['summary', 'quote', 'loyalty']) queryClient.invalidateQueries({ queryKey: ['renew', mode, part] });
    };

    const usePoints = async () => {
        if (!loyalty) return;
        if (!window.confirm(`Use all ${loyalty.points} points (KES ${formatAmount(loyalty.value_kes)}) on this renewal? They become account credit.`)) return;
        setRedeeming(true);
        try {
            const res = await watch(client.redeemPoints(loyalty.points));
            setUseBalance(true);
            toast.success(`KES ${formatAmount(res.data.entry?.kes_value ?? loyalty.value_kes)} added to your balance`);
            refreshMoney();
        } catch (err: any) {
            toast.error(err.response?.data?.error || 'Could not use your points');
        } finally {
            setRedeeming(false);
        }
    };

    const payFromBalance = async () => {
        if (!planId) return;
        setPayState('sending');
        try {
            await watch(client.payFromBalance(planId));
            setPayState('success');
            setDone(true);
        } catch (err: any) {
            setPayState('failed');
            setPayMessage(err.response?.data?.error || 'Could not renew from your balance');
        }
    };

    const payMpesa = async (phone: string) => {
        if (!planId) return;
        setPayState('sending');
        setPayMessage('');
        try {
            const res = await watch(client.initiatePayment({ plan_id: planId, phone_number: phone, use_balance: useBalance }));
            setRequestId(res.data.payment_request_id);
            setPayState('pending');
        } catch (err: any) {
            if (err.response?.data?.no_payment_needed) {
                refreshMoney();
                setPayState('idle');
                toast(err.response.data.error);
                return;
            }
            setPayState('failed');
            setPayMessage(err.response?.data?.error || 'Could not send the M-Pesa prompt');
        }
    };

    if (done) {
        return (
            <div className="min-h-screen bg-background">
                {band(<>You're back <span className="text-[#F4C542]">online.</span></>)}
                <main className="relative mx-auto -mt-20 max-w-[440px] px-5 pb-10">
                    <section className="rounded-card border border-border bg-card p-6 text-center shadow-card">
                        <span className="mx-auto mb-5 grid h-20 w-20 place-items-center rounded-full bg-ok-bg text-ok"><CheckIcon /></span>
                        <h2 className="text-[22px] font-extrabold text-foreground">{plan?.name} is active</h2>
                        <p className="mt-2 text-[14.5px] text-muted-foreground">
                            Your router reconnects by itself within a few seconds. If pages still don't open after a
                            minute, switch the router off and on again.
                        </p>
                        <Link to={viaPass ? '/login' : '/dashboard'} className="mt-5 flex h-12 w-full items-center justify-center rounded-full border border-input text-[15px] font-semibold text-foreground">
                            {viaPass ? 'Sign in to my account' : 'Go to my account'}
                        </Link>
                    </section>
                    <Help phone={supportPhone} />
                </main>
            </div>
        );
    }

    const pointsUsable = loyalty?.enabled && loyalty.points > 0;

    return (
        <div className="min-h-screen bg-background">
            {band(
                summary?.is_active
                    ? <>Hi {name}, renew<br />or <span className="text-[#F4C542]">change plan.</span></>
                    : <>Hi {name}, your plan<br />has <span className="text-[#F4C542]">ended.</span></>,
            )}
            <main className="relative mx-auto -mt-20 max-w-[440px] space-y-4 px-5 pb-10">
                <section className="rounded-card border border-border bg-card p-5 shadow-card">
                    {summary?.last_plan && (
                        <p className="mb-3 text-[13.5px] text-muted-foreground">
                            {summary.is_active ? 'Current plan' : 'Last plan'}: <span className="font-semibold text-foreground">{summary.last_plan.name}</span>
                            {summary.last_expiry && <> · {summary.is_active ? 'ends' : 'ended'} {formatDateEAT(summary.last_expiry)}</>}
                        </p>
                    )}
                    <h2 className="mb-3 text-[16px] font-bold text-foreground">Choose your plan</h2>
                    {!plans ? (
                        <div className="py-6 text-center"><Spinner className="mx-auto h-6 w-6 text-muted-foreground" /></div>
                    ) : plans.length === 0 ? (
                        <p className="py-4 text-center text-[14px] text-muted-foreground">No plans are on sale right now. Please contact us.</p>
                    ) : (
                        <div className="space-y-3" role="radiogroup" aria-label="Plans">
                            {plans.map((p) => {
                                const active = p.id === planId;
                                return (
                                    <label key={p.id} className={`flex cursor-pointer items-center gap-4 rounded-[18px] border-2 px-4 py-3.5 transition-colors ${active ? 'border-primary bg-accent' : 'border-border hover:border-border-strong'}`}>
                                        <input type="radio" name="plan" className="sr-only" checked={active}
                                            onChange={() => { setPlanId(p.id); setPayState('idle'); }} />
                                        <span className={`grid h-6 w-6 shrink-0 place-items-center rounded-full border-2 ${active ? 'border-primary' : 'border-border-strong'}`} aria-hidden="true">
                                            {active && <span className="h-3 w-3 rounded-full bg-primary" />}
                                        </span>
                                        <span className="min-w-0 flex-1">
                                            <span className="block text-[16px] font-bold text-foreground">
                                                {p.name}
                                                {p.id === summary?.last_plan?.id && <span className="ml-2 rounded-full bg-chip px-2 py-0.5 align-middle text-[11px] font-semibold text-muted-foreground">your plan</span>}
                                            </span>
                                            <span className="block truncate text-[13px] text-muted-foreground">
                                                {formatPlanDuration(p)} · {p.download_speed} Mbps
                                            </span>
                                        </span>
                                        <span className="shrink-0 text-right">
                                            <span className="mr-1 text-[12px] text-muted-foreground">KES</span>
                                            <span className="num text-[19px] font-extrabold text-foreground">{formatAmount(p.price)}</span>
                                        </span>
                                    </label>
                                );
                            })}
                        </div>
                    )}
                </section>

                {pointsUsable && (
                    <section className="flex items-start gap-3 rounded-card border border-border bg-card p-5 shadow-card">
                        <span className="grid h-10 w-10 shrink-0 place-items-center rounded-full bg-[#F4C542]/25 text-[#9a7400]"><StarIcon /></span>
                        <div className="min-w-0 flex-1">
                            <p className="text-[15px] font-bold text-foreground">{loyalty.points} loyalty points · KES {formatAmount(loyalty.value_kes)}</p>
                            {!loyalty.can_self_redeem ? (
                                <p className="mt-0.5 text-[13px] text-muted-foreground">Call us to use them on this renewal.</p>
                            ) : loyalty.points < loyalty.min_redeem_points ? (
                                <p className="mt-0.5 text-[13px] text-muted-foreground">You can use points from {loyalty.min_redeem_points}.</p>
                            ) : (
                                <>
                                    <p className="mt-0.5 text-[13px] text-muted-foreground">Take them off what you pay today.</p>
                                    <button type="button" onClick={usePoints} disabled={redeeming || payState === 'pending'}
                                        className="mt-3 inline-flex h-10 items-center gap-2 rounded-full bg-primary px-4 text-[14px] font-semibold text-primary-foreground disabled:opacity-60">
                                        {redeeming && <Spinner className="h-4 w-4" />} Use my points
                                    </button>
                                </>
                            )}
                        </div>
                    </section>
                )}

                {plan && quote && (
                    <section className="rounded-card border border-border bg-card p-5 shadow-card">
                        <dl className="space-y-1.5 text-[14px]">
                            <div className="flex justify-between"><dt className="text-muted-foreground">{plan.name}{isRenewal ? ' (renewal)' : ''}</dt><dd className="num">KES {formatAmount(quote.price)}</dd></div>
                            {quote.keeps_end_date && (
                                <div className="text-[13px] text-muted-foreground">Upgrade: you pay the difference for the days left; your end date stays the same.</div>
                            )}
                            {!quote.keeps_end_date && Number(quote.credit) > 0 && (
                                <div className="flex justify-between text-ok"><dt>Unused time on {quote.current_plan?.name}</dt><dd className="num">− KES {formatAmount(quote.credit)}</dd></div>
                            )}
                            {Number(quote.balance_used) > 0 && (
                                <div className="flex justify-between text-ok"><dt>From your balance</dt><dd className="num">− KES {formatAmount(quote.balance_used)}</dd></div>
                            )}
                            <div className="flex justify-between border-t pt-2 text-[16px] font-bold"><dt>You pay</dt><dd className="num">KES {formatAmount(amountDue)}</dd></div>
                        </dl>
                        {balance > 0 && (
                            <label className="mt-3 flex items-center gap-2 text-[13.5px] text-muted-foreground">
                                <input type="checkbox" checked={useBalance} onChange={(e) => setUseBalance(e.target.checked)} />
                                Use my account balance (KES {formatAmount(balance)})
                            </label>
                        )}
                    </section>
                )}

                {plan && quote && !quoting && (amountDue <= 0 ? (
                    <section className="rounded-card border border-border bg-card p-5 shadow-card">
                        <p className="text-[14px] text-muted-foreground">Your balance covers this plan. Nothing to pay.</p>
                        <button type="button" onClick={payFromBalance} disabled={payState === 'sending'}
                            className="mt-4 flex h-14 w-full items-center justify-center gap-2 rounded-full bg-primary text-[16px] font-semibold text-primary-foreground disabled:opacity-60">
                            {payState === 'sending' && <Spinner className="h-5 w-5" />} {isRenewal ? 'Renew now' : `Switch to ${plan.name}`}
                        </button>
                        {payState === 'failed' && <p className="mt-2 text-[13px] text-bad">{payMessage}</p>}
                    </section>
                ) : (
                    <MpesaPayCard
                        title={isRenewal ? 'Pay & renew' : `Pay & switch to ${plan.name}`}
                        amount={amountDue}
                        amountNote={formatPlanDuration(plan)}
                        phone={summary?.phone_number || ''}
                        onPay={payMpesa}
                        state={payState}
                        message={payMessage}
                        onReset={() => { setPayState('idle'); setPayMessage(''); }}
                    />
                ))}

                <div className="flex items-center justify-between pt-2 text-[13px] text-faint">
                    {viaPass ? (
                        <>
                            <button type="button" onClick={onNotMe} className="underline-offset-2 hover:underline">Not your account?</button>
                            <Link to="/login" className="underline-offset-2 hover:underline">Sign in to my account</Link>
                        </>
                    ) : (
                        <Link to="/dashboard" className="ml-auto underline-offset-2 hover:underline">My account</Link>
                    )}
                </div>
                <Help phone={supportPhone} />
            </main>
        </div>
    );
}

