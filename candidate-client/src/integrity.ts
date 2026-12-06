// Integrity monitoring, only after the candidate opts in. It records coarse
// browser events — tab switches, focus loss, paste *sizes* (never the pasted
// text), extra displays, leaving full screen. No camera, screen capture,
// keystrokes or clipboard contents are collected.

import { sendIntegrityEvents, type CandidateSession } from "./candidate-api";

type Event = Record<string, unknown> & { kind: string };

export class IntegrityMonitor {
  private queue: Event[] = [];
  private hiddenAt: number | null = null;
  private flushTimer: number | undefined;
  private readonly listeners: [EventTarget, string, EventListener][] = [];

  private readonly session: CandidateSession;

  constructor(session: CandidateSession) {
    this.session = session;
  }

  start(): void {
    this.on(document, "visibilitychange", () => {
      const now = Date.now();
      if (document.visibilityState === "hidden") {
        this.hiddenAt = now;
        this.push({ kind: "tab_hidden", at: now });
      } else if (this.hiddenAt !== null) {
        this.push({ kind: "tab_visible", at: now, duration_ms: now - this.hiddenAt });
        this.hiddenAt = null;
      }
    });
    this.on(window, "blur", () => this.push({ kind: "window_blur", at: Date.now() }));
    this.on(window, "focus", () => this.push({ kind: "window_focus", at: Date.now() }));
    this.on(document, "paste", (event) => {
      const target = event.target as HTMLElement | null;
      const text = (event as ClipboardEvent).clipboardData?.getData("text") ?? "";
      const kind = target?.dataset?.integrity === "code" ? "code_paste" : "paste";
      this.push({ kind, at: Date.now(), chars: text.length });
    });
    this.on(document, "copy", () => this.push({ kind: "copy", at: Date.now() }));
    this.on(document, "fullscreenchange", () => {
      if (!document.fullscreenElement) this.push({ kind: "fullscreen_exit", at: Date.now() });
    });
    this.on(window, "pagehide", () => void this.flush());
    const extended = (window.screen as Screen & { isExtended?: boolean }).isExtended;
    if (extended) this.push({ kind: "multiple_displays", at: Date.now(), count: 2 });
    this.flushTimer = window.setInterval(() => void this.flush(), 5000);
  }

  stop(): void {
    for (const [target, type, listener] of this.listeners) {
      target.removeEventListener(type, listener);
    }
    this.listeners.length = 0;
    if (this.flushTimer) window.clearInterval(this.flushTimer);
    void this.flush();
  }

  private on(target: EventTarget, type: string, listener: EventListener): void {
    target.addEventListener(type, listener);
    this.listeners.push([target, type, listener]);
  }

  private push(event: Event): void {
    this.queue.push(event);
    if (this.queue.length >= 50) void this.flush();
  }

  private async flush(): Promise<void> {
    const batch = this.queue.splice(0, 50);
    try {
      await sendIntegrityEvents(this.session, batch);
    } catch {
      // Monitoring must never interrupt the interview.
    }
  }
}
