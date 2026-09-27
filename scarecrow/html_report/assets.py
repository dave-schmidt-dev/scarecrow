"""Static report assets: the client-side JS behavior script and the screen/print CSS."""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Template
# ---------------------------------------------------------------------------


_REPORT_JS = """
(() => {
  const minutes = document.querySelector('.minutes');
  if (!minutes) return;
  const chips = document.querySelectorAll('.chip[data-speaker]');
  const clearBtn = document.querySelector('.chip[data-clear]');
  let active = null;

  function apply() {
    document.querySelectorAll('.line[data-speaker]').forEach(line => {
      line.hidden = active && line.dataset.speaker !== active;
    });
    document.querySelectorAll('.minute').forEach(m => {
      let speakers = [];
      try {
        speakers = m.dataset.speakers ? JSON.parse(m.dataset.speakers) : [];
      } catch (e) {
        speakers = [];
      }
      // Show a minute if no filter, or it contains the speaker, or it has
      // non-transcript content (notes/events) that should remain visible.
      const hasSpeaker = !active || speakers.includes(active);
      const hasNonTranscript = m.querySelectorAll('.body .line:not([data-speaker])').length > 0;
      m.hidden = !(hasSpeaker || hasNonTranscript);
    });
    chips.forEach(c => c.classList.toggle('active', c.dataset.speaker === active));
    if (clearBtn) clearBtn.hidden = !active;
  }

  chips.forEach(c => {
    c.addEventListener('click', () => {
      active = active === c.dataset.speaker ? null : c.dataset.speaker;
      apply();
    });
  });
  if (clearBtn) {
    clearBtn.addEventListener('click', () => { active = null; apply(); });
    clearBtn.hidden = true;
  }

  // Expand all / Collapse all toggle for the minute sections.
  const toggleBtn = document.querySelector('[data-toggle-minutes]');
  if (toggleBtn) {
    let allOpen = false;
    toggleBtn.addEventListener('click', () => {
      allOpen = !allOpen;
      document.querySelectorAll('.minute').forEach(d => { d.open = allOpen; });
      toggleBtn.textContent = allOpen ? 'Collapse all' : 'Expand all';
    });
  }

  // Brief highlight when scrolling to a cross-linked task/source via hash.
  function flashTarget() {
    const id = location.hash.slice(1);
    if (!id) return;
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.add('flash');
    setTimeout(() => el.classList.remove('flash'), 1600);
    // If the target lives inside a collapsed <details>, open it first.
    const det = el.closest('details');
    if (det && !det.open) det.open = true;
  }
  window.addEventListener('hashchange', flashTarget);
  // Slight delay so the layout settles before initial flash.
  if (location.hash) setTimeout(flashTarget, 50);
})();
""".strip()


