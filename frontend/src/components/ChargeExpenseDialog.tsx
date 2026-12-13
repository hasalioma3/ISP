import { useState } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import toast from 'react-hot-toast';
import { Loader2, UserRound, X } from 'lucide-react';
import { accountingAPI, adminAPI } from '../services/api';
import { getErrorMessage } from '../utils/getErrorMessage';

/**
 * Charge an expense to a customer's account. For equipment sold together
 * with service in one payment -- e.g. KES 5,000 for a router and a month:
 * the payment sits in the customer's balance, the plan is bought from it,
 * and this takes the router's price out of the rest. The amount charged
 * defaults to the expense (what it cost us) but can be the selling price.
 */
export default function ChargeExpenseDialog({ expense, onClose, onDone }: { expense: any; onClose: () => void; onDone: () => void }) {
    const [search, setSearch] = useState('');
    const [customer, setCustomer] = useState<any>(null);
    const [amount, setAmount] = useState(String(expense.amount));

    const { data: customers, isFetching } = useQuery({
        queryKey: ['charge-customer-search', search],
        queryFn: async () => {
            const r = await adminAPI.getSubscribers({ search, page_size: 8 });
            return r.data.results || r.data;
        },
        enabled: search.trim().length >= 2 && !customer,
    });

    const balance = Number(customer?.account_balance ?? 0);
    const short = !!customer && balance < Number(amount || 0);

    const charge = useMutation({
        mutationFn: () => accountingAPI.chargeExpense(expense.id, { customer_id: customer.id, amount }),
        onSuccess: (r) => {
            toast.success(`Charged to ${customer.full_name || customer.username}; balance now KES ${Number(r.data.account_balance).toLocaleString()}`);
            onDone();
        },
        onError: (e: any) => toast.error(e?.response?.data?.error || getErrorMessage(e, 'Could not charge')),
    });

    return (
        <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50 p-4">
            <div className="bg-card rounded-xl shadow-xl w-full max-w-md">
                <div className="flex justify-between items-center p-5 border-b">
                    <h3 className="text-lg font-bold">Charge to a customer's account</h3>
                    <button onClick={onClose} className="p-1 text-muted-foreground" aria-label="Close"><X className="h-5 w-5" /></button>
                </div>
                <div className="p-5 space-y-4 text-sm">
                    <p className="text-muted-foreground">
                        <span className="font-medium text-foreground">{expense.description}</span> (cost KES {Number(expense.amount).toLocaleString()}).
                        The amount is taken from the customer's balance and shows in their payment history. It isn't counted as
                        revenue again: their payment already was.
                    </p>
                    <div>
                        <label className="block font-medium text-foreground/80 mb-1">Customer</label>
                        {customer ? (
                            <div className="flex items-center justify-between rounded-lg border px-3 py-2">
                                <span className="flex items-center gap-2"><UserRound className="h-4 w-4" />
                                    {customer.full_name || customer.username} <span className="text-muted-foreground">· {customer.username}</span></span>
                                <button className="text-xs text-muted-foreground underline" onClick={() => setCustomer(null)}>Change</button>
                            </div>
                        ) : (
                            <div className="relative">
                                <input autoFocus className="w-full border rounded-lg px-3 py-2" placeholder="Type a name, username or phone"
                                    value={search} onChange={(e) => setSearch(e.target.value)} />
                                {isFetching && <Loader2 className="absolute right-3 top-2.5 h-4 w-4 animate-spin text-muted-foreground" />}
                                {(customers || []).length > 0 && (
                                    <div className="absolute z-10 mt-1 w-full rounded-lg border bg-card shadow-lg">
                                        {customers.map((c: any) => (
                                            <button key={c.id} className="flex w-full justify-between px-3 py-2 text-left hover:bg-secondary"
                                                onClick={() => setCustomer(c)}>
                                                <span>{c.full_name || c.username} <span className="text-muted-foreground">· {c.username}</span></span>
                                                <span className="tabular-nums text-muted-foreground">KES {Number(c.account_balance).toLocaleString()}</span>
                                            </button>
                                        ))}
                                    </div>
                                )}
                            </div>
                        )}
                    </div>
                    <div>
                        <label className="block font-medium text-foreground/80 mb-1">Amount to charge (KES)</label>
                        <input type="number" min="1" step="0.01" className="w-full border rounded-lg px-3 py-2" value={amount}
                            onChange={(e) => setAmount(e.target.value)} />
                        <p className="mt-1 text-xs text-muted-foreground">What the customer pays for it; can differ from the cost.</p>
                    </div>
                    {customer && (
                        <div className={`rounded-lg px-3 py-2 ${short ? 'bg-bad-bg text-bad' : 'bg-secondary'}`}>
                            Balance KES {balance.toLocaleString()} → KES {(balance - Number(amount || 0)).toLocaleString()}
                            {short && <div className="text-xs mt-0.5">Not enough balance: record their payment first.</div>}
                        </div>
                    )}
                    <button className="w-full rounded-lg bg-primary px-4 py-2 font-medium text-primary-foreground disabled:opacity-50"
                        disabled={!customer || short || !(Number(amount) > 0) || charge.isPending} onClick={() => charge.mutate()}>
                        {charge.isPending ? 'Charging…' : 'Charge to account'}
                    </button>
                </div>
            </div>
        </div>
    );
}
