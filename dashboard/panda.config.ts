import { defineConfig } from "@pandacss/dev";

export default defineConfig({
  // Panda 2 stopped resolving the default preset list at config load: a config that names no
  // presets gets the compiler's built-in utilities but none of the preset conditions or tokens,
  // and every `_hover` / `_focusVisible` block is dropped with an `unknown_condition` warning.
  // Naming the two defaults restores the v1 condition and token set.
  presets: ["@pandacss/preset-base", "@pandacss/preset-panda"],

  // We keep our own reset during the migration; revisit adopting Panda's preflight once the
  // base/effects layers settle.
  preflight: false,

  jsxFramework: "react",
  include: ["./src/**/*.{ts,tsx}"],
  // Tests and their fixtures hold data objects that look like style objects — a change-set
  // fixture's `{ content: PY_BEFORE }` became a `content_…` utility whose value is not valid CSS.
  // Panda 2 resolves cross-file constants, so v1's silent skip became a stylesheet PostCSS refuses.
  // No production style lives in a test file; keep extraction to the app source.
  exclude: ["./src/**/*.{test,spec}.{ts,tsx}", "./src/test/**"],

  // Generated runtime output. At the dashboard root → gitignored AND outside the
  // `dashboard/src/**` memory scope, so it never needs onboarding.
  outdir: "styled-system",

  // React Aria emits `data-hovered` / `data-focused`; Panda's defaults target `data-hover` /
  // `data-focus`. Reconcile so `_hover` / `_focus` also match React Aria components.
  // (`_selected` / `_pressed` / `_focusVisible` / `_disabled` already match RA out of the box.)
  conditions: {
    extend: {
      hover: "&:is(:hover, [data-hovered])",
      focus: "&:is(:focus, [data-focused])",
    },
  },

  theme: {
    extend: {
      tokens: {
        // The podracer OKLCH palette, ported from styles/tokens.css :root (note 08).
        colors: {
          bg: { value: "oklch(0.16 0.02 250)" },
          bgPanel: { value: "oklch(0.2 0.02 250)" },
          ink: { value: "oklch(0.92 0.03 90)" },
          grid: { value: "oklch(0.3 0.02 250)" },
          muted: { value: "oklch(0.7 0.02 250)" }, // muted control text (idle mode buttons)
          amber: { value: "oklch(0.82 0.16 75)" }, // nominal wireframe
          cyan: { value: "oklch(0.85 0.13 200)" }, // progress / running
          alarm: { value: "oklch(0.67 0.22 25)" }, // AA status text + whole-silhouette alarm
          mint: { value: "oklch(0.88 0.16 165)" }, // fresh-online / live
          dormant: { value: "oklch(0.67 0.06 25)" }, // AA status text + skeletal red dormant
          // The two tier colours (L14): gold = orchestration seat, purple = management. The task
          // page's form badge, the session rail's role tags and the change badges wear them; the
          // rows of the tasks column carry no rank mark (MIK-R144).
          gold: { value: "oklch(0.87 0.15 95)" }, // orchestration tier (a sprint)
          purple: { value: "oklch(0.76 0.14 305)" }, // management tier (a master)
        },
        fonts: {
          mono: { value: 'ui-monospace, "JetBrains Mono", "SFMono-Regular", Menlo, monospace' },
        },
      },
    },
  },
});
