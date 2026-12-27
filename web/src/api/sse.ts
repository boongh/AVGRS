/**
 * Authenticated fetch()-based ReadableStream SSE client for GET /api/v1/events/stream.
 *
 * SECURITY INVARIANT: Always passes `Authorization: Bearer <token>` via HTTP header.
 * NEVER places credentials in URL query strings.
 */

import { apiBaseUrl, IS_BETA } from '../beta';
import type { DomainSsePayload, FrictionSsePayload, SseEvent } from './types';

export type SseConnectionState =
  | 'disconnected'
  | 'connecting'
  | 'connected'
  | 'reconnecting'
  | 'unauthorized';

export interface SseClientOptions {
  baseUrl: string;
  token: string;
  onEvent: (event: SseEvent) => void;
  onStateChange: (state: SseConnectionState, errorMessage?: string) => void;
  onUnauthorized?: () => void;
  checkExpiry?: () => void;
  signal?: AbortSignal;
  minBackoffMs?: number;
  maxBackoffMs?: number;
}

export class AvgrsSseClient {
  private readonly url: string;
  private readonly token: string;
  private readonly onEvent: (event: SseEvent) => void;
  private readonly onStateChange: (state: SseConnectionState, errorMessage?: string) => void;
  private readonly minBackoffMs: number;
  private readonly maxBackoffMs: number;

  private controller: AbortController | null = null;
  private stopped = false;
  private retryTimer: number | null = null;
  private attempt = 0;

  constructor(private readonly options: SseClientOptions) {
    const base = apiBaseUrl(options.baseUrl);
    this.url = `${base}/api/v1/events/stream`;
    this.token = options.token.trim();
    this.onEvent = options.onEvent;
    this.onStateChange = options.onStateChange;
    this.minBackoffMs = options.minBackoffMs ?? 1000;
    this.maxBackoffMs = options.maxBackoffMs ?? 15000;
  }

  start(): void {
    this.stopped = false;
    this.attempt = 0;
    void this.connect();
  }

  stop(): void {
    this.stopped = true;
    if (this.retryTimer !== null) {
      window.clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
    if (this.controller) {
      this.controller.abort();
      this.controller = null;
    }
    this.onStateChange('disconnected');
  }

  private scheduleReconnect(reason?: string): void {
    if (this.stopped) return;
    this.attempt += 1;
    const baseDelay = Math.min(
      this.maxBackoffMs,
      this.minBackoffMs * Math.pow(2, Math.min(this.attempt - 1, 5)),
    );
    const jitter = Math.floor(Math.random() * 250);
    const delayMs = baseDelay + jitter;
    this.onStateChange('reconnecting', reason);
    this.retryTimer = window.setTimeout(() => {
      this.retryTimer = null;
      if (!this.stopped) {
        void this.connect();
      }
    }, delayMs);
  }

  private dispatchFrame(rawEventName: string, rawDataLines: string[]): void {
    if (rawDataLines.length === 0) return;
    const eventName = rawEventName.trim() || 'message';
    const dataText = rawDataLines.join('\n').trim();
    if (!dataText) return;

    try {
      const parsed: unknown = JSON.parse(dataText);
      if (eventName === 'domain' && parsed && typeof parsed === 'object') {
        this.onEvent({ type: 'domain', data: parsed as DomainSsePayload });
      } else if (eventName === 'friction' && parsed && typeof parsed === 'object') {
        this.onEvent({ type: 'friction', data: parsed as FrictionSsePayload });
      }
    } catch {
      // Ignore malformed JSON frames rather than breaking the live stream
    }
  }

  private async connect(): Promise<void> {
    this.options.checkExpiry?.();
    if (this.stopped || this.options.signal?.aborted) return;

    if (this.controller) {
      this.controller.abort();
    }
    const controller = new AbortController();
    this.controller = controller;
    this.onStateChange(this.attempt === 0 ? 'connecting' : 'reconnecting');

    try {
      const headers = new Headers({
        Accept: 'text/event-stream',
        'Cache-Control': 'no-cache',
      });
      if (this.token) {
        headers.set('Authorization', `Bearer ${this.token}`);
      }

      const response = await fetch(this.url, {
        method: 'GET',
        headers,
        ...(IS_BETA ? { cache: 'no-store', redirect: 'error', mode: 'same-origin' } : {}),
        signal: this.options.signal
          ? AbortSignal.any([controller.signal, this.options.signal])
          : controller.signal,
      });

      if (response.status === 401 || response.status === 403) {
        this.onStateChange('unauthorized', `HTTP ${response.status} on live event stream`);
        if (response.status === 401) this.options.onUnauthorized?.();
        return;
      }

      if (!response.ok || !response.body) {
        this.scheduleReconnect(`Stream HTTP ${response.status}`);
        return;
      }

      this.attempt = 0;
      this.onStateChange('connected');

      const reader = response.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '';
      let currentEvent = '';
      let currentData: string[] = [];

      while (!this.stopped && !this.options.signal?.aborted) {
        const { done, value } = await reader.read();
        this.options.checkExpiry?.();
        if (done || this.options.signal?.aborted) {
          break;
        }
        buffer += decoder.decode(value, { stream: true });

        // Normalize CRLF -> LF and process complete lines
        const lines = buffer.replace(/\r\n/g, '\n').split('\n');
        buffer = lines.pop() ?? '';

        for (const line of lines) {
          if (line === '') {
            // Blank line terminates an SSE frame
            this.dispatchFrame(currentEvent, currentData);
            currentEvent = '';
            currentData = [];
            continue;
          }
          if (line.startsWith(':')) {
            // Keepalive comment
            continue;
          }
          const colonIdx = line.indexOf(':');
          const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
          const rawVal = colonIdx === -1 ? '' : line.slice(colonIdx + 1);
          const val = rawVal.startsWith(' ') ? rawVal.slice(1) : rawVal;

          if (field === 'event') {
            currentEvent = val;
          } else if (field === 'data') {
            currentData.push(val);
          }
        }
      }

      if (!this.stopped && !this.options.signal?.aborted) {
        this.scheduleReconnect('Event stream closed by server');
      }
    } catch (err) {
      if (this.stopped || (err instanceof DOMException && err.name === 'AbortError')) {
        return;
      }
      const message = err instanceof Error ? err.message : 'Stream connection failed';
      this.scheduleReconnect(message);
    }
  }
}
