import type { ButtonHTMLAttributes, HTMLAttributes, ReactNode } from "react";

export type BadgeTone = "neutral" | "accent" | "mixed" | "success" | "warning" | "danger";

export function Badge({
  children,
  tone = "neutral",
  className = "",
}: {
  children: ReactNode;
  tone?: BadgeTone;
  className?: string;
}) {
  const toneStyles: Record<BadgeTone, { bg: string; color: string; border: string }> = {
    neutral: {
      bg: "var(--or-bg-elevated)",
      color: "var(--or-text-secondary)",
      border: "var(--or-border-subtle)",
    },
    accent: {
      bg: "var(--or-accent-soft)",
      color: "var(--or-accent-hover)",
      border: "rgba(99, 102, 241, 0.35)",
    },
    mixed: {
      bg: "var(--or-status-mixed-soft)",
      color: "var(--or-status-mixed)",
      border: "rgba(124, 92, 255, 0.4)",
    },
    success: {
      bg: "var(--or-status-ok-soft)",
      color: "var(--or-status-ok)",
      border: "rgba(16, 185, 129, 0.35)",
    },
    warning: {
      bg: "var(--or-status-warn-soft)",
      color: "var(--or-status-warn)",
      border: "rgba(245, 158, 11, 0.35)",
    },
    danger: {
      bg: "var(--or-status-danger-soft)",
      color: "var(--or-status-danger)",
      border: "rgba(239, 68, 68, 0.35)",
    },
  };
  const style = toneStyles[tone];
  return (
    <span
      className={`inline-flex items-center gap-1 px-2 py-0.5 text-xs font-medium or-tabular ${className}`}
      style={{
        borderRadius: "6px",
        backgroundColor: style.bg,
        color: style.color,
        border: `1px solid ${style.border}`,
      }}
    >
      {children}
    </span>
  );
}

export type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";

export function Button({
  children,
  variant = "secondary",
  size = "md",
  className = "",
  type = "button",
  ...rest
}: ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: ButtonVariant;
  size?: "sm" | "md";
}) {
  const sizeClass = size === "sm" ? "px-2.5 py-1.5 text-xs" : "px-3.5 py-2 text-sm";
  const styles: Record<ButtonVariant, { bg: string; color: string; border: string }> = {
    primary: {
      bg: "var(--or-accent)",
      color: "#ffffff",
      border: "transparent",
    },
    secondary: {
      bg: "var(--or-bg-elevated)",
      color: "var(--or-text-primary)",
      border: "var(--or-border-subtle)",
    },
    ghost: {
      bg: "transparent",
      color: "var(--or-text-secondary)",
      border: "transparent",
    },
    danger: {
      bg: "var(--or-status-danger-soft)",
      color: "var(--or-status-danger)",
      border: "rgba(239, 68, 68, 0.35)",
    },
  };
  const s = styles[variant];
  return (
    <button
      type={type}
      className={`inline-flex items-center justify-center gap-2 font-medium cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed or-transition or-focus-ring ${sizeClass} ${className}`}
      style={{
        borderRadius: "8px",
        backgroundColor: s.bg,
        color: s.color,
        border: `1px solid ${s.border}`,
      }}
      {...rest}
    >
      {children}
    </button>
  );
}

export function SurfaceCard({
  children,
  className = "",
  ...rest
}: HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      className={`p-5 ${className}`}
      style={{
        borderRadius: "10px",
        backgroundColor: "var(--or-bg-surface)",
        border: "1px solid var(--or-border-subtle)",
      }}
      {...rest}
    >
      {children}
    </div>
  );
}

export function ToggleSwitch({
  checked,
  onChange,
  label,
  disabled = false,
}: {
  checked: boolean | "mixed";
  onChange: (next: boolean) => void;
  label: string;
  disabled?: boolean;
}) {
  const ariaChecked = checked === "mixed" ? "mixed" : checked;
  const isActive = checked === true || checked === "mixed";
  return (
    <button
      type="button"
      role="switch"
      aria-checked={ariaChecked}
      aria-label={label}
      disabled={disabled}
      onClick={() => onChange(checked === true ? false : true)}
      className="relative inline-flex h-6 w-11 shrink-0 items-center cursor-pointer disabled:opacity-50 or-transition or-focus-ring"
      style={{
        borderRadius: "9999px",
        backgroundColor:
          checked === "mixed"
            ? "var(--or-status-mixed)"
            : isActive
              ? "var(--or-accent)"
              : "var(--or-bg-elevated)",
        border: "1px solid var(--or-border-strong)",
      }}
    >
      {checked === "mixed" ? (
        <span
          aria-hidden="true"
          className="mx-auto block h-0.5 w-3.5 rounded-full bg-white"
        />
      ) : (
        <span
          aria-hidden="true"
          className="inline-block h-4 w-4 rounded-full bg-white or-transition"
          style={{
            transform: checked ? "translateX(22px)" : "translateX(3px)",
          }}
        />
      )}
    </button>
  );
}

export function StatusDot({
  tone,
  pulse = false,
}: {
  tone: "live" | "warning" | "offline";
  pulse?: boolean;
}) {
  const color =
    tone === "live"
      ? "var(--or-status-ok)"
      : tone === "warning"
        ? "var(--or-status-warn)"
        : "var(--or-text-muted)";
  return (
    <span className="relative inline-flex h-2.5 w-2.5 items-center justify-center">
      {pulse && tone === "live" ? (
        <span
          className="absolute inline-flex h-full w-full animate-ping rounded-full opacity-60"
          style={{ backgroundColor: color }}
        />
      ) : null}
      <span
        className="relative inline-flex h-2 w-2 rounded-full"
        style={{ backgroundColor: color }}
      />
    </span>
  );
}

export function KbdShortcut({ keys }: { keys: string }) {
  return (
    <kbd
      className="inline-flex items-center px-1.5 py-0.5 text-[11px] or-mono"
      style={{
        borderRadius: "6px",
        backgroundColor: "var(--or-bg-elevated)",
        color: "var(--or-text-muted)",
        border: "1px solid var(--or-border-subtle)",
      }}
    >
      {keys}
    </kbd>
  );
}
