import { useState } from 'react';
import { Check, Copy } from 'lucide-react';

/**
 * Renders the setup guides kept as Markdown in src/content (one copy for
 * the repo and the admin portal). Only what those guides use: headings,
 * paragraphs, bullet and numbered lists (one level of nesting), fenced
 * code, **bold**, *italic* and `code`. Every code block gets a Copy button
 * -- the point of showing a guide in the portal is pasting its commands
 * into a router terminal. Built from React elements, never raw HTML.
 */

type ListItem = { text: string; children: ListItem[] };
type Block =
    | { kind: 'h'; level: number; text: string; id: string }
    | { kind: 'p'; text: string }
    | { kind: 'code'; text: string }
    | { kind: 'list'; ordered: boolean; items: ListItem[] };

export const slugify = (s: string) => s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/(^-|-$)/g, '');

export function parseGuide(source: string): Block[] {
    const lines = source.replace(/\r\n/g, '\n').split('\n');
    const blocks: Block[] = [];
    let para: string[] = [];
    let list: { ordered: boolean; items: ListItem[] } | null = null;

    const flushPara = () => {
        if (para.length) blocks.push({ kind: 'p', text: para.join(' ') });
        para = [];
    };
    const flushList = () => {
        if (list) blocks.push({ kind: 'list', ...list });
        list = null;
    };

    for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        const fence = line.match(/^(\s*)```/);
        if (fence) {
            flushPara();
            flushList();
            const indent = fence[1].length;
            const body: string[] = [];
            for (i++; i < lines.length && !/^\s*```/.test(lines[i]); i++) body.push(lines[i].slice(indent));
            blocks.push({ kind: 'code', text: body.join('\n') });
            continue;
        }
        const heading = line.match(/^(#{1,4})\s+(.*)$/);
        if (heading) {
            flushPara();
            flushList();
            blocks.push({ kind: 'h', level: heading[1].length, text: heading[2], id: slugify(heading[2]) });
            continue;
        }
        const item = line.match(/^(\s*)(-|\d+\.)\s+(.*)$/);
        if (item) {
            flushPara();
            const ordered = item[2] !== '-';
            const nested = item[1].length >= 2;
            const current = list as { ordered: boolean; items: ListItem[] } | null;
            if (nested && current?.items.length) {
                current.items[current.items.length - 1].children.push({ text: item[3], children: [] });
            } else {
                if (!current || current.ordered !== ordered) {
                    flushList();
                    list = { ordered, items: [] };
                }
                (list as unknown as { items: ListItem[] }).items.push({ text: item[3], children: [] });
            }
            continue;
        }
        if (!line.trim()) {
            flushPara();
            // A blank line inside a list (before a nested code block, say)
            // doesn't end it; the next non-list line does.
            continue;
        }
        const current = list as { ordered: boolean; items: ListItem[] } | null;
        if (current && /^\s+/.test(line)) {
            // Continuation of the last list item (or its last sub-item).
            const last = current.items[current.items.length - 1];
            const target = last.children.length ? last.children[last.children.length - 1] : last;
            target.text += ` ${line.trim()}`;
            continue;
        }
        flushList();
        para.push(line.trim());
    }
    flushPara();
    flushList();
    return blocks;
}

function Inline({ text }: { text: string }) {
    const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*]*\*)/g).filter(Boolean);
    return (
        <>
            {parts.map((part, i) => {
                // Bold may hold code (**`ether1`**), so its inside is parsed too.
                if (part.startsWith('**')) return <strong key={i} className="font-semibold text-foreground"><Inline text={part.slice(2, -2)} /></strong>;
                if (part.startsWith('`')) return <code key={i} className="rounded bg-secondary px-1 py-0.5 font-mono text-[0.85em] text-foreground">{part.slice(1, -1)}</code>;
                if (part.startsWith('*')) return <em key={i}><Inline text={part.slice(1, -1)} /></em>;
                return <span key={i}>{part}</span>;
            })}
        </>
    );
}

function CodeBlock({ text }: { text: string }) {
    const [copied, setCopied] = useState(false);
    const copy = async () => {
        try {
            await navigator.clipboard.writeText(text);
        } catch {
            // No clipboard API (plain-http page): fall back to a hidden textarea.
            const area = document.createElement('textarea');
            area.value = text;
            document.body.appendChild(area);
            area.select();
            document.execCommand('copy');
            area.remove();
        }
        setCopied(true);
        setTimeout(() => setCopied(false), 1500);
    };
    return (
        <div className="relative my-3">
            <button
                onClick={copy}
                className="absolute right-2 top-2 flex items-center gap-1 rounded-md border border-border bg-card px-2 py-1 text-[12px] font-semibold text-foreground hover:bg-secondary"
            >
                {copied ? <><Check className="h-3.5 w-3.5 text-ok" /> Copied</> : <><Copy className="h-3.5 w-3.5" /> Copy</>}
            </button>
            <pre className="overflow-x-auto rounded-xl bg-secondary p-4 pr-24 font-mono text-[12.5px] leading-relaxed text-foreground">{text}</pre>
        </div>
    );
}

function List({ ordered, items }: { ordered: boolean; items: ListItem[] }) {
    const Tag = ordered ? 'ol' : 'ul';
    return (
        <Tag className={`my-2 space-y-1.5 pl-5 ${ordered ? 'list-decimal' : 'list-disc'}`}>
            {items.map((item, i) => (
                <li key={i}>
                    <Inline text={item.text} />
                    {item.children.length > 0 && <List ordered={false} items={item.children} />}
                </li>
            ))}
        </Tag>
    );
}

export default function GuideMarkdown({ blocks, skipTitle = true }: { blocks: Block[]; skipTitle?: boolean }) {
    return (
        <div className="text-[14px] leading-relaxed text-muted-foreground">
            {blocks.map((b, i) => {
                if (b.kind === 'h') {
                    if (b.level === 1 && skipTitle) return null;
                    if (b.level <= 2) return <h3 key={i} id={b.id} className="mb-2 mt-7 scroll-mt-24 text-[17px] font-bold text-foreground first:mt-0">{b.text}</h3>;
                    return <h4 key={i} id={b.id} className="mb-1.5 mt-5 scroll-mt-24 text-[15px] font-semibold text-foreground">{b.text}</h4>;
                }
                if (b.kind === 'p') return <p key={i} className="my-2"><Inline text={b.text} /></p>;
                if (b.kind === 'code') return <CodeBlock key={i} text={b.text} />;
                return <List key={i} ordered={b.ordered} items={b.items} />;
            })}
        </div>
    );
}