_CSS = """
:root {
  color-scheme: dark;
  --bg: #0f1419; --bg2: #161c24; --bg3: #1a212b;
  --fg: #f0f3f7; --muted: #8b96a5; --rule: #1f2731;
  --card: #161c24; --accent: #ff6b9d; --accent2: #ffd166; --accent3: #38bdf8;
  --task-bg: #2a1822; --note-bg: #1a2b1a; --context-bg: #1f1a2b;
  --flash: #ff6b9d44;
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
html, body { margin: 0; background: var(--bg); color: var(--fg);
  font: 15px/1.6 -apple-system, BlinkMacSystemFont, "Inter", system-ui, sans-serif; }

/* ---------- Layout ----------------------------------------------------- */
.page {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 320px;
  grid-template-areas:
    "header  header"
    "summary tasks"
    "minutes tasks"
    "data    data"
    "footer  footer";
  max-width: 1200px;
  margin: 0 auto;
  padding: 0 24px 64px;
  gap: 28px 32px;
}
.session-header { grid-area: header; }
.summary { grid-area: summary; }
.minutes { grid-area: minutes; }
.tasks-frame { grid-area: tasks; }
.data    { grid-area: data; }
footer   { grid-area: footer; }

@media (max-width: 880px) {
  .page {
    grid-template-columns: 1fr;
    grid-template-areas: "header" "tasks" "summary" "minutes" "data" "footer";
  }
}

/* ---------- Sticky header --------------------------------------------- */
.session-header {
  position: sticky;
  top: 0;
  z-index: 10;
  margin: 0 -24px 0;
  padding: 16px 24px 14px;
  background: rgba(15, 20, 25, 0.85);
  backdrop-filter: saturate(180%) blur(14px);
  -webkit-backdrop-filter: saturate(180%) blur(14px);
  border-bottom: 1px solid var(--rule);
}
h1 { font-size: 22px; margin: 0; font-weight: 700; letter-spacing: -0.015em; line-height: 1.2; }
.session-header .meta { font-size: 13px; margin: 2px 0 0; }
.session-header h3 { margin: 10px 0 6px; }
.filter-hint { color: var(--muted); font-weight: 400; text-transform: none; letter-spacing: 0; font-size: 11px; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 0; align-items: center; }

/* Participant chips are buttons — clickable filter */
.chip { background: var(--card); color: var(--fg); padding: 4px 12px; border-radius: 999px;
  font-size: 12px; border: 1px solid var(--rule); cursor: pointer; font-family: inherit;
  transition: background 120ms, border-color 120ms, color 120ms; }
.chip:hover { background: var(--bg3); border-color: var(--accent); }
.chip.active { background: var(--accent); color: #fff; border-color: var(--accent); }
.chip-clear { color: var(--muted); border-style: dashed; }
.chip-clear:hover { color: var(--accent); border-color: var(--accent); }

/* ---------- Headings + body ------------------------------------------- */
h2 { font-size: 13px; margin: 0 0 14px; padding: 0; border: none; color: var(--accent);
  text-transform: uppercase; letter-spacing: 0.12em; font-weight: 700; }
h3 { font-size: 11px; margin: 16px 0 8px; color: var(--muted); font-weight: 700;
  text-transform: uppercase; letter-spacing: 0.08em; }
p { margin: 0 0 12px; }
.summary p { font-size: 16px; line-height: 1.65; }
code { background: var(--card); padding: 1px 6px; border-radius: 3px; color: var(--accent2); font-size: 0.9em; }
.meta { color: var(--muted); font-size: 13px; }

.summary, .minutes { padding-top: 8px; }

/* ---------- Key points: numbered badge -------------------------------- */
.summary ul { padding: 0; margin: 6px 0 0; list-style: none; counter-reset: kp; }
.summary ul li { counter-increment: kp; padding: 10px 0 10px 38px;
  position: relative; border-bottom: 1px solid var(--rule); font-size: 14.5px; line-height: 1.5; }
.summary ul li:last-child { border-bottom: none; }
.summary ul li::before { content: counter(kp); position: absolute; left: 0; top: 10px;
  width: 26px; height: 26px; background: var(--accent); color: #fff; border-radius: 50%;
  display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 12px; }

/* ---------- Minute by minute (timeline rail) -------------------------- */
.section-head { display: flex; align-items: baseline; justify-content: space-between;
  margin-bottom: 14px; gap: 12px; }
.section-head h2 { margin: 0; }
.toggle-all { background: transparent; border: 1px solid var(--rule); color: var(--muted);
  padding: 4px 10px; border-radius: 4px; font-size: 11px; cursor: pointer; font-family: inherit;
  text-transform: uppercase; letter-spacing: 0.06em; font-weight: 700;
  transition: border-color 120ms, color 120ms; }
.toggle-all:hover { color: var(--accent); border-color: var(--accent); }
.minutes h2::before { content: "⏱  "; color: var(--accent); }
.minute { border: none; border-left: 2px solid var(--rule); border-radius: 0; margin: 0;
  background: transparent; padding-left: 0; }
.minute > summary { padding: 10px 12px 10px 24px; cursor: pointer; font-weight: 600; font-size: 14px;
  list-style: none; position: relative; }
.minute > summary::-webkit-details-marker { display: none; }
.minute > summary::before { content: ""; position: absolute; left: -7px; top: 14px;
  width: 12px; height: 12px; border-radius: 50%; background: var(--bg); border: 2px solid var(--muted);
  transition: background 120ms, border-color 120ms; }
.minute[open] > summary::before { background: var(--accent); border-color: var(--accent); }
.minute .timecode { color: var(--accent); font-weight: 600; margin-right: 10px;
  font-variant-numeric: tabular-nums; font-size: 13px; }
.minute .preview { color: var(--muted); font-weight: 400; font-style: italic; }
.minute .body { padding: 4px 12px 14px 24px; }
.line { display: flex; gap: 12px; padding: 5px 0; align-items: baseline; transition: background 200ms; }
.line .ts { color: var(--muted); font-variant-numeric: tabular-nums; font-size: 11px;
  min-width: 48px; font-family: "SF Mono", Menlo, monospace; }
.line .speaker { font-weight: 700; min-width: 100px; color: var(--accent); font-size: 12px;
  text-transform: uppercase; letter-spacing: 0.04em; }
.line .text { flex: 1; }
.line.note .text { background: var(--note-bg); padding: 5px 10px; border-radius: 4px; }
.line.task .text { background: var(--task-bg); padding: 5px 10px; border-radius: 4px;
  border-left: 3px solid var(--accent2); }
.line.task .speaker { color: var(--accent2); }
.line.context .text { background: var(--context-bg); padding: 5px 10px; border-radius: 4px; font-style: italic; }
.line.context .speaker { color: var(--accent3); }
.line.event .text { color: var(--muted); font-style: italic; }
.line.divider .text { color: var(--rule); }

/* "→ #N" badge on a TASK line, linking to sidebar entry */
.task-link { color: var(--accent3); text-decoration: none; margin-left: 8px;
  font-size: 11px; font-weight: 600; padding: 1px 6px; border-radius: 3px;
  background: rgba(56, 189, 248, 0.12); }
.task-link:hover { background: var(--accent3); color: #0a0f15; }

/* Standalone TASK callout — sits BETWEEN minute rows on the timeline rail,
   amber-accented to visually distinguish from gray minute markers.        */
.task-callout {
  display: flex; gap: 12px; align-items: baseline;
  padding: 10px 14px 10px 24px;
  margin: 4px 0;
  border-left: 2px solid var(--accent2);
  background: var(--task-bg);
  border-radius: 0 6px 6px 0;
  position: relative;
}
.task-callout::before {
  content: "";
  position: absolute;
  left: -7px; top: 14px;
  width: 12px; height: 12px;
  border-radius: 50%;
  background: var(--accent2);
  border: 2px solid var(--accent2);
  box-shadow: 0 0 0 3px var(--bg);
}
.task-callout .ts { color: var(--muted); font-variant-numeric: tabular-nums;
  font-size: 11px; min-width: 48px; font-family: "SF Mono", Menlo, monospace; }
.task-callout .marker { color: var(--accent2); font-weight: 700; font-size: 11px;
  text-transform: uppercase; letter-spacing: 0.1em; min-width: 60px; }
.task-callout .text { flex: 1; color: var(--fg); font-weight: 500; }

/* Zero-content TASK flag — muted outline style, distinct from amber callouts. */
.task-flag-callout {
  display: flex; gap: 12px; align-items: baseline;
  padding: 8px 14px 8px 24px;
  margin: 4px 0;
  border-left: 2px dashed var(--muted);
  background: transparent;
  border-radius: 0 6px 6px 0;
  position: relative;
}
.task-flag-callout::before {
  content: "";
  position: absolute;
  left: -7px; top: 12px;
  width: 12px; height: 12px;
  border-radius: 50%;
  background: var(--bg);
  border: 2px dashed var(--muted);
  box-shadow: 0 0 0 3px var(--bg);
}
.task-flag-callout .ts { color: var(--muted); font-variant-numeric: tabular-nums;
  font-size: 11px; min-width: 48px; font-family: "SF Mono", Menlo, monospace; }
.task-flag-callout .marker { color: var(--muted); font-weight: 700; font-size: 11px;
  text-transform: uppercase; letter-spacing: 0.1em; min-width: 60px; }
.task-flag-callout .text { flex: 1; color: var(--muted); font-style: italic; font-size: 13px; }

/* Closing "Outcomes from this call" group — unanchored sidebar items.    */
.outcomes-header { margin: 28px 0 8px; padding-left: 24px; border-left: 2px solid var(--rule); }
.outcomes-header h3 { margin: 0 0 4px; color: var(--accent2); }
.outcomes-header .meta { font-size: 12px; }
.task-callout.outcome { border-left-color: var(--accent2); opacity: 0.95; }
.task-callout.outcome::before { background: var(--bg); border-color: var(--accent2); }
.task-callout.outcome .ts { color: var(--muted); font-style: italic; }
.task-callout.outcome .marker { color: var(--accent2); }

/* ---------- Tasks sidebar (sticky inside frame, releases at minutes-row end) */
.tasks { background: var(--bg2); border-radius: 8px; padding: 16px 18px;
  position: sticky; top: 116px; max-height: calc(100vh - 140px); overflow-y: auto; }
.tasklist { padding: 0; list-style: none; margin: 0; }
.tasklist li { display: grid; grid-template-columns: 28px 18px 1fr auto;
  gap: 8px; align-items: start; padding: 10px 0; border-bottom: 1px solid var(--rule);
  font-size: 13px; line-height: 1.45; }
.tasklist li:last-child { border-bottom: none; }
.tasklist li .num { color: var(--accent); font-weight: 700; font-size: 12px; padding-top: 1px; }
.tasklist input[type=checkbox] { margin: 4px 0 0; accent-color: var(--accent); }
.tasklist input[type=checkbox]:checked ~ .task-text { color: var(--muted); text-decoration: line-through; }
.tasklist .task-text { min-width: 0; word-wrap: break-word; }
.tasklist .from-transcript { background: var(--task-bg); padding: 1px 6px; border-radius: 3px;
  font-size: 10px; color: var(--accent2); white-space: nowrap; align-self: center; }
.tasklist .task-link { font-size: 11px; }

/* ---------- Data band (full-width) ------------------------------------ */
.data { background: var(--bg2); border-radius: 8px; padding: 18px 22px; }
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 12px 24px; margin: 0; }
.stats dt { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; }
.stats dd { margin: 2px 0 0; font-size: 14px; font-weight: 500; font-variant-numeric: tabular-nums; }

/* ---------- :target flash for cross-link jumps ------------------------ */
.flash { animation: flash 1.6s ease-out; }
@keyframes flash {
  0%   { background: var(--flash); box-shadow: 0 0 0 4px var(--flash); }
  100% { background: transparent; box-shadow: none; }
}

footer { margin-top: 8px; padding-top: 14px; border-top: 1px solid var(--rule);
  color: var(--muted); font-size: 12px; }
""".strip()


