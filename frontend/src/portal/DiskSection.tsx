import { useQuery } from "@tanstack/react-query";

import { bytes, getDisk, type DiskItem } from "./opsApi";

/** What Waypoint keeps on disk: downloaded extracts, walking graphs, the database, and what's free. */
export function DiskSection() {
  const disk = useQuery({ queryKey: ["disk"], queryFn: getDisk });
  const d = disk.data;
  const sum = (items: DiskItem[]) => items.reduce((n, i) => n + i.bytes, 0);

  return (
    <section className="rounded-[24px] border border-line bg-card p-5">
      <h3 className="font-display text-2xl">Disk</h3>
      <p className="text-sm text-muted">Downloads and walking graphs live in data/; the database in its own volume.</p>
      {d && (
        <>
          <div className="mt-4 grid gap-3 sm:grid-cols-4">
            <Tile label="Extracts" value={bytes(sum(d.extracts))} />
            <Tile label="Walking graphs" value={bytes(sum(d.graphs))} />
            <Tile label="Database" value={bytes(d.database_bytes)} />
            <Tile
              label="Free on the data disk"
              value={d.free_bytes === null ? "–" : bytes(d.free_bytes)}
              note={d.total_bytes === null ? undefined : `of ${bytes(d.total_bytes)}`}
            />
          </div>
          <div className="mt-5 grid gap-6 lg:grid-cols-2">
            <Bars title="Extracts (data/raw)" items={d.extracts} />
            <Bars title="Walking graphs (data/osrm)" items={d.graphs} />
          </div>
        </>
      )}
      {disk.isError && <p className="mt-3 text-sm text-coral">{disk.error.message}</p>}
    </section>
  );
}

function Tile({ label, value, note }: { label: string; value: string; note?: string }) {
  return (
    <div className="rounded-2xl border border-line p-3">
      <p className="font-mono text-[10px] uppercase tracking-widest text-muted">{label}</p>
      <p className="font-display text-2xl">{value}</p>
      {note && <p className="text-xs text-muted">{note}</p>}
    </div>
  );
}

/** One measure, one hue: each item's size against the largest. */
function Bars({ title, items }: { title: string; items: DiskItem[] }) {
  const peak = Math.max(1, ...items.map((i) => i.bytes));
  return (
    <div>
      <p className="font-mono text-[11px] uppercase tracking-widest text-muted">{title}</p>
      {items.length === 0 ? (
        <p className="mt-2 text-sm text-muted">Nothing here.</p>
      ) : (
        <ul className="mt-2 space-y-1.5">
          {items.slice(0, 12).map((i) => (
            <li key={i.name} className="grid grid-cols-[minmax(0,11rem)_1fr] items-center gap-3 text-sm">
              <span className="truncate" title={i.name}>
                {i.name}
              </span>
              <span className="flex items-center gap-2">
                <span className="h-3 rounded-r-[4px] bg-sea" style={{ width: `${Math.max(2, (i.bytes / peak) * 100)}%` }} />
                <span className="shrink-0 font-mono text-xs tabular-nums">{bytes(i.bytes)}</span>
              </span>
            </li>
          ))}
          {items.length > 12 && <li className="text-xs text-muted">and {items.length - 12} more</li>}
        </ul>
      )}
    </div>
  );
}
