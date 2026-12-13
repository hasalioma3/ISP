import { useState, useEffect } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useSearchParams, useNavigate } from 'react-router-dom';
import { authAPI, billingAPI, paymentAPI } from '../../services/api';
import toast from 'react-hot-toast';
import { ArrowLeft, Smartphone, CreditCard, CheckCircle, XCircle, Loader, Wallet } from 'lucide-react';
import { useAuthStore } from '../../store/authStore';
import { filterSelfServicePlans } from '../../utils/plans';
import { formatPlanDuration } from '../../components/savanna/format';

export default function Payment() {
    const [searchParams] = useSearchParams();
    const navigate = useNavigate();
    const planId = searchParams.get('plan');
    const isAuthenticated = useAuthStore((state) => state.isAuthenticated);
    const updateUser = useAuthStore((state) => state.updateUser);
    const userServiceType = useAuthStore((state) => state.user?.service_type);

    const [phoneNumber, setPhoneNumber] = useState('');
    const [selectedPlanId, setSelectedPlanId] = useState(planId || '');
    const [loading, setLoading] = useState(false);
    const [balanceLoading, setBalanceLoading] = useState(false);
    const [paymentRequestId, setPaymentRequestId] = useState<number | null>(null);
    const [paymentStatus, setPaymentStatus] = useState<'idle' | 'pending' | 'success' | 'failed'>('idle');

    const { data: plans } = useQuery({
        queryKey: ['plans', userServiceType],
        queryFn: async () => {
            const response = await billingAPI.getPlans();
            // DRF returns paginated response: {count, next, previous, results}
            const allPlans = response.data.results || response.data;
            return filterSelfServicePlans(allPlans, userServiceType);
        },
    });

    // Fresh balance, not the persisted-store value -- it can go stale
    // across sessions/tabs, and this is money.
    const { data: profile } = useQuery({
        queryKey: ['self-profile'],
        queryFn: async () => (await authAPI.getProfile()).data,
        enabled: isAuthenticated,
    });
    const accountBalance = Number(profile?.account_balance ?? 0);

    const selectedPlan = plans?.find((p: any) => p.id === parseInt(selectedPlanId));

    // A switch from another active plan is charged only the top-up (new
    // price minus what's left on the current plan) -- the server works it
    // out, so the screen shows exactly what the STK prompt will ask for.
    const { data: quote } = useQuery({
        queryKey: ['purchase-quote', selectedPlan?.id],
        queryFn: async () => (await billingAPI.purchaseQuote(selectedPlan.id)).data,
        enabled: isAuthenticated && !!selectedPlan,
    });
    const credit = Number(quote?.credit ?? 0);
    const amountDue = quote ? Number(quote.amount_due) : Number(selectedPlan?.price ?? 0);
    const fromBalance = Math.max(0, Number(selectedPlan?.price ?? 0) - credit);
    const canPayFromBalance = isAuthenticated && !!selectedPlan && (quote ? !!quote.balance_covers : accountBalance >= Number(selectedPlan.price));
    const noPaymentNeeded = !!quote?.is_switch && amountDue <= 0;

    const handlePayFromBalance = async () => {
        if (!selectedPlanId) {
            toast.error('Please select a plan');
            return;
        }
        setBalanceLoading(true);
        try {
            const response = await billingAPI.purchaseWithBalance(parseInt(selectedPlanId));
            if (response.data.success) {
                updateUser({ account_balance: response.data.account_balance });
                setPaymentStatus('success');
                toast.success(response.data.message || 'Plan activated');
                setTimeout(() => navigate('/dashboard'), 2000);
            }
        } catch (error: any) {
            toast.error(error.response?.data?.error || 'Could not pay from balance');
        } finally {
            setBalanceLoading(false);
        }
    };

    // Poll payment status
    useEffect(() => {
        if (!paymentRequestId || paymentStatus !== 'pending') return;

        const interval = setInterval(async () => {
            try {
                const response = await paymentAPI.getPaymentStatus(paymentRequestId);
                const status = response.data.status;

                if (status === 'completed') {
                    setPaymentStatus('success');
                    clearInterval(interval);
                    toast.success('Payment successful! Your internet has been activated.');
                    setTimeout(() => navigate('/dashboard'), 3000);
                } else if (status === 'failed' || status === 'timeout') {
                    setPaymentStatus('failed');
                    clearInterval(interval);
                    toast.error('Payment failed. Please try again.');
                }
            } catch (error) {
                console.error('Error checking payment status:', error);
            }
        }, 3000); // Check every 3 seconds

        return () => clearInterval(interval);
    }, [paymentRequestId, paymentStatus, navigate]);

    const handleSubmit = async (e: React.FormEvent) => {
        e.preventDefault();

        if (!selectedPlanId) {
            toast.error('Please select a plan');
            return;
        }

        setLoading(true);

        try {
            const macAddress = localStorage.getItem('hotspot_mac');

            const response = await paymentAPI.initiatePayment({
                plan_id: parseInt(selectedPlanId),
                phone_number: phoneNumber,
                mac_address: macAddress || undefined
            });

            if (response.data.success) {
                setPaymentRequestId(response.data.payment_request_id);
                setPaymentStatus('pending');
                toast.success('STK Push sent! Please check your phone.');
            } else {
                toast.error(response.data.error || 'Failed to initiate payment');
            }
        } catch (error: any) {
            toast.error(error.response?.data?.error || 'Payment initiation failed');
        } finally {
            setLoading(false);
        }
    };

    return (
        <div className="min-h-screen bg-secondary">
            <div className="bg-card shadow">
                <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-4">
                    <Link to="/dashboard" className="flex items-center gap-2 text-muted-foreground hover:text-foreground">
                        <ArrowLeft className="w-5 h-5" />
                        Back to Dashboard
                    </Link>
                </div>
            </div>

            <div className="max-w-3xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
                <div className="text-center mb-8">
                    <div className="inline-flex items-center justify-center w-16 h-16 bg-green-100 rounded-full mb-4">
                        <CreditCard className="w-8 h-8 text-green-600" />
                    </div>
                    <h1 className="text-3xl font-bold text-foreground">Make Payment</h1>
                    <p className="text-muted-foreground mt-2">Pay via M-Pesa STK Push</p>
                </div>

                {paymentStatus === 'idle' && (
                    <div className="bg-card rounded-2xl shadow-lg p-8">
                        <form onSubmit={handleSubmit} className="space-y-6">
                            <div>
                                <label className="block text-sm font-medium text-foreground/80 mb-2">
                                    Select Plan
                                </label>
                                <select
                                    required
                                    className="w-full px-4 py-3 border border-input rounded-lg focus:ring-2 focus:ring-ring"
                                    value={selectedPlanId}
                                    onChange={(e) => setSelectedPlanId(e.target.value)}
                                >
                                    <option value="">Choose a plan...</option>
                                    {plans?.map((plan: any) => (
                                        <option key={plan.id} value={plan.id}>
                                            {plan.name} - KES {plan.price} ({formatPlanDuration(plan)})
                                        </option>
                                    ))}
                                </select>
                            </div>

                            {selectedPlan && (
                                <div className="bg-primary/10 border border-primary/20 rounded-lg p-4">
                                    <h3 className="font-semibold text-foreground mb-2">{selectedPlan.name}</h3>
                                    <p className="text-sm text-muted-foreground mb-2">
                                        Speed: {selectedPlan.download_speed}/{selectedPlan.upload_speed} Mbps
                                    </p>
                                    {quote?.keeps_end_date ? (
                                        <div className="space-y-1 text-sm">
                                            <div className="flex justify-between border-b border-primary/20 pb-1">
                                                <span className="font-semibold text-foreground">Upgrade cost</span>
                                                <span className="text-2xl font-bold text-primary tabular-nums">KES {amountDue.toLocaleString()}</span>
                                            </div>
                                            <p className="text-xs text-muted-foreground">
                                                You pay only the difference for the days left on {quote.current_plan?.name}.
                                                {' '}{selectedPlan.name} starts now and runs to your current end date
                                                {quote.current_expiry ? ` (${new Date(quote.current_expiry).toLocaleString('en-GB', { timeZone: 'Africa/Nairobi', dateStyle: 'medium', timeStyle: 'short' })})` : ''};
                                                {' '}after that it renews at KES {Number(quote.price).toLocaleString()}.
                                            </p>
                                        </div>
                                    ) : quote?.is_switch ? (
                                        <div className="space-y-1 text-sm">
                                            <div className="flex justify-between"><span className="text-muted-foreground">Plan price</span><span className="tabular-nums">KES {Number(quote.price).toLocaleString()}</span></div>
                                            <div className="flex justify-between"><span className="text-muted-foreground">Unused on {quote.current_plan?.name}</span><span className="tabular-nums">− KES {credit.toLocaleString()}</span></div>
                                            <div className="flex justify-between border-t border-primary/20 pt-1">
                                                <span className="font-semibold text-foreground">{noPaymentNeeded ? 'Nothing to pay' : 'You pay'}</span>
                                                <span className="text-2xl font-bold text-primary tabular-nums">KES {amountDue.toLocaleString()}</span>
                                            </div>
                                            <p className="text-xs text-muted-foreground">
                                                {noPaymentNeeded
                                                    ? `Your remaining ${quote.current_plan?.name} time covers this plan; the KES ${(credit - Number(quote.price)).toLocaleString(undefined, { maximumFractionDigits: 2 })} left over goes to your balance.`
                                                    : `You only pay the difference. ${selectedPlan.name} starts now for its full ${formatPlanDuration(selectedPlan)}.`}
                                            </p>
                                        </div>
                                    ) : (
                                        <p className="text-2xl font-bold text-primary">KES {selectedPlan.price}</p>
                                    )}
                                </div>
                            )}

                            {isAuthenticated && (
                                <div className="bg-primary/10 border border-primary/20 rounded-lg p-4">
                                    <div className="flex items-center gap-2 mb-1">
                                        <Wallet className="h-4 w-4 text-primary" />
                                        <span className="text-sm font-medium text-primary">
                                            Account Balance: KES {accountBalance.toLocaleString()}
                                        </span>
                                    </div>
                                    {selectedPlan && (
                                        canPayFromBalance ? (
                                            <button
                                                type="button"
                                                onClick={handlePayFromBalance}
                                                disabled={balanceLoading}
                                                className="w-full mt-2 bg-primary text-white py-2.5 rounded-lg font-semibold hover:bg-primary/90 transition disabled:opacity-50 flex items-center justify-center gap-2"
                                            >
                                                {balanceLoading ? (
                                                    <>
                                                        <Loader className="w-4 h-4 animate-spin" />
                                                        Activating...
                                                    </>
                                                ) : (
                                                    <>
                                                        <Wallet className="w-4 h-4" />
                                                        {noPaymentNeeded ? 'Switch now' : `Pay KES ${fromBalance.toLocaleString(undefined, { maximumFractionDigits: 2 })} from Balance`}
                                                    </>
                                                )}
                                            </button>
                                        ) : (
                                            <p className="text-xs text-primary mt-1">
                                                Not enough balance for this plan -- pay via M-Pesa below.
                                            </p>
                                        )
                                    )}
                                </div>
                            )}

                            {isAuthenticated && selectedPlan && !noPaymentNeeded && (
                                <div className="flex items-center gap-3 text-xs text-muted-foreground font-medium">
                                    <div className="flex-1 h-px bg-gray-200" /> OR PAY VIA M-PESA <div className="flex-1 h-px bg-gray-200" />
                                </div>
                            )}

                            {!noPaymentNeeded && (<>
                            <div>
                                <label className="block text-sm font-medium text-foreground/80 mb-2">
                                    M-Pesa Phone Number
                                </label>
                                <div className="relative">
                                    <div className="absolute inset-y-0 left-0 pl-3 flex items-center pointer-events-none">
                                        <Smartphone className="h-5 w-5 text-muted-foreground" />
                                    </div>
                                    <input
                                        type="tel"
                                        required
                                        placeholder="0712345678"
                                        className="w-full pl-10 pr-4 py-3 border border-input rounded-lg focus:ring-2 focus:ring-ring"
                                        value={phoneNumber}
                                        onChange={(e) => setPhoneNumber(e.target.value)}
                                    />
                                </div>
                                <p className="text-sm text-muted-foreground mt-1">
                                    Enter the phone number to receive the STK Push prompt
                                </p>
                            </div>

                            <button
                                type="submit"
                                disabled={loading || !selectedPlanId}
                                className="w-full bg-green-600 text-white py-3 rounded-lg font-semibold hover:bg-green-700 transition disabled:opacity-50 flex items-center justify-center gap-2"
                            >
                                {loading ? (
                                    <>
                                        <Loader className="w-5 h-5 animate-spin" />
                                        Initiating Payment...
                                    </>
                                ) : (
                                    <>
                                        <CreditCard className="w-5 h-5" />
                                        {amountDue > 0 ? `Pay KES ${amountDue.toLocaleString()} with M-Pesa` : 'Pay with M-Pesa'}
                                    </>
                                )}
                            </button>
                            </>)}
                        </form>
                    </div>
                )}

                {paymentStatus === 'pending' && (
                    <div className="bg-card rounded-2xl shadow-lg p-8 text-center">
                        <Loader className="w-16 h-16 text-primary animate-spin mx-auto mb-4" />
                        <h3 className="text-2xl font-bold text-foreground mb-2">Waiting for Payment</h3>
                        <p className="text-muted-foreground mb-4">
                            Please check your phone and enter your M-Pesa PIN to complete the payment.
                        </p>
                        <div className="bg-primary/10 border border-primary/20 rounded-lg p-4">
                            <p className="text-sm text-primary">
                                You will receive an STK Push notification on <strong>{phoneNumber}</strong>
                            </p>
                        </div>
                    </div>
                )}

                {paymentStatus === 'success' && (
                    <div className="bg-card rounded-2xl shadow-lg p-8 text-center">
                        <CheckCircle className="w-16 h-16 text-green-600 mx-auto mb-4" />
                        <h3 className="text-2xl font-bold text-foreground mb-2">Payment Successful!</h3>
                        <p className="text-muted-foreground mb-4">
                            Your internet access has been activated. Redirecting to dashboard...
                        </p>
                    </div>
                )}

                {paymentStatus === 'failed' && (
                    <div className="bg-card rounded-2xl shadow-lg p-8 text-center">
                        <XCircle className="w-16 h-16 text-red-600 mx-auto mb-4" />
                        <h3 className="text-2xl font-bold text-foreground mb-2">Payment Failed</h3>
                        <p className="text-muted-foreground mb-4">
                            The payment was not completed. Please try again.
                        </p>
                        <button
                            onClick={() => {
                                setPaymentStatus('idle');
                                setPaymentRequestId(null);
                            }}
                            className="bg-primary text-white px-6 py-3 rounded-lg font-semibold hover:bg-primary/90"
                        >
                            Try Again
                        </button>
                    </div>
                )}
            </div>
        </div>
    );
}
