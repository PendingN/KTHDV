"use client";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { api } from "@/lib/api";
import type { Notification } from "@/lib/contracts";
import { Page, Panel, ResourceState, Action } from "./common";

type NotificationsState = {
  data?: Notification[];
  error?: string;
  loading: boolean;
  unreadCount: number;
  reload: () => void;
  markRead: (id: number) => Promise<void>;
};

const NotificationsContext = createContext<NotificationsState | null>(null);

export function NotificationsProvider({ children }: { children: ReactNode }) {
  const [version, setVersion] = useState(0);
  const [state, setState] = useState<{
    loadedVersion: number;
    data?: Notification[];
    error?: string;
  }>({ loadedVersion: -1 });

  useEffect(() => {
    const controller = new AbortController();
    api<Notification[]>("recurring", "/notifications", {
      signal: controller.signal,
    })
      .then((data) => {
        if (!controller.signal.aborted) {
          setState({ loadedVersion: version, data });
        }
      })
      .catch((error) => {
        if (!controller.signal.aborted) {
          setState((prev) => ({
            loadedVersion: version,
            data: prev.data,
            error:
              error instanceof Error
                ? error.message
                : "Chưa tải được thông báo",
          }));
        }
      });
    return () => controller.abort();
  }, [version]);

  useEffect(() => {
    if (typeof EventSource === "undefined") return;
    const stream = new EventSource("/api/recurring/notifications/stream");
    const onNotification = (event: MessageEvent<string>) => {
      try {
        const incoming = JSON.parse(event.data) as Notification;
        if (!incoming || typeof incoming.id !== "number") return;
        setState((prev) => {
          const current = prev.data ?? [];
          if (current.some((item) => item.id === incoming.id)) return prev;
          return { ...prev, data: [incoming, ...current] };
        });
      } catch {
        // Ignore malformed SSE frames.
      }
    };
    stream.addEventListener("notification", onNotification as EventListener);
    return () => {
      stream.removeEventListener(
        "notification",
        onNotification as EventListener,
      );
      stream.close();
    };
  }, []);

  const reload = useCallback(() => setVersion((v) => v + 1), []);

  const markRead = useCallback(async (id: number) => {
    await api("recurring", "/notifications/" + id + "/read", {
      method: "PATCH",
    });
    setState((prev) => ({
      ...prev,
      data: prev.data?.map((item) =>
        item.id === id ? { ...item, is_read: 1 } : item,
      ),
    }));
  }, []);

  const value = useMemo<NotificationsState>(() => {
    const unreadCount = (state.data ?? []).filter((n) => !n.is_read).length;
    return {
      data: state.data,
      error: state.loadedVersion === version ? state.error : undefined,
      loading: state.loadedVersion !== version,
      unreadCount,
      reload,
      markRead,
    };
  }, [state, version, reload, markRead]);

  return (
    <NotificationsContext.Provider value={value}>
      {children}
    </NotificationsContext.Provider>
  );
}

export function useNotifications() {
  const ctx = useContext(NotificationsContext);
  if (!ctx) {
    throw new Error(
      "useNotifications must be used inside NotificationsProvider",
    );
  }
  return ctx;
}

export function Notifications() {
  const notifications = useNotifications();
  const panelTitle =
    notifications.unreadCount > 0
      ? `Hộp thông báo (${notifications.unreadCount} chưa đọc)`
      : "Hộp thông báo";

  return (
    <Page
      title="Thông báo"
      actions={
        <div className="flex flex-wrap items-center gap-2">
          {notifications.unreadCount > 0 && (
            <span
              data-testid="notifications-unread-badge"
              className="inline-flex items-center rounded-full bg-primary px-2.5 py-0.5 text-xs font-medium text-primary-foreground tabular-nums"
            >
              {notifications.unreadCount} chưa đọc
            </span>
          )}
          <Action
            run={() => api("recurring", "/reminders/check", { method: "POST" })}
            onDone={notifications.reload}
          >
            Kiểm tra nhắc hạn
          </Action>
        </div>
      }
    >
      <Panel title={panelTitle}>
        <ResourceState
          resource={notifications}
          empty={notifications.data?.length === 0}
        />
        {notifications.data?.map((n) => (
          <div
            key={n.id}
            className={
              "motion-item flex flex-wrap items-center justify-between gap-4 border-b p-4 transition-colors duration-200 " +
              (!n.is_read ? "bg-muted/40" : "")
            }
          >
            <div>
              <p
                className={!n.is_read ? "font-medium" : "text-muted-foreground"}
              >
                {n.message}
              </p>
              <p className="mt-1 text-xs text-muted-foreground">
                {n.created_on} · {n.is_read ? "Đã đọc" : "Chưa đọc"}
              </p>
            </div>
            {!n.is_read && (
              <Action
                run={() => notifications.markRead(n.id)}
              >
                Đánh dấu đã đọc
              </Action>
            )}
          </div>
        ))}
      </Panel>
    </Page>
  );
}
