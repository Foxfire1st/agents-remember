// Vitest setup (jsdom environment). Shared test bootstrap: stub the browser APIs jsdom omits so
// component-render tests (React Aria widgets, the honest-motion gate) don't crash on missing
// globals. Per-test code may still override these (e.g. useShouldAnimate.test stubs matchMedia).
import { afterEach } from "vitest";
import { configure } from "@testing-library/react";
import { detachInFlightReads } from "../data/abortableRead";

// Node >=25 defines `localStorage`/`sessionStorage` on globalThis as accessors that return
// undefined unless `--localstorage-file` is set. Vitest's jsdom environment copies a window
// property onto the test global only when the name is absent there, so on Node 26 the DOM
// storages never arrive and `window.localStorage` is undefined even though jsdom provides it.
// Re-install jsdom's own Storage objects before any test module imports them.
type JsdomHost = { jsdom?: { window: Window } };
const jsdomWindow = (globalThis as unknown as JsdomHost).jsdom?.window;
if (jsdomWindow) {
  for (const name of ["localStorage", "sessionStorage"] as const) {
    Object.defineProperty(globalThis, name, {
      value: jsdomWindow[name],
      configurable: true,
      writable: true,
    });
  }
}

configure({ asyncUtilTimeout: 20_000 });

// jsdom omits object URLs. Vitest's compat shim for them reads a private Blob field that jsdom 31
// renamed, so createObjectURL throws for a jsdom Blob; the tray's thumbnail needs only a stable URL.
let objectUrlCount = 0;
URL.createObjectURL = () => `blob:jsdom/${(objectUrlCount += 1)}`;
URL.revokeObjectURL = () => {};

// Identical reads in flight are shared process-wide (data/abortableRead.ts `sharedRead`). A test's
// unsettled stub must never be joined by the next test's read of the same URL.
afterEach(() => detachInFlightReads());

// The setup-level unhandled-error trap (L8-R10): a green suite must never hide a live exception.
// Errors reported through the window, unhandled promise rejections, and console.error are all
// recorded and fail the owning test via afterEach — the canvas "Not implemented" crash that used
// to pass 1,500+ tests is caught here.
const unhandledErrors: unknown[] = [];
const recordUnhandled = (error: unknown) => {
  unhandledErrors.push(error);
};
process.on("unhandledRejection", recordUnhandled);
window.addEventListener("error", (event) =>
  recordUnhandled(event.error ?? event.message),
);
window.addEventListener("unhandledrejection", (event) =>
  recordUnhandled(event.reason),
);
const originalConsoleError = console.error;
console.error = (...args: unknown[]) => {
  // React's development-only act()/suspense warnings reach console.error but are not
  // application errors; failing on them would force test rewrites. Every other console.error
  // (jsdom's "Not implemented" canvas crash, real app errors) fails the owning test.
  const first = args[0];
  const isReactDevWarning =
    typeof first === "string" &&
    (first.startsWith("An update to %s inside a test was not wrapped in act") ||
      first.startsWith(
        "A component suspended while responding to synchronous input",
      ));
  if (!isReactDevWarning) recordUnhandled(first);
  originalConsoleError(...args);
};

afterEach(() => {
  const pending = unhandledErrors.splice(0);
  if (pending.length === 0) return;
  const detail = pending
    .map((error) =>
      error instanceof Error ? `${error.name}: ${error.message}` : String(error),
    )
    .join("\n");
  throw new Error(`Unhandled error(s) during test:\n${detail}`);
});

// jsdom implements getContext as a throwing "not implemented" stub; the Topology canvas mounts
// in passive effects, so the throw used to print and still pass. Give the test environment an
// inert 2d context (the canvas npm package is not a runtime dependency): every method is a
// no-op and properties are settable, exactly like the SVG/media stubs above.
if (typeof HTMLCanvasElement !== "undefined") {
  const inertContext = new Proxy(
    {},
    {
      get: () => () => {},
      set: () => true,
    },
  );
  const stubGetContext = (() =>
    inertContext) as unknown as typeof HTMLCanvasElement.prototype.getContext;
  HTMLCanvasElement.prototype.getContext = stubGetContext;
}

