import { useId } from 'react';
import {
    Area,
    AreaChart,
    Bar,
    BarChart,
    CartesianGrid,
    Cell,
    LabelList,
    Line,
    LineChart,
    Pie,
    PieChart,
    ResponsiveContainer,
    Tooltip,
    XAxis,
    YAxis,
} from 'recharts';

// Recharts wrappers styled with the Savanna tokens (admin and self-care only;
// the captive portal must not pull Recharts in). Colours are CSS variables
// so dark mode follows automatically. No vertical gridlines, no axis lines,
// and the latest point/bar is highlighted.

const AXIS_TICK = { fontSize: 12, fill: 'var(--sv-faint)' };

const tooltipStyle = {
    contentStyle: {
        background: 'var(--sv-surface)',
        border: '1px solid var(--sv-border)',
        borderRadius: 12,
        boxShadow: 'var(--sv-shadow)',
        fontSize: 12.5,
        color: 'var(--sv-text)',
    },
    labelStyle: { color: 'var(--sv-muted)', marginBottom: 2 },
    cursor: { stroke: 'var(--sv-border-strong)', strokeWidth: 1 },
};

interface SeriesProps<T> {
    data: T[];
    xKey: keyof T & string;
    yKey: keyof T & string;
    height?: number;
    formatX?: (value: any) => string;
    formatY?: (value: number) => string;
    formatTooltip?: (value: number) => string;
    name?: string;
}

export function AreaTrend<T extends Record<string, any>>({
    data, xKey, yKey, height = 300, formatX, formatY, formatTooltip, name,
}: SeriesProps<T>) {
    const gradientId = useId().replace(/:/g, '');
    const last = data.length - 1;
    return (
        <ResponsiveContainer width="100%" height={height}>
            <AreaChart data={data} margin={{ top: 12, right: 8, left: 0, bottom: 0 }}>
                <defs>
                    <linearGradient id={gradientId} x1="0" y1="0" x2="0" y2="1">
                        <stop offset="0%" stopColor="var(--sv-ok)" stopOpacity={0.28} />
                        <stop offset="100%" stopColor="var(--sv-ok)" stopOpacity={0.02} />
                    </linearGradient>
                </defs>
                <CartesianGrid vertical={false} strokeDasharray="4 6" stroke="var(--sv-border)" />
                <XAxis dataKey={xKey} tick={AXIS_TICK} tickLine={false} axisLine={false} tickFormatter={formatX} minTickGap={40} />
                <YAxis tick={AXIS_TICK} tickLine={false} axisLine={false} tickFormatter={formatY} width={48} />
                <Tooltip
                    {...tooltipStyle}
                    labelFormatter={(l) => (formatX ? formatX(l) : String(l))}
                    formatter={(v) => [formatTooltip ? formatTooltip(Number(v)) : String(v), name ?? yKey]}
                />
                <Area
                    type="monotone"
                    dataKey={yKey}
                    name={name}
                    stroke="var(--sv-primary)"
                    strokeWidth={2.5}
                    fill={`url(#${gradientId})`}
                    dot={(props: any) =>
                        props.index === last ? (
                            <circle key="last" cx={props.cx} cy={props.cy} r={5} fill="var(--sv-primary)" stroke="var(--sv-surface)" strokeWidth={3} />
                        ) : <g key={props.index} />
                    }
                    activeDot={{ r: 5, fill: 'var(--sv-primary)', stroke: 'var(--sv-surface)', strokeWidth: 3 }}
                    isAnimationActive={false}
                />
            </AreaChart>
        </ResponsiveContainer>
    );
}

export function BarTrend<T extends Record<string, any>>({
    data, xKey, yKey, height = 240, formatX, formatY, formatTooltip, name, onBarClick, selected, showYAxis,
}: SeriesProps<T> & {
    /** Makes bars clickable (drill-down); receives the clicked row. */
    onBarClick?: (row: T) => void;
    /** xKey value of the bar to highlight instead of the latest one. */
    selected?: string | null;
    showYAxis?: boolean;
}) {
    const last = data.length - 1;
    const highlight = (row: T, i: number) => (selected != null ? row[xKey] === selected : i === last);
    return (
        <ResponsiveContainer width="100%" height={height}>
            <BarChart data={data} margin={{ top: 8, right: 0, left: 0, bottom: 0 }}>
                {showYAxis && <CartesianGrid vertical={false} strokeDasharray="4 6" stroke="var(--sv-border)" />}
                <XAxis dataKey={xKey} tick={AXIS_TICK} tickLine={false} axisLine={false} tickFormatter={formatX} interval={data.length > 16 ? 'preserveStartEnd' : 0} minTickGap={12} />
                <YAxis hide={!showYAxis} tick={AXIS_TICK} tickLine={false} axisLine={false} tickFormatter={formatY} width={48} />
                <Tooltip
                    {...tooltipStyle}
                    cursor={{ fill: 'var(--sv-chip)' }}
                    labelFormatter={(l) => (formatX ? formatX(l) : String(l))}
                    formatter={(v) => [formatTooltip ? formatTooltip(Number(v)) : String(v), name ?? yKey]}
                />
                <Bar
                    dataKey={yKey}
                    name={name}
                    radius={[6, 6, 0, 0]}
                    isAnimationActive={false}
                    cursor={onBarClick ? 'pointer' : undefined}
                    onClick={onBarClick ? (entry: any) => onBarClick((entry?.payload ?? entry) as T) : undefined}
                >
                    {data.map((row, i) => (
                        <Cell key={i} fill={highlight(row, i) ? 'var(--sv-accent)' : 'var(--sv-chart-fill)'} />
                    ))}
                </Bar>
            </BarChart>
        </ResponsiveContainer>
    );
}

