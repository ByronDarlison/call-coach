// The classic script in index.html supplies these bindings before actions.js runs.
// API response bodies are dynamic JSON, as in the inline script.
interface CallPageState {
  state: string;
  file: string | null;
  running: boolean;
  call_id: string | null;
  actions?: {
    prepared?: any;
    current?: any;
    hint?: string | null;
    participant_hint?: string | null;
    compiled?: boolean;
  };
}

declare let state: CallPageState | null;
declare function $(id: "client-choice"): HTMLSelectElement;
declare function $(id: "call-participant"): HTMLInputElement;
declare function $(
  id: "make-preview" | "add-review-action" | "approve-filing",
): HTMLButtonElement;
declare function $(
  id: "carry" | "incomplete-actions" | "exact-file-changes",
): HTMLDetailsElement;
declare function $(id: string): HTMLElement;
declare function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  cls?: string,
  text?: string | number | null,
): HTMLElementTagNameMap[K];
declare function post(
  path: string,
  body?: object,
): Promise<{ ok: boolean; error?: string; result?: any }>;
declare function renderHeader(s: CallPageState): void;
interface Window {
  renderCallActions: (s: CallPageState) => void;
}