# ---------------------------------------------------------------------------
# Print-mode CSS additions (appended after _CSS when print_mode=True)
# ---------------------------------------------------------------------------

_CSS_PRINT = """
/* Force dark background colors to survive printing. */
* { print-color-adjust: exact; -webkit-print-color-adjust: exact; }

@page {
  margin: 18mm 15mm;
  background: var(--bg);
}

html, body { background: var(--bg); }

/* Break avoidance — keep callouts together across pages. */
.task-callout, .task-flag-callout, .task-callout.outcome,
.outcomes-header, .tasklist li { break-inside: avoid; page-break-inside: avoid; }

/* ---- Linearise the two-column grid into a single flow column ---- */
.page {
  display: block;
  max-width: none;
  padding: 0;
  gap: 0;
}

/* De-sticky the header so it prints in place and doesn't repeat. */
.session-header {
  position: static;
  margin: 0 0 20px;
  backdrop-filter: none;
  -webkit-backdrop-filter: none;
}

/* Tasks sidebar: make it full-width and static, positioned after key points. */
.tasks-frame { display: block; width: 100%; margin: 0 0 24px; }
.tasks { position: static; max-height: none; overflow: visible; }

/* Spacing between the major sections. The print PDF has a full-bleed dark
   content block, so prose sections need their own inset instead of relying on
   the screen layout's outer page padding. */
.summary, .minutes {
  padding: 20px 28px;
  margin: 0 0 24px;
  box-sizing: border-box;
}
.data { margin: 24px 0 0; }

/* Flagged moments — digest section replacing the full timeline. */
.flagged h2::before { content: "⚑  "; color: var(--accent2); }

/* WeasyPrint renders dark fills crisply; give text inside filled pills/callouts
   a little more breathing room so letters don't sit tight against color blocks. */
.chip, code, .task-link, .tasklist .from-transcript {
  padding-top: 3px;
  padding-bottom: 3px;
}
.line.note .text, .line.task .text, .line.context .text {
  padding: 6px 12px;
}
.task-callout, .task-flag-callout {
  padding-top: 12px;
  padding-right: 16px;
  padding-bottom: 12px;
}
.task-callout .text, .task-flag-callout .text {
  padding: 2px 0;
}

/* Hide interactive-only chrome that is meaningless on paper. */
.toggle-all { display: none; }
.chip-clear { display: none; }
.filter-hint { display: none; }
""".strip()