/** Forest, leaf, sunset, gold, then muted tones for the long tail. */
export const DONUT_COLORS = ['#0B4D33', '#3BB54A', '#F2772E', '#F4C542', '#8FB9A0', '#C9B99A', '#5E6B62'];

export interface DonutSlice {
    name: string;
    value: number;
    [key: string]: unknown;  // Recharts' ChartDataInput shape
}

export function Donut({ data, centerValue, centerLabel, size = 236 }: {
    data: DonutSlice[];
    centerValue: React.ReactNode;
    centerLabel: string;
    size?: number;
}) {
    const hasData = data.some((d) => d.value > 0);
    return (
        <div className="relative mx-auto" style={{ width: size, height: size }}>
            <ResponsiveContainer width="100%" height="100%">
                <PieChart>
                    <Pie
                        data={hasData ? data : [{ name: 'none', value: 1 }]}
                        dataKey="value"
                        innerRadius="68%"
                        outerRadius="100%"
                        startAngle={90}
                        endAngle={-270}
                        paddingAngle={hasData ? 1 : 0}
                        stroke="var(--sv-surface)"
                        strokeWidth={3}
                        isAnimationActive={false}
                    >
                        {hasData
                            ? data.map((_, i) => <Cell key={i} fill={DONUT_COLORS[i % DONUT_COLORS.length]} />)
                            : <Cell fill="var(--sv-chip)" />}
                    </Pie>
                </PieChart>
            </ResponsiveContainer>
            <div className="pointer-events-none absolute inset-0 grid place-items-center text-center">
                <div>
                    <p className="num text-[30px] font-extrabold leading-none text-foreground">{centerValue}</p>
                    <p className="mt-1 text-[13px] text-muted-foreground">{centerLabel}</p>
                </div>
            </div>
        </div>
    );
}

/** Categorical series colours, fixed order (see --sv-series-* in index.css). */
export const SERIES_COLORS = [1, 2, 3, 4, 5, 6].map((n) => `var(--sv-series-${n})`);
export const SERIES_OTHER = 'var(--sv-series-other)';

export interface StackSeries {
    key: string;
    name: string;
    color: string;
}

/**
 * Stacked bars over time, one segment per series (e.g. income per site per
 * day). A 2px surface gap separates segments; only the top segment is
 * rounded. The tooltip lists every series plus the total. The legend is
 * left to the caller (with totals beside each name).
 */
