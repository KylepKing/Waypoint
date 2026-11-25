import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { CircleAlert } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { fold } from "../trip/format";

export interface Option<T> {
  key: string;
  label: string;
  note: string;
  value: T;
}

interface Props<T> {
  id: string;
  label: string; // the accessible name
  placeholder: string;
  queryKey: unknown[]; // what the search is over; the folded text is appended
  search: (q: string) => Promise<Option<T>[]>;
  onPick: (value: T) => void;
  invalidText: (text: string) => string;
  emptyText: string;
  autoFocus?: boolean;
  onEscape?: () => void; // Escape with the list already closed
  className?: string;
}

/** A search box that only accepts a real pick: a suggestion chosen with the mouse or the arrow
 * keys and Enter, or text that matches a suggestion's full name exactly (case and accents
 * ignored). Anything else turns the field red with a message, and nothing is picked. */
export function Combobox<T>({
  id,
  label,
  placeholder,
  queryKey,
  search,
  onPick,
  invalidText,
  emptyText,
  autoFocus,
  onEscape,
  className = "",
}: Props<T>) {
  const [text, setText] = useState("");
  const [debounced, setDebounced] = useState("");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const [failed, setFailed] = useState<string | null>(null); // the text that was rejected
  const pending = useRef<"enter" | "blur" | null>(null); // a commit waiting for results to arrive

  useEffect(() => {
    const timer = setTimeout(() => setDebounced(text.trim()), 150);
    return () => clearTimeout(timer);
  }, [text]);

  const results = useQuery({
    queryKey: [...queryKey, fold(debounced)],
    queryFn: () => search(debounced),
    enabled: fold(debounced) !== "",
    placeholderData: keepPreviousData,
    staleTime: 60_000,
    retry: 1,
  });
  const typed = fold(text) !== "";
  const options = typed ? (results.data ?? []) : [];
  const upToDate = typed && fold(debounced) === fold(text) && results.isSuccess && !results.isPlaceholderData;

  useEffect(() => {
    setActive(options.length ? 0 : -1); // a new result list starts at its first option
  }, [results.data]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (active >= 0) document.getElementById(`${id}-o${active}`)?.scrollIntoView({ block: "nearest" });
  }, [active, id]);

  const pick = (option: Option<T>) => {
    pending.current = null;
    setText("");
    setDebounced("");
    setOpen(false);
    setFailed(null);
    onPick(option.value);
  };

  const commit = (how: "enter" | "blur") => {
    if (!typed) {
      setFailed(null);
      return;
    }
    if (!upToDate) {
      pending.current = how; // decided once the results for this exact text are in
      return;
    }
    pending.current = null;
    const exact = options.find((o) => fold(o.label) === fold(text));
    if (exact) pick(exact);
    else if (how === "enter" && open && active >= 0 && options[active]) pick(options[active]);
    else {
      setOpen(false);
      setFailed(text.trim());
    }
  };

  useEffect(() => {
    if (pending.current && upToDate) commit(pending.current);
    else if (pending.current && results.isError) {
      pending.current = null;
      setFailed(text.trim());
    }
  });

  const showList = open && typed;
  const errorId = `${id}-error`;
  const listId = `${id}-list`;

  return (
    <div className={`relative ${className}`}>
      <input
        id={id}
        type="text"
        role="combobox"
        autoComplete="off"
        aria-label={label}
        aria-autocomplete="list"
        aria-expanded={showList}
        aria-controls={listId}
        aria-activedescendant={showList && active >= 0 ? `${id}-o${active}` : undefined}
        aria-invalid={failed !== null || undefined}
        aria-describedby={failed !== null ? errorId : undefined}
        autoFocus={autoFocus}
        value={text}
        placeholder={placeholder}
        onChange={(e) => {
          setText(e.target.value);
          setFailed(null);
          setOpen(true);
        }}
        onFocus={() => setOpen(true)}
        onBlur={() => {
          setOpen(false);
          commit("blur");
        }}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown" && options.length) {
            e.preventDefault();
            setOpen(true);
            setActive((a) => (a + 1) % options.length);
          } else if (e.key === "ArrowUp" && options.length) {
            e.preventDefault();
            setOpen(true);
            setActive((a) => (a - 1 + options.length) % options.length);
          } else if (e.key === "Escape") {
            if (showList) setOpen(false);
            else onEscape?.();
          } else if (e.key === "Enter") {
            e.preventDefault();
            commit("enter");
          }
        }}
        className="w-full rounded-xl border border-line bg-paper px-3 py-2 text-sm text-ink placeholder:text-muted focus:outline-none focus-visible:border-sea focus-visible:ring-3 focus-visible:ring-sea-soft aria-[invalid=true]:border-coral aria-[invalid=true]:ring-3 aria-[invalid=true]:ring-coral-soft"
      />
      <ul
        id={listId}
        role="listbox"
        aria-label={label}
        hidden={!showList}
        className="absolute left-0 right-0 top-[calc(100%+4px)] z-20 max-h-64 overflow-y-auto rounded-xl border border-line bg-card p-1 shadow-[0_14px_30px_-16px_rgba(19,33,60,.45)]"
      >
        {options.map((o, i) => (
          <li
            key={o.key}
            id={`${id}-o${i}`}
            role="option"
            aria-selected={i === active}
            onMouseDown={(e) => {
              e.preventDefault(); // keep focus: the blur would judge the half-typed text
              pick(o);
            }}
            onMouseEnter={() => setActive(i)}
            className="flex cursor-pointer justify-between gap-3 rounded-lg px-2.5 py-1.5 text-sm aria-selected:bg-sea-soft"
          >
            <span className="min-w-0 truncate">{o.label}</span>
            <small className="shrink-0 text-xs text-muted">{o.note}</small>
          </li>
        ))}
        {options.length === 0 && (
          <li role="option" aria-selected={false} aria-disabled="true" className="px-2.5 py-1.5 text-sm text-muted">
            {results.isError ? "Search is unavailable right now." : upToDate ? emptyText : "Searching…"}
          </li>
        )}
      </ul>
      {failed !== null && (
        <p id={errorId} role="alert" className="mt-1.5 flex items-start gap-1.5 text-[12.5px] text-[#b8441b]">
          <CircleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          {invalidText(failed)}
        </p>
      )}
    </div>
  );
}
