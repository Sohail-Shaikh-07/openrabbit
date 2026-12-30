import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { apiRequest } from "../lib/apiClient";
import type { PlatformEvent, SseConnectionState } from "../types/platform";

const MAX_CLIENT_EVENTS = 100;

const KNOWN_SSE_EVENT_TYPES = [
  "webhook.dispatch_started",
  "webhook.dispatch_succeeded",
  "webhook.dispatch_failed",
  "review.completed",
  "quality_gate.evaluated",
  "approvability.evaluated",
  "fix_pr.created",
] as const;

export interface LiveEventsContextValue {
  connectionState: SseConnectionState;
  events: PlatformEvent[];
  repositoryFilter: string | null;
  paused: boolean;
  setRepositoryFilter: (repo: string | null) => void;
  togglePaused: () => void;
  pushSyntheticEvent: (event: PlatformEvent) => void;
  clearEvents: () => void;
}

const SEED_PREVIEW_EVENTS: PlatformEvent[] = [
  {
    sequence: 3,
    event_id: "evt-seed-3",
    event_type: "quality_gate.evaluated",
    timestamp: "2026-12-30T19:00:12Z",
    repository: "Sohail-Shaikh-07/openrabbit",
    payload: { pr_number: 381, overall_grade: "A", passed: true },
  },
  {
    sequence: 2,
    event_id: "evt-seed-2",
    event_type: "approvability.evaluated",
    timestamp: "2026-12-30T18:54:00Z",
    repository: "Sohail-Shaikh-07/openrabbit",
    payload: { pr_number: 379, verdict: "would_approve", preview: true },
  },
  {
    sequence: 1,
    event_id: "evt-seed-1",
    event_type: "review.completed",
    timestamp: "2026-12-30T18:42:30Z",
    repository: "Sohail-Shaikh-07/openrabbit",
    payload: { pr_number: 377, findings_count: 0, confidence_score: 5 },
  },
];

const LiveEventsContext = createContext<LiveEventsContextValue | null>(null);

export function LiveEventsProvider({
  children,
  enabled = true,
  demoMode = false,
}: {
  children: ReactNode;
  enabled?: boolean;
  demoMode?: boolean;
}) {
  const [connectionState, setConnectionState] = useState<SseConnectionState>(
    demoMode ? "live" : enabled ? "connecting" : "offline",
  );
  const [events, setEvents] = useState<PlatformEvent[]>(
    demoMode ? SEED_PREVIEW_EVENTS : [],
  );
  const [repositoryFilter, setRepositoryFilter] = useState<string | null>(null);
  const [paused, setPaused] = useState<boolean>(false);
  const reconnectTimerRef = useRef<number | null>(null);
  const backoffMsRef = useRef<number>(1000);

  const appendEvent = useCallback((incoming: PlatformEvent) => {
    setEvents((prev) => {
      if (prev.some((e) => e.event_id === incoming.event_id)) {
        return prev;
      }
      return [incoming, ...prev].slice(0, MAX_CLIENT_EVENTS);
    });
  }, []);

  useEffect(() => {
    if (paused) {
      setConnectionState("paused");
      return;
    }
    if (demoMode) {
      setConnectionState("live");
      setEvents((prev) => (prev.length > 0 ? prev : SEED_PREVIEW_EVENTS));
      return;
    }
    if (!enabled || typeof EventSource === "undefined") {
      setConnectionState("offline");
      return;
    }

    let cancelled = false;
    let source: EventSource | null = null;

    const hydrateRecent = async () => {
      try {
        const query = repositoryFilter
          ? `?limit=25&repository=${encodeURIComponent(repositoryFilter)}`
          : "?limit=25";
        const data = await apiRequest<{ events: PlatformEvent[] }>(
          `/api/v1/events/recent${query}`,
        );
        if (!cancelled && Array.isArray(data.events)) {
          setEvents((prev) => {
            const seen = new Set(prev.map((p) => p.event_id));
            const merged = [...prev];
            for (const item of [...data.events].reverse()) {
              if (!seen.has(item.event_id)) {
                merged.push(item);
                seen.add(item.event_id);
              }
            }
            merged.sort((a, b) => b.sequence - a.sequence);
            return merged.slice(0, MAX_CLIENT_EVENTS);
          });
        }
      } catch {
        // SSE connect below handles state transitions
      }
    };

    const connect = () => {
      if (cancelled) {
        return;
      }
      setConnectionState((curr) => (curr === "reconnecting" ? "reconnecting" : "connecting"));
      const url = repositoryFilter
        ? `/api/v1/events/stream?repository=${encodeURIComponent(repositoryFilter)}`
        : "/api/v1/events/stream";
      source = new EventSource(url, { withCredentials: true });

      source.addEventListener("connected", () => {
        if (!cancelled) {
          backoffMsRef.current = 1000;
          setConnectionState("live");
        }
      });

      const handlePayload = (ev: MessageEvent<string>) => {
        if (cancelled) {
          return;
        }
        try {
          const parsed = JSON.parse(ev.data) as PlatformEvent;
          if (parsed && typeof parsed.event_id === "string") {
            appendEvent(parsed);
          }
        } catch {
          // ignore malformed event payload
        }
      };

      source.onmessage = handlePayload;
      for (const eventName of KNOWN_SSE_EVENT_TYPES) {
        source.addEventListener(eventName, handlePayload as EventListener);
      }

      source.onerror = () => {
        if (source) {
          source.close();
          source = null;
        }
        if (cancelled) {
          return;
        }
        setConnectionState("reconnecting");
        const delay = Math.min(15000, backoffMsRef.current);
        backoffMsRef.current = Math.min(15000, backoffMsRef.current * 2);
        reconnectTimerRef.current = window.setTimeout(connect, delay);
      };
    };

    void hydrateRecent();
    connect();

    return () => {
      cancelled = true;
      if (reconnectTimerRef.current !== null) {
        window.clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;
      }
      if (source) {
        source.close();
      }
    };
  }, [appendEvent, demoMode, enabled, paused, repositoryFilter]);

  const togglePaused = useCallback(() => {
    setPaused((prev) => !prev);
  }, []);

  const clearEvents = useCallback(() => {
    setEvents([]);
  }, []);

  const value = useMemo<LiveEventsContextValue>(
    () => ({
      connectionState,
      events,
      repositoryFilter,
      paused,
      setRepositoryFilter,
      togglePaused,
      pushSyntheticEvent: appendEvent,
      clearEvents,
    }),
    [
      appendEvent,
      clearEvents,
      connectionState,
      events,
      paused,
      repositoryFilter,
      togglePaused,
    ],
  );

  return <LiveEventsContext.Provider value={value}>{children}</LiveEventsContext.Provider>;
}

export function useLiveEvents(): LiveEventsContextValue {
  const ctx = useContext(LiveEventsContext);
  if (!ctx) {
    throw new Error("useLiveEvents must be used inside LiveEventsProvider");
  }
  return ctx;
}