export function StackedBars<T extends Record<string, any>>({
    data, xKey, series, height = 280, formatX, formatY, formatTooltip,
}: {
    data: T[];
    xKey: keyof T & string;
    series: StackSeries[];
    height?: number;
    formatX?: (value: any) => string;
    formatY?: (value: number) => string;
    formatTooltip?: (value: number) => string;
}) {
    const fmt = (v: number) => (formatTooltip ? formatTooltip(v) : String(v));
    return (
        <ResponsiveContainer width="100%" height={height}>
            <BarChart data={data} margin={{ top: 8, right: 0, left: 0, bottom: 0 }} barCategoryGap="22%">
                <CartesianGrid vertical={false} strokeDasharray="4 6" stroke="var(--sv-border)" />
                <XAxis dataKey={xKey} tick={AXIS_TICK} tickLine={false} axisLine={false} tickFormatter={formatX}
                       interval="preserveStartEnd" minTickGap={14} />
                <YAxis tick={AXIS_TICK} tickLine={false} axisLine={false} tickFormatter={formatY} width={52} />
                <Tooltip
                    {...tooltipStyle}
                    cursor={{ fill: 'var(--sv-chip)' }}
                    content={({ active, payload, label }) => {
                        if (!active || !payload?.length) return null;
                        const rows = payload.filter((p) => Number(p.value) > 0).reverse();
                        const total = payload.reduce((a, p) => a + (Number(p.value) || 0), 0);
                        return (
                            <div style={tooltipStyle.contentStyle} className="px-3 py-2">
                                <p style={tooltipStyle.labelStyle}>{formatX ? formatX(label) : String(label)}</p>
                                {rows.map((p) => (
                                    <p key={String(p.dataKey)} className="flex items-center justify-between gap-6">
                                        <span className="flex items-center gap-2">
                                            <span className="h-2.5 w-2.5 rounded-sm" style={{ background: p.color }} />
                                            {p.name}
                                        </span>
                                        <span className="num font-semibold">{fmt(Number(p.value))}</span>
                                    </p>
                                ))}
                                <p className="mt-1 flex justify-between gap-6 border-t border-border pt-1 font-semibold">
                                    <span>Total</span><span className="num">{fmt(total)}</span>
                                </p>
                            </div>
                        );
                    }}
                />
                {series.map((s, i) => (
                    <Bar key={s.key} dataKey={s.key} name={s.name} stackId="stack" fill={s.color}
                         stroke="var(--sv-surface)" strokeWidth={2} isAnimationActive={false}
                         radius={i === series.length - 1 ? [4, 4, 0, 0] : undefined} />
                ))}
            </BarChart>
        </ResponsiveContainer>
    );
}

/**
 * Ranked horizontal bars (largest first), each in its entity's colour, the
 * value written at the bar's end -- for "which site brings in the most".
 */
export function RankBars({ data, formatValue, height }: {
    data: { name: string; value: number; color: string }[];
    formatValue?: (v: number) => string;
    height?: number;
}) {
    const fmt = (v: number) => (formatValue ? formatValue(v) : String(v));
    return (
        <ResponsiveContainer width="100%" height={height ?? Math.max(120, data.length * 44)}>
            <BarChart data={data} layout="vertical" margin={{ top: 0, right: 88, left: 0, bottom: 0 }} barCategoryGap={10}>
                <XAxis type="number" hide />
                <YAxis type="category" dataKey="name" tick={{ ...AXIS_TICK, fill: 'var(--sv-text)' }} tickLine={false}
                       axisLine={false} width={130} />
                <Tooltip {...tooltipStyle} cursor={{ fill: 'var(--sv-chip)' }}
                         formatter={(v) => [fmt(Number(v)), 'Income']} />
                <Bar dataKey="value" radius={[0, 4, 4, 0]} isAnimationActive={false}>
                    {data.map((d) => <Cell key={d.name} fill={d.color} />)}
                    <LabelList dataKey="value" position="right" formatter={(v: any) => fmt(Number(v))}
                               style={{ fontSize: 12.5, fill: 'var(--sv-text)', fontWeight: 600 }} />
                </Bar>
            </BarChart>
        </ResponsiveContainer>
    );
}

/**
 * A few series over time as 2px lines on one axis (same unit only), with
 * a shared hover tooltip. The legend is the caller's (names + latest values).
 */
export function LineTrend<T extends Record<string, any>>({
    data, xKey, series, height = 220, formatX, formatY, formatTooltip, yMax,
}: {
    data: T[];
    xKey: keyof T & string;
    series: StackSeries[];
    height?: number;
    formatX?: (value: any) => string;
    formatY?: (value: number) => string;
    formatTooltip?: (value: number) => string;
    yMax?: number;
}) {
    return (
        <ResponsiveContainer width="100%" height={height}>
            <LineChart data={data} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
                <CartesianGrid vertical={false} strokeDasharray="4 6" stroke="var(--sv-border)" />
                <XAxis dataKey={xKey} tick={AXIS_TICK} tickLine={false} axisLine={false} tickFormatter={formatX}
                       interval="preserveStartEnd" minTickGap={24} />
                <YAxis tick={AXIS_TICK} tickLine={false} axisLine={false} tickFormatter={formatY} width={44}
                       domain={yMax != null ? [0, yMax] : [0, 'auto']} allowDecimals={false} />
                <Tooltip {...tooltipStyle}
                         labelFormatter={(l) => (formatX ? formatX(l) : String(l))}
                         formatter={(v, n) => [formatTooltip ? formatTooltip(Number(v)) : String(v), String(n)]} />
                {series.map((s) => (
                    <Line key={s.key} type="monotone" dataKey={s.key} name={s.name} stroke={s.color} strokeWidth={2}
                          dot={false} activeDot={{ r: 4, stroke: 'var(--sv-surface)', strokeWidth: 2 }}
                          isAnimationActive={false} connectNulls />
                ))}
            </LineChart>
        </ResponsiveContainer>
    );
}
