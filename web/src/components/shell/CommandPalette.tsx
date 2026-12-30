import { Search } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { PLATFORM_NAV_ITEMS } from "../../lib/navigation";
import type { NavSectionId, ThemeMode } from "../../types/platform";
import { Badge, KbdShortcut } from "../ui/Primitives";

interface CommandOption {
  id: string;
  label: string;
  description: string;
  badge?: string;
  onSelect: () => void;
}

export function CommandPalette({
  open,
  onClose,
  onNavigate,
  theme,
  onToggleTheme,
  streamPaused,
  onToggleStreamPaused,
}: {
  open: boolean;
  onClose: () => void;
  onNavigate: (section: NavSectionId) => void;
  theme: ThemeMode;
  onToggleTheme: () => void;
  streamPaused: boolean;
  onToggleStreamPaused: () => void;
}) {
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);

  const options = useMemo<CommandOption[]>(() => {
    const navOptions: CommandOption[] = PLATFORM_NAV_ITEMS.map((item) => ({
      id: `nav-${item.id}`,
      label: `Go to ${item.label}`,
      description: item.shortDescription,
      badge: item.shortcutHint,
      onSelect: () => {
        onNavigate(item.id);
        onClose();
      },
    }));

    const utilityOptions: CommandOption[] = [
      {
        id: "action-theme",
        label: `Switch appearance to ${theme === "dark" ? "Light" : "Dark"} mode`,
        description: "Toggle high-contrast color tokens across the workspace shell",
        onSelect: () => {
          onToggleTheme();
          onClose();
        },
      },
      {
        id: "action-stream",
        label: streamPaused ? "Resume live SSE event stream" : "Pause live SSE event stream",
        description: "Control real-time webhook, review, and check-run notifications",
        onSelect: () => {
          onToggleStreamPaused();
          onClose();
        },
      },
    ];
    return [...navOptions, ...utilityOptions];
  }, [onClose, onNavigate, onToggleStreamPaused, onToggleTheme, streamPaused, theme]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) {
      return options;
    }
    return options.filter(
      (opt) =>
        opt.label.toLowerCase().includes(q) || opt.description.toLowerCase().includes(q),
    );
  }, [options, query]);

  useEffect(() => {
    if (open) {
      setQuery("");
      setActiveIndex(0);
      window.setTimeout(() => inputRef.current?.focus(), 0);
    }
  }, [open]);

  if (!open) {
    return null;
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Command palette"
      className="fixed inset-0 z-50 flex items-start justify-center pt-20 px-4"
      style={{ backgroundColor: "rgba(5, 7, 12, 0.72)", backdropFilter: "blur(4px)" }}
      onMouseDown={(ev) => {
        if (ev.target === ev.currentTarget) {
          onClose();
        }
      }}
    >
      <div
        className="w-full max-w-xl overflow-hidden shadow-2xl"
        style={{
          borderRadius: "12px",
          backgroundColor: "var(--or-bg-surface)",
          border: "1px solid var(--or-border-strong)",
        }}
        onKeyDown={(ev) => {
          if (ev.key === "Escape") {
            ev.preventDefault();
            onClose();
          } else if (ev.key === "ArrowDown") {
            ev.preventDefault();
            setActiveIndex((prev) => (filtered.length ? (prev + 1) % filtered.length : 0));
          } else if (ev.key === "ArrowUp") {
            ev.preventDefault();
            setActiveIndex((prev) =>
              filtered.length ? (prev - 1 + filtered.length) % filtered.length : 0,
            );
          } else if (ev.key === "Enter" && filtered[activeIndex]) {
            ev.preventDefault();
            filtered[activeIndex].onSelect();
          }
        }}
      >
        <div
          className="flex items-center gap-3 px-4 py-3"
          style={{ borderBottom: "1px solid var(--or-border-subtle)" }}
        >
          <Search size={16} style={{ color: "var(--or-text-muted)" }} />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(ev) => {
              setQuery(ev.target.value);
              setActiveIndex(0);
            }}
            placeholder="Jump to view, repository governance, or workspace action..."
            aria-label="Search commands"
            className="w-full bg-transparent text-sm outline-none"
            style={{ color: "var(--or-text-primary)" }}
          />
          <KbdShortcut keys="ESC" />
        </div>

        <ul
          role="listbox"
          aria-label="Available commands"
          className="max-h-80 overflow-y-auto p-2 m-0 list-none"
        >
          {filtered.length === 0 ? (
            <li
              className="px-3 py-6 text-center text-sm"
              style={{ color: "var(--or-text-muted)" }}
            >
              No matching views or commands.
            </li>
          ) : (
            filtered.map((opt, idx) => {
              const selected = idx === activeIndex;
              return (
                <li key={opt.id} role="option" aria-selected={selected}>
                  <button
                    type="button"
                    onClick={opt.onSelect}
                    onMouseEnter={() => setActiveIndex(idx)}
                    className="flex w-full items-center justify-between gap-3 px-3 py-2.5 text-left cursor-pointer or-transition"
                    style={{
                      borderRadius: "8px",
                      backgroundColor: selected ? "var(--or-bg-elevated)" : "transparent",
                    }}
                  >
                    <div className="min-w-0">
                      <div
                        className="text-sm font-medium truncate"
                        style={{ color: "var(--or-text-primary)" }}
                      >
                        {opt.label}
                      </div>
                      <div
                        className="text-xs truncate mt-0.5"
                        style={{ color: "var(--or-text-secondary)" }}
                      >
                        {opt.description}
                      </div>
                    </div>
                    {opt.badge ? <Badge tone="neutral">{opt.badge}</Badge> : null}
                  </button>
                </li>
              );
            })
          )}
        </ul>
      </div>
    </div>
  );
}
