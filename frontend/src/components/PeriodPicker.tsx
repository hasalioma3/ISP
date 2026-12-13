import { Calendar, ChevronLeft, ChevronRight } from 'lucide-react';
import { addMonths, endOfMonth, endOfYear, format, startOfMonth, startOfYear, subMonths } from 'date-fns';

/**
 * The period every report is read for. Reports default to the current
 * calendar month (1st to the last day), not a running "last 30 days":
 * month totals are what the business compares, and a running window
 * changes what "this period" means every day.
 *
 * Dates are 'yyyy-MM-dd', both ends inclusive. An empty start and end
 * mean all time (only offered with `allowAll`).
 */
export type Period = { start: string; end: string };

const day = (d: Date) => format(d, 'yyyy-MM-dd');
const parse = (s: string) => new Date(`${s}T12:00:00`);

export function thisMonth(): Period {
    const now = new Date();
    return { start: day(startOfMonth(now)), end: day(endOfMonth(now)) };
}

function presets(allowAll: boolean): { label: string; period: Period }[] {
    const now = new Date();
    const last = subMonths(now, 1);
    return [
        { label: 'Today', period: { start: day(now), end: day(now) } },
        { label: 'This month', period: thisMonth() },
        { label: 'Last month', period: { start: day(startOfMonth(last)), end: day(endOfMonth(last)) } },
        { label: 'This year', period: { start: day(startOfYear(now)), end: day(endOfYear(now)) } },
        ...(allowAll ? [{ label: 'All', period: { start: '', end: '' } }] : []),
    ];
}

/** The whole calendar month the period is, or null if it isn't one. */
function wholeMonth(p: Period): Date | null {
    if (!p.start || !p.end) return null;
    const start = parse(p.start);
    return day(startOfMonth(start)) === p.start && day(endOfMonth(start)) === p.end ? start : null;
}

/** "December 2026", or "1 Dec – 15 Jan 2027", or "all time": a period in words for labels. */
export function periodLabel(p: Period): string {
    const month = wholeMonth(p);
    if (month) return format(month, 'MMMM yyyy');
    if (!p.start || !p.end) return 'all time';
    if (p.start === p.end) return format(parse(p.start), 'd MMM yyyy');
    return `${format(parse(p.start), 'd MMM')} – ${format(parse(p.end), 'd MMM yyyy')}`;
}

export default function PeriodPicker({ value, onChange, allowAll = false }: {
    value: Period;
    onChange: (p: Period) => void;
    allowAll?: boolean;
}) {
    const month = wholeMonth(value);
    // On a whole month the arrows step to the previous / next month.
    const step = (n: number) => {
        if (!month) return;
        const m = addMonths(month, n);
        onChange({ start: day(startOfMonth(m)), end: day(endOfMonth(m)) });
    };
    const chip = (active: boolean) =>
        `h-9 rounded-full px-3.5 text-[13px] font-semibold ${active ? 'bg-primary text-primary-foreground' : 'bg-chip text-muted-foreground hover:text-foreground'}`;

    return (
        <div className="flex flex-wrap items-center gap-2" role="group" aria-label="Period">
            {presets(allowAll).map((p) => (
                <button key={p.label} type="button" onClick={() => onChange(p.period)}
                    className={chip(p.period.start === value.start && p.period.end === value.end)}>
                    {p.label}
                </button>
            ))}
            {month && (
                <div className="flex h-10 items-center rounded-full border border-input bg-card">
                    <button type="button" onClick={() => step(-1)} aria-label="Previous month"
                        className="flex h-10 w-9 items-center justify-center text-muted-foreground hover:text-foreground">
                        <ChevronLeft className="h-4 w-4" />
                    </button>
                    <span className="min-w-[7.5rem] text-center text-[13px] font-semibold text-foreground">{format(month, 'MMMM yyyy')}</span>
                    <button type="button" onClick={() => step(1)} aria-label="Next month"
                        className="flex h-10 w-9 items-center justify-center text-muted-foreground hover:text-foreground">
                        <ChevronRight className="h-4 w-4" />
                    </button>
                </div>
            )}
            <div className="flex h-10 items-center gap-2 rounded-full border border-input bg-card px-3">
                <Calendar className="h-4 w-4 text-muted-foreground" />
                <input type="date" aria-label="From" value={value.start} max={value.end || undefined}
                    onChange={(e) => onChange({ start: e.target.value, end: value.end || e.target.value })}
                    className="bg-transparent text-[13px] text-foreground focus:outline-none" />
                <span className="text-muted-foreground">–</span>
                <input type="date" aria-label="To" value={value.end} min={value.start || undefined}
                    onChange={(e) => onChange({ start: value.start || e.target.value, end: e.target.value })}
                    className="bg-transparent text-[13px] text-foreground focus:outline-none" />
            </div>
        </div>
    );
}