if (typeof window !== "undefined" && typeof window.matchMedia !== "function") {
  window.matchMedia = ((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia;
}

if (typeof globalThis.ResizeObserver === "undefined") {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof globalThis.ResizeObserver;
}

// jsdom omits scrollIntoView; the readers and the reviewer call it on the element they bring
// into view. Inert stub — tests assert selection state, never scroll geometry.
if (typeof Element !== "undefined" && typeof Element.prototype.scrollIntoView !== "function") {
  Element.prototype.scrollIntoView = () => {};
}

// jsdom 25 omits CSS.escape; React Aria calls it when building attribute selectors for
// meta-tag and collection lookups. Follow the CSSOM identifier serialization rules so
// leading digits, hyphen-followed-by-digit, standalone hyphen, and control characters
// produce valid CSS selectors.
if (typeof globalThis.CSS === "undefined" || typeof globalThis.CSS.escape !== "function") {
  const escapeCssIdent = (value: string): string => {
    const str = String(value);
    const { length } = str;
    let result = "";
    const firstCodeUnit = length > 0 ? str.charCodeAt(0) : -1;
    for (let index = 0; index < length; index += 1) {
      const codeUnit = str.charCodeAt(index);
      if (codeUnit === 0x0000) {
        result += "\uFFFD";
        continue;
      }
      const isControl = (codeUnit >= 0x0001 && codeUnit <= 0x001f) || codeUnit === 0x007f;
      const isDigit = codeUnit >= 0x0030 && codeUnit <= 0x0039;
      if (
        isControl ||
        (index === 0 && isDigit) ||
        (index === 1 && isDigit && firstCodeUnit === 0x002d)
      ) {
        result += `\\${codeUnit.toString(16)} `;
        continue;
      }
      if (index === 0 && length === 1 && codeUnit === 0x002d) {
        result += "\\-";
        continue;
      }
      const isAsciiAlpha =
        (codeUnit >= 0x0041 && codeUnit <= 0x005a) || (codeUnit >= 0x0061 && codeUnit <= 0x007a);
      if (codeUnit >= 0x0080 || codeUnit === 0x002d || codeUnit === 0x005f || isDigit || isAsciiAlpha) {
        result += str.charAt(index);
        continue;
      }
      result += `\\${str.charAt(index)}`;
    }
    return result;
  };
  globalThis.CSS = {
    ...(globalThis.CSS ?? {}),
    escape: escapeCssIdent,
  } as typeof CSS;
}

// SVG geometry APIs jsdom omits or stubs-to-throw — GSAP's DrawSVG / MotionPath (engine-room timeline)
// call getBBox / getTotalLength / getPointAtLength when the effects-on path builds the GSAP context (the
// EnclosureProcessMap GSAP-gate test). Assign inert stubs across the SVG prototype chain so the plugins
// construct without throwing; the values are never asserted (the tests check the gate, not tween geometry).
for (const ctor of [
  globalThis.SVGElement,
  (globalThis as { SVGGraphicsElement?: typeof SVGElement }).SVGGraphicsElement,
  (globalThis as { SVGGeometryElement?: typeof SVGElement }).SVGGeometryElement,
]) {
  const proto = ctor?.prototype as unknown as Record<string, unknown> | undefined;
  if (!proto) continue;
  proto.getBBox = () => ({ x: 0, y: 0, width: 100, height: 100 });
  proto.getTotalLength = () => 100;
  proto.getPointAtLength = () => ({ x: 0, y: 0 });
}

// CodeMirror measures positions via Range.getClientRects(); jsdom's Range omits it. An empty rect
// list is the honest jsdom answer (no layout), and CodeMirror treats it as "no measurable position".
if (typeof Range !== "undefined" && typeof Range.prototype.getClientRects !== "function") {
  Range.prototype.getClientRects = (() => []) as unknown as typeof Range.prototype.getClientRects;
  Range.prototype.getBoundingClientRect = (() => ({
    x: 0,
    y: 0,
    width: 0,
    height: 0,
    top: 0,
    right: 0,
    bottom: 0,
    left: 0,
  })) as unknown as typeof Range.prototype.getBoundingClientRect;
}

// jsdom's media elements don't implement playback (play()/pause() log "not implemented" and play()
// returns undefined); the hidden-layer visibility gates (to save CPU) drive both on backdrop
// videos. Inert stubs — tests assert the CALLS, never real playback state. play() resolves like a
// real browser so `play()?.catch(...)` chains behave.
if (typeof HTMLMediaElement !== "undefined") {
  HTMLMediaElement.prototype.play = function play() {
    return Promise.resolve();
  };
  HTMLMediaElement.prototype.pause = function pause() {};
}

export {};
