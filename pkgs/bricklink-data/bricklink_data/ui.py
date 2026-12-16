"""Oberfläche: Seitenrahmen, Werkzeugseiten, Übersicht und System als serverseitiges HTML mit
Inline-SVG; Werkzeugseiten laden ihre Daten per fetch von /api/tools/<name>. Keine Fremd-Skripte:
die Seite liegt hinter dem Kanidm-Proxy im Mesh und soll ohne CDN funktionieren. Text kommt nur
per textContent ins DOM. Diagrammregeln (Palette, Marken, Tooltips): Dataviz-Methode,
Designsprache „Messblatt“: kühle Graphit-Neutrals, Haarlinien, eine Akzentfarbe (Petrol); Serie 1
Petrol, Serie 2 Ocker; Status-Farben nur mit Symbol + Text, Zuordnungs-Sicherheit als Signalbalken.
"""

from __future__ import annotations

import html
import json
import time
from typing import Any

CSS = """
/* bricklink-data · "Messblatt" — Graphit-Neutrals, Haarlinien, eine Petrol-Akzentfarbe.
   Tokens zuerst, dann Komponenten. Keine externen Ressourcen. */

/* ── Tokens: hell ─────────────────────────────────────────────────────────── */
:root{color-scheme:light;
--sans:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans","Helvetica Neue",Arial,sans-serif;
--mono:ui-monospace,"SF Mono","Cascadia Mono","Roboto Mono",Menlo,Consolas,monospace;
--fs-xs:12px;--fs-s:13px;--fs-m:14px;--fs-l:16px;--fs-xl:22px;--fs-2xl:26px;--fs-hero:40px;
--sp-1:4px;--sp-2:8px;--sp-3:12px;--sp-4:16px;--sp-5:24px;--sp-6:32px;
--r-s:4px;--r-m:6px;--r-l:8px;
--plane:#eef2f2;--surface:#ffffff;--raised:#f4f7f7;--sunk:#e5ebec;
--ink:#111a1c;--ink-2:#4d5c60;--hair:#e1e7e8;--axis:#b4c0c2;--border:rgba(17,40,45,.13);--field:#7d8c90;
--accent:#006e7e;--accent-ink:#005866;--accent-hover:#005866;--on-accent:#ffffff;
--wash:rgba(0,136,160,.10);--wash-2:rgba(0,136,160,.18);--track:#c4e3e8;
--s1:#0088a0;--s2:#b8860b;--q1:#005866;--q2:#0088a0;--q3:#6bb8c5;
--good:#1e8f3e;--good-ink:#16702f;--warning:#e3a008;--critical:#cf2f3a;--crit-ink:#b3232d;
--sh-1:0 1px 2px rgba(16,40,45,.05);--sh-pop:0 8px 28px rgba(16,40,45,.16)}

/* ── Tokens: dunkel (OS-Einstellung + expliziter Schalter) ─────────────────── */
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])){color-scheme:dark;
--plane:#0c1112;--surface:#141a1c;--raised:#1a2224;--sunk:#0f1516;
--ink:#e3eaeb;--ink-2:#9aabaf;--hair:#242e31;--axis:#3a484c;--border:rgba(190,230,236,.12);--field:#5f7176;
--accent:#3fbfd0;--accent-ink:#6fd3e0;--accent-hover:#6fd3e0;--on-accent:#04232a;
--wash:rgba(34,169,189,.13);--wash-2:rgba(34,169,189,.24);--track:#12505b;
--s1:#22a9bd;--s2:#c08f20;--q1:#8fe0ea;--q2:#22a9bd;--q3:#17616d;
--good:#3fbf5f;--good-ink:#5fd17a;--warning:#f0b429;--critical:#f0646c;--crit-ink:#ff8a90;
--sh-1:0 1px 2px rgba(0,0,0,.3);--sh-pop:0 10px 32px rgba(0,0,0,.5)}}
:root[data-theme="dark"]{color-scheme:dark;
--plane:#0c1112;--surface:#141a1c;--raised:#1a2224;--sunk:#0f1516;
--ink:#e3eaeb;--ink-2:#9aabaf;--hair:#242e31;--axis:#3a484c;--border:rgba(190,230,236,.12);--field:#5f7176;
--accent:#3fbfd0;--accent-ink:#6fd3e0;--accent-hover:#6fd3e0;--on-accent:#04232a;
--wash:rgba(34,169,189,.13);--wash-2:rgba(34,169,189,.24);--track:#12505b;
--s1:#22a9bd;--s2:#c08f20;--q1:#8fe0ea;--q2:#22a9bd;--q3:#17616d;
--good:#3fbf5f;--good-ink:#5fd17a;--warning:#f0b429;--critical:#f0646c;--crit-ink:#ff8a90;
--sh-1:0 1px 2px rgba(0,0,0,.3);--sh-pop:0 10px 32px rgba(0,0,0,.5)}

/* ── Basis ────────────────────────────────────────────────────────────────── */
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:var(--plane);color:var(--ink);font:var(--fs-m)/1.5 var(--sans);-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
a{color:inherit}
::selection{background:var(--wash-2)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
main{max-width:1240px;margin:0 auto;padding:0 16px 56px}
main.wide{max-width:1840px}
h1{font-size:var(--fs-xl);font-weight:650;margin:0;letter-spacing:-.015em;line-height:1.2}
h2{font-size:15px;font-weight:600;margin:0 0 2px;letter-spacing:-.005em}

/* ── Navigation: weißes Band über die volle Breite, Tabs mit Petrol-Unterstrich ── */
nav.main{display:flex;flex-wrap:wrap;align-items:center;gap:0 2px;margin:0 0 20px;padding:6px 0 0;
border-image:linear-gradient(to top,var(--hair) 1px,var(--surface) 1px) fill 0//0 100vmax}
nav.main a{padding:9px 10px 11px;color:var(--ink-2);text-decoration:none;font-size:13.5px;font-weight:500;white-space:nowrap;border-radius:var(--r-m) var(--r-m) 0 0}
nav.main a:hover{color:var(--ink);background:var(--raised)}
nav.main a.on{color:var(--ink);font-weight:600;box-shadow:inset 0 -2px 0 var(--accent)}
nav.main a:focus-visible{outline-offset:-2px}
nav.main .gap{flex:1}
nav.main select{font-size:var(--fs-s);height:30px;min-height:30px;padding:0 8px;margin-right:6px}
.brand{display:inline-flex;align-items:center;gap:8px;font-size:15px;font-weight:700;letter-spacing:-.01em;margin-right:14px;padding-bottom:3px;white-space:nowrap}
.brand::before{content:"";width:16px;height:16px;border-radius:3px;flex:none;
background:radial-gradient(circle,var(--on-accent) 0 1.8px,transparent 2.3px) 0 0/8px 8px,var(--accent)}

/* ── Kopf, Text ───────────────────────────────────────────────────────────── */
header.top{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:4px 16px;margin-bottom:6px}
.stamp{color:var(--ink-2);font:var(--fs-xs)/1.4 var(--mono);letter-spacing:-.01em}
.question{color:var(--ink-2);margin:0 0 16px;max-width:90ch}
.question .stamp{font-family:var(--sans);font-size:var(--fs-s)}
.sub{color:var(--ink-2);font-size:var(--fs-s);margin:0 0 12px}
.note{color:var(--ink-2);font-size:12.5px;margin:10px 0 0;max-width:110ch}
.count{color:var(--ink-2);font-size:var(--fs-s);font-variant-numeric:tabular-nums}
.more{display:inline-flex;margin-top:8px;font-size:12.5px;font-weight:500;color:var(--accent-ink);text-decoration:none}
.more:hover{text-decoration:underline;text-underline-offset:2px}

/* ── Raster, Karten, Kacheln ──────────────────────────────────────────────── */
.grid{display:grid;gap:12px}
.tiles{grid-template-columns:repeat(auto-fit,minmax(min(100%,150px),1fr));margin-bottom:12px}
.two{grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr));margin-bottom:12px}
.four{grid-template-columns:repeat(auto-fit,minmax(min(100%,440px),1fr));margin-bottom:12px}
.lead{grid-template-columns:minmax(0,1.6fr) minmax(0,1fr);margin-bottom:12px}
@media (max-width:860px){.lead{grid-template-columns:1fr}}
.stack{display:grid;gap:12px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:var(--r-l);padding:16px 18px;min-width:0;box-shadow:var(--sh-1)}
.tile{padding:12px 14px}
.tile .label{color:var(--ink-2);font-size:12.5px;line-height:1.35}
.tile .value{font-size:var(--fs-2xl);font-weight:600;margin-top:2px;line-height:1.15;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.tile .detail{color:var(--ink-2);font-size:var(--fs-xs);margin-top:4px;line-height:1.4}
.hero{font-size:var(--fs-hero);font-weight:650;line-height:1.05;letter-spacing:-.03em;margin:6px 0 4px;font-variant-numeric:tabular-nums}
.delta{font-size:var(--fs-s);font-weight:500}.delta.up{color:var(--good-ink)}.delta.down{color:var(--crit-ink)}
.strip{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,220px),1fr));gap:16px}
.strip .label{color:var(--ink-2);font-size:12.5px}
.strip .value{font-size:15px;font-weight:600;margin-top:2px;font-variant-numeric:tabular-nums}

/* ── Zustand, Hinweise, Meter ─────────────────────────────────────────────── */
.state{display:inline-flex;align-items:center;gap:8px;font-size:14px;font-weight:600}
.state i{width:18px;height:18px;border-radius:50%;display:inline-grid;place-items:center;font-style:normal;font-size:11px;font-weight:700;color:#fff}
.state.good i{background:var(--good)}.state.warning i{background:var(--warning);color:#1a1200}.state.critical i{background:var(--critical)}
.pill{display:inline-flex;flex-wrap:wrap;align-items:center;gap:6px 10px;padding:6px 12px 6px 8px;border-radius:var(--r-l);background:var(--surface);
border:1px solid var(--border);font-size:var(--fs-s);color:var(--ink-2);margin:4px 0 16px}
.problem{display:flex;gap:10px;align-items:flex-start;background:var(--surface);border:1px solid var(--border);border-left:3px solid var(--critical);
border-radius:var(--r-m);padding:8px 12px;margin:0 0 6px;font-size:13.5px}
.bar{height:6px;border-radius:3px;background:var(--track);overflow:hidden;margin-top:10px}
.bar>span{display:block;height:100%;border-radius:3px;background:var(--accent)}
.legend{display:flex;gap:14px;flex-wrap:wrap;color:var(--ink-2);font-size:12.5px;margin:0 0 6px}
.legend span{display:inline-flex;align-items:center;gap:6px}
.legend b{display:inline-block;width:10px;height:10px;border-radius:2px}

/* ── Diagramme, Tooltip, Sparkline ────────────────────────────────────────── */
svg.chart{width:100%;height:auto;display:block;overflow:visible}
svg.chart text{fill:var(--ink-2);font-size:11px;font-family:var(--sans);font-variant-numeric:tabular-nums}
svg.chart .grid line{stroke:var(--hair);stroke-width:1}
svg.chart .base{stroke:var(--axis);stroke-width:1}
svg.chart .hit{fill:transparent;cursor:default}
svg.chart .hit:focus-visible{outline:none;fill:var(--wash)}
svg.chart g.col:hover path{opacity:.85}
.clegend{display:flex;flex-wrap:wrap;gap:4px 16px;margin:6px 0 2px;color:var(--ink-2);font-size:var(--fs-s)}
.clegend span{display:inline-flex;align-items:center;gap:6px}.clegend em{width:10px;height:10px;border-radius:2px;display:inline-block}
.small-multiples{display:grid;gap:16px}
#tip{position:fixed;pointer-events:none;background:var(--surface);color:var(--ink);border:1px solid var(--border);border-radius:var(--r-m);
padding:8px 10px;font-size:12.5px;box-shadow:var(--sh-pop);display:none;z-index:9;min-width:150px}
#tip .t{color:var(--ink-2);margin-bottom:4px}
#tip .r{display:flex;align-items:center;gap:12px;justify-content:space-between}
#tip .r em{display:inline-block;width:12px;height:2px;border-radius:1px;margin-right:6px;vertical-align:middle}
#tip .r strong{font-variant-numeric:tabular-nums}
svg.spark{display:block;width:100%;max-width:280px;height:auto;overflow:visible}
svg.spark .area{fill:var(--wash)}
svg.spark .line{fill:none;stroke:var(--s1);stroke-width:1.75;stroke-linejoin:round;stroke-linecap:round}
svg.spark .ref{stroke:var(--axis);stroke-width:1;stroke-dasharray:2 3}
svg.spark .end{fill:var(--s1);stroke:var(--surface);stroke-width:2}
svg.spark text{fill:var(--ink-2);font:11px var(--sans);font-variant-numeric:tabular-nums}

/* ── Tabellen ─────────────────────────────────────────────────────────────── */
.scroll{overflow:auto;max-height:calc(100dvh - 64px);overscroll-behavior-x:contain}
table{border-collapse:separate;border-spacing:0;width:100%;font-size:var(--fs-s);font-variant-numeric:tabular-nums}
th,td{padding:8px 10px;border-bottom:1px solid var(--hair);text-align:left;white-space:nowrap;vertical-align:middle}
th{color:var(--ink-2);font-weight:600;font-size:var(--fs-xs);vertical-align:bottom;white-space:normal;line-height:1.3}
thead th{position:sticky;top:0;z-index:1;background:var(--surface);border-bottom-color:var(--axis)}
#table th{max-width:9.5em}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
tbody tr:last-child td{border-bottom:0}
tbody tr:hover>td{background:var(--raised)}
th.sort{cursor:pointer;user-select:none}th.sort:hover,th[aria-sort]{color:var(--ink)}
th.sort::after{content:"↕";margin-left:4px;font-weight:400;opacity:.35}
th[aria-sort=ascending]::after{content:"▲";opacity:1;color:var(--accent);font-size:.8em}
th[aria-sort=descending]::after{content:"▼";opacity:1;color:var(--accent);font-size:.8em}
th.sort:focus-visible{outline-offset:-2px}
td.img{width:48px;padding:3px 4px 3px 10px}
td.part{white-space:normal;min-width:200px;max-width:320px}
td.wrap{white-space:normal;min-width:160px;max-width:260px;color:var(--ink-2);font-size:12.5px}
td a{color:var(--accent-ink);text-decoration:underline;text-decoration-color:var(--wash-2);text-underline-offset:3px}
td a:hover{text-decoration-color:currentColor}
.t{line-height:1.3}
.s{color:var(--ink-2);font-size:var(--fs-xs);margin-top:2px}
img.th{width:40px;height:32px;object-fit:contain;display:block;border-radius:var(--r-s);background:#fff;box-shadow:0 0 0 1px var(--hair)}
.trend.up{color:var(--good-ink)}.trend.down{color:var(--crit-ink)}
.trend.up::before{content:"▴ "}.trend.down::before{content:"▾ "}

/* ── Formularelemente, Segmente, Filter ───────────────────────────────────── */
input,select,button{font:inherit;font-size:var(--fs-s);color:inherit;background:var(--surface);border:1px solid var(--field);border-radius:var(--r-m);padding:5px 10px;min-height:32px}
input:hover,select:hover{border-color:var(--ink-2)}
input::placeholder{color:var(--ink-2);opacity:1}
input[type=number]{width:96px}
input[type=search]{min-width:min(230px,100%)}
button{cursor:pointer;font-weight:500}
button:hover{background:var(--raised)}
.controls{display:flex;flex-wrap:wrap;gap:10px 14px;align-items:end;margin:0 0 14px}
.controls label{font-size:var(--fs-xs);font-weight:500;color:var(--ink-2);display:grid;gap:4px}
.seg{display:inline-flex;flex-wrap:wrap;gap:2px;padding:2px;background:var(--sunk);border:1px solid var(--border);border-radius:var(--r-l)}
.seg button{border:0;border-radius:var(--r-m);background:transparent;color:var(--ink-2);padding:4px 14px;min-height:28px}
.seg button:hover{color:var(--ink);background:var(--surface)}
.seg button.on,.seg button[aria-pressed=true]{background:var(--accent);color:var(--on-accent);font-weight:600}
.filters{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:0 0 12px}
.filters .flabel,.facet>.k{font-size:var(--fs-xs);font-weight:600;color:var(--ink-2);margin-right:4px}
.chip{display:inline-flex;align-items:center;min-height:28px;border-radius:var(--r-m);padding:3px 8px 3px 10px;font-size:12.5px;
background:var(--wash);color:var(--accent-ink);border:1px solid var(--wash-2)}
.chip:hover{background:var(--wash-2);border-color:var(--accent)}
.chip .x{margin-left:8px;font-size:11px;opacity:.75}
.addf{border-style:dashed;min-height:28px;padding:3px 12px;font-size:12.5px;color:var(--ink-2);background:transparent}
.addf:hover{color:var(--ink);border-color:var(--ink-2);background:transparent}
.fbuild{display:flex;flex-wrap:wrap;gap:6px;align-items:center;font-size:var(--fs-s)}
.fbuild input{width:110px}
.fbuild button[type=submit],.btn.primary{background:var(--accent);color:var(--on-accent);border-color:var(--accent);font-weight:600}
.fbuild button[type=submit]:hover,.btn.primary:hover{background:var(--accent-hover);border-color:var(--accent-hover)}

/* ── Facetten: je Aufzählungsspalte Label + Chips mit Anzahl ──────────────── */
.facets{display:grid;gap:8px;margin:0 0 12px;padding:0 0 12px;border-bottom:1px solid var(--hair)}
.facet{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.facet>.k{min-width:7.5em}
.facet button{display:inline-flex;align-items:center;gap:6px;min-height:28px;padding:3px 10px;border-color:var(--border);color:var(--ink);font-weight:400;font-size:12.5px}
.facet button .n{color:var(--ink-2);font-size:var(--fs-xs);font-variant-numeric:tabular-nums}
.facet button:hover{border-color:var(--field)}
.facet button[aria-pressed=true]{background:var(--wash);border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent);color:var(--accent-ink);font-weight:600}
.facet button[aria-pressed=true] .n{color:inherit}
.facet button:disabled{opacity:.45;cursor:default}

/* ── Zuordnungs-Badges: Sicherheit 4…0 = Füllung, Rahmen, Balkenzahl, Text ─── */
.badge{display:inline-flex;align-items:center;gap:6px;height:22px;padding:0 8px 0 6px;border-radius:var(--r-s);border:1px solid transparent;
font-size:var(--fs-xs);font-weight:600;line-height:1;white-space:nowrap;color:var(--ink-2)}
[data-lv]::before{content:"";flex:none;width:14px;height:10px;--off:color-mix(in srgb,currentColor 22%,transparent);background:
linear-gradient(var(--b1,var(--off)) 0 0) 0 100%/2px 4px no-repeat,linear-gradient(var(--b2,var(--off)) 0 0) 4px 100%/2px 6px no-repeat,
linear-gradient(var(--b3,var(--off)) 0 0) 8px 100%/2px 8px no-repeat,linear-gradient(var(--b4,var(--off)) 0 0) 12px 100%/2px 10px no-repeat}
[data-lv]:not([data-lv="0"]){--b1:currentColor}
:is([data-lv="2"],[data-lv="3"],[data-lv="4"]){--b2:currentColor}
:is([data-lv="3"],[data-lv="4"]){--b3:currentColor}
[data-lv="4"]{--b4:currentColor}
.badge[data-lv="4"]{background:var(--accent);border-color:var(--accent);color:var(--on-accent)}
.badge[data-lv="3"]{background:var(--wash-2);border-color:var(--accent);color:var(--accent-ink)}
.badge[data-lv="2"]{border-color:var(--accent);color:var(--accent-ink)}
.badge[data-lv="1"]{border:1px dashed var(--field);color:var(--ink)}
.badge[data-lv="0"]{color:var(--ink-2);font-weight:500;padding-left:0}

/* ── Zurück / Brotkrumen ──────────────────────────────────────────────────── */
.crumbs{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;margin:0 0 14px;font-size:var(--fs-s);color:var(--ink-2)}
.crumbs>:not(.back)~*::before{content:"›";margin-right:8px;color:var(--axis)}
.crumbs a:not(.back){color:var(--accent-ink);text-decoration:none}
.crumbs a:not(.back):hover{text-decoration:underline;text-underline-offset:3px}
.crumbs [aria-current]{color:var(--ink);font-weight:500}
.back,#back{display:inline-flex;align-items:center;gap:6px;min-height:30px;padding:3px 12px 3px 10px;margin:0 0 12px;border:1px solid var(--field);
border-radius:var(--r-m);background:var(--surface);color:var(--ink);font-size:var(--fs-s);font-weight:500;text-decoration:none;box-shadow:var(--sh-1)}
.crumbs .back{margin:0 6px 0 0}
.back:hover,#back:hover{background:var(--raised);border-color:var(--ink-2)}

/* ── Entität (Shopseite): Kopf, Aktionen, KPI-Leiste, Datenstand ──────────── */
.entity{padding:0;overflow:hidden;margin-bottom:12px}
.entity-top{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-start;gap:12px 24px;padding:16px 18px 14px}
.entity h1{font-size:var(--fs-2xl)}
.entity .meta{margin:4px 0 0;color:var(--ink-2);font-size:var(--fs-s)}
.cc{display:inline-block;font:600 11px/1 var(--mono);padding:3px 5px;margin-right:6px;border:1px solid var(--field);border-radius:3px;color:var(--ink);vertical-align:1px}
.actions{display:flex;flex-wrap:wrap;gap:8px}
.btn{display:inline-flex;align-items:center;gap:6px;min-height:32px;padding:5px 12px;border:1px solid var(--field);border-radius:var(--r-m);
background:var(--surface);color:var(--ink);font-size:var(--fs-s);font-weight:500;text-decoration:none;white-space:nowrap}
.btn:hover{background:var(--raised)}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(118px,1fr));margin:0;overflow:hidden;border-top:1px solid var(--hair)}
.kpis>div{padding:10px 18px 12px;box-shadow:-1px 0 var(--hair),0 -1px var(--hair);min-width:0}
.kpis dt{font-size:var(--fs-xs);color:var(--ink-2);white-space:nowrap}
.kpis dd{display:flex;flex-wrap:wrap;align-items:baseline;column-gap:6px;margin:2px 0 0;font-size:20px;font-weight:600;letter-spacing:-.015em;font-variant-numeric:tabular-nums;line-height:1.2}
.kpis dd small{display:inline-block;white-space:nowrap;font-size:var(--fs-xs);font-weight:500;color:var(--ink-2);letter-spacing:0}
.kpis .wide{grid-column:span 2}
.asof{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;margin:0;padding:8px 18px;border-top:1px solid var(--hair);background:var(--raised);
font-size:var(--fs-xs);color:var(--ink-2)}
.asof::before{content:"";width:7px;height:7px;border-radius:50%;background:var(--good)}
.asof.stale::before{background:var(--warning)}
.asof time{font-family:var(--mono);color:var(--ink)}

/* ── Übersichtslisten ─────────────────────────────────────────────────────── */
.list{display:grid}
.list .row{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:8px 0;border-bottom:1px solid var(--hair)}
.list .row:last-child{border-bottom:0}
.list .who{display:flex;gap:10px;align-items:center;min-width:0}
.list .t{font-size:13.5px;overflow:hidden;text-overflow:ellipsis;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.list .v{text-align:right;white-space:nowrap;font-size:13.5px;font-weight:600;font-variant-numeric:tabular-nums}
.list .v .s{font-weight:400}
#extra h2{margin:20px 0 6px}
#more{margin-left:6px}

/* ── Schmal (≥ 360 px) ────────────────────────────────────────────────────── */
@media (max-width:640px){
nav.main{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none}
nav.main::after{content:"";position:sticky;right:0;flex:0 0 28px;align-self:stretch;background:linear-gradient(90deg,transparent,var(--surface) 80%)}
nav.main::-webkit-scrollbar{display:none}
nav.main .gap{flex:0 0 8px}
h1{font-size:20px}.entity h1{font-size:22px}.hero{font-size:34px}
.card{padding:14px}.tile{padding:10px 12px}.tile .value{font-size:22px}
.entity{padding:0}.entity-top{padding:14px}.kpis>div{padding:8px 14px 10px}.asof{padding:8px 14px}
.controls label{flex:1 1 140px}.controls label>*{width:100%}
.facet>.k{flex-basis:100%}
}
@media (forced-colors:active){.badge{border:1px solid CanvasText}nav.main a.on{text-decoration:underline}}
.shopcell .ext{margin-left:6px;text-decoration:none;color:var(--ink-2);font-size:var(--fs-xs)}
.shopcell .ext:hover{color:var(--accent-ink)}
#snapstate:empty{display:none}
#snapstate{color:var(--ink-2)}
#snapstate::before{content:"· "}
.eid{display:flex;gap:14px;align-items:center}
.eimg{width:64px;height:52px;object-fit:contain;background:var(--surface);border:1px solid var(--hair);border-radius:var(--r-s)}
.part .t a{color:inherit;text-decoration:none}.part .t a:hover{color:var(--accent-ink);text-decoration:underline;text-underline-offset:3px}
.kpis dd small{white-space:normal;overflow-wrap:anywhere}
.graphbox .label{font-size:var(--fs-xs);color:var(--ink-2);margin-bottom:4px}.graphbox svg{display:block;width:100%;max-width:820px;height:auto;margin:0 auto}
.graphbox .gl{stroke:var(--hair)}.graphbox .gn{fill:var(--surface);stroke:var(--s1);stroke-width:1.5}.graphbox .gn.own{fill:var(--s1)}
.graphbox a:hover .gn{stroke-width:3}.graphbox .gt{fill:var(--ink);font:600 11px var(--sans)}.graphbox .gs{fill:var(--ink-2);font:10px var(--sans)}
.graphbox .gc{fill:var(--accent)}.graphbox .gct{fill:var(--on-accent);font:700 10px var(--sans)}.graphbox .legend{font-size:var(--fs-xs);color:var(--ink-2);text-align:center}
td.thumbs{white-space:nowrap}td.thumbs img{width:30px;height:24px;object-fit:contain;margin-right:3px;vertical-align:middle;
background:var(--surface);border:1px solid var(--hair);border-radius:var(--r-s)}td.thumbs .more{font-size:var(--fs-xs);color:var(--ink-2)}
tr.rowlink{cursor:pointer}tr.rowlink:hover td{background:var(--wash)}tr.rowlink:focus-visible{outline:2px solid var(--accent);outline-offset:-2px}
.gallery{display:flex;gap:10px;overflow-x:auto;padding:4px 18px 14px}.gallery figure{margin:0;flex:0 0 auto;width:92px;text-align:center}
.gallery img{width:84px;height:68px;object-fit:contain;background:var(--surface);border:1px solid var(--hair);border-radius:var(--r-m)}
.gallery figcaption{font-size:11px;color:var(--ink-2);line-height:1.25;max-height:2.6em;overflow:hidden}

/* ── Map (Beziehungsgraph): Messblatt-Bühne + Seitenleiste ── */
.mapwrap{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:12px;height:calc(100dvh - 92px);min-height:520px}
.mapstage{position:relative;background:var(--surface);border:1px solid var(--border);border-radius:var(--r-l,10px);overflow:hidden}
#map{display:block;width:100%;height:100%;cursor:grab;touch-action:none;outline:none}
#map:focus-visible{box-shadow:inset 0 0 0 2px var(--accent)}
.maptools{position:absolute;top:10px;left:10px;right:10px;display:flex;flex-wrap:wrap;gap:8px;align-items:flex-start;pointer-events:none}
.maptools>*{pointer-events:auto}.mtitle{font:600 13px var(--sans,system-ui);color:var(--ink);background:var(--surface);border:1px solid var(--hair);border-radius:var(--r-m,6px);padding:6px 10px}
.msearch{position:relative;flex:1 1 260px;max-width:420px}.msearch input{width:100%;font:inherit;font-size:13px;padding:7px 10px;border:1px solid var(--field,var(--border));border-radius:var(--r-m,6px);background:var(--surface);color:var(--ink)}
.qres{position:absolute;top:38px;left:0;right:0;max-height:52vh;overflow:auto;background:var(--surface);border:1px solid var(--border);border-radius:var(--r-m,6px);box-shadow:var(--sh-pop,0 6px 24px rgba(0,0,0,.18));padding:4px}
.mfilter{display:inline-flex;border:1px solid var(--border);border-radius:var(--r-m,6px);overflow:hidden;background:var(--surface)}
.mfilter button,.mbtn{font:inherit;font-size:12.5px;padding:6px 10px;border:0;background:transparent;color:var(--ink);cursor:pointer}
.mfilter button[aria-pressed=true]{background:var(--wash-2,var(--wash));color:var(--accent-ink,var(--accent));font-weight:600}
.mbtn{border:1px solid var(--border);border-radius:var(--r-m,6px);background:var(--surface)}
.mtip{position:absolute;z-index:3;max-width:300px;font-size:12px;line-height:1.4;background:var(--surface);color:var(--ink);border:1px solid var(--border);border-radius:var(--r-m,6px);padding:7px 9px;box-shadow:var(--sh-pop,0 6px 24px rgba(0,0,0,.18));pointer-events:none}
.mtip .mute,.mute{color:var(--ink-2)}
.mlegend{position:absolute;left:10px;bottom:62px;font-size:11px;color:var(--ink-2);background:color-mix(in srgb,var(--surface) 88%,transparent);border:1px solid var(--hair);border-radius:var(--r-m,6px);padding:6px 9px;line-height:1.6}
.mlegend i{display:inline-block;width:12px;height:12px;border-radius:50%;vertical-align:-2px;margin-right:4px}
.mlegend .own{border:3px solid var(--s1)}.mlegend .miss{border:2px dashed var(--s2)}.mlegend .arc{border:3px solid transparent;border-top-color:var(--s2);border-right-color:var(--s2)}
.trail{position:absolute;left:0;right:0;bottom:0;display:flex;gap:6px;margin:0;padding:8px 10px;list-style:none;overflow-x:auto;border-top:1px solid var(--hair);background:color-mix(in srgb,var(--raised) 92%,transparent)}
.trail button{display:flex;align-items:center;gap:6px;font:12px var(--mono,ui-monospace,monospace);padding:3px 8px 3px 3px;border:1px solid var(--border);border-radius:999px;background:var(--surface);color:var(--ink);cursor:pointer;white-space:nowrap}
.trail button.on{border-color:var(--accent);box-shadow:inset 0 0 0 1px var(--accent)}.trail img{width:22px;height:22px;border-radius:50%;object-fit:contain;background:#fff}
.mside{display:flex;flex-direction:column;gap:12px;overflow:auto;min-height:0}
.mside section{background:var(--surface);border:1px solid var(--border);border-radius:var(--r-l,10px);padding:12px 14px}
.mside h2{font-size:13px;margin:0 0 8px}.mcard img.big{display:block;width:100%;height:150px;object-fit:contain;background:#fff;border:1px solid var(--hair);border-radius:var(--r-m,6px);margin-bottom:10px}
.mcard h2{font-size:15px;margin:0 0 4px}.mmeta{margin:0 0 8px;color:var(--ink-2);font-size:12.5px}
.mbadge{display:inline-block;font-size:11px;font-weight:600;padding:1px 7px;border-radius:var(--r-s,4px)}.mbadge.own{background:var(--s1);color:#fff}.mbadge.miss{border:1px dashed var(--s2);color:var(--ink)}
.mkv{display:grid;grid-template-columns:1fr 1fr;gap:6px 12px;margin:0 0 10px}.mkv dt{font-size:11px;color:var(--ink-2)}.mkv dd{margin:0;font-weight:600;font-variant-numeric:tabular-nums}
.macts{display:flex;flex-wrap:wrap;gap:6px}
.mlist ol{list-style:none;margin:0;padding:0;display:grid;gap:2px}.mrow{display:grid;grid-template-columns:34px 1fr auto;gap:8px;align-items:center;width:100%;text-align:left;font:inherit;font-size:12.5px;padding:4px 6px;border:0;border-radius:var(--r-m,6px);background:transparent;color:var(--ink);cursor:pointer}
.mrow:hover,.mlist li.on .mrow{background:var(--wash)}.mrow img{width:34px;height:28px;object-fit:contain;background:#fff;border-radius:4px}.mtx{display:flex;flex-direction:column;min-width:0}.mtx span{color:var(--ink-2);font-size:11.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mpill{font:700 11px var(--sans,system-ui);background:var(--s2);color:#fff;border-radius:999px;padding:2px 7px;font-variant-numeric:tabular-nums}
.wrow{display:grid;grid-template-columns:28px 1fr 56px 24px;gap:6px;align-items:center;font-size:12px}.wrow img{width:28px;height:24px;object-fit:contain;background:#fff;border-radius:4px}
.wlab{font:inherit;text-align:left;border:0;background:none;color:var(--ink);cursor:pointer;padding:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.wrow input{width:56px;font:inherit;padding:2px 4px;border:1px solid var(--border);border-radius:4px;background:var(--surface);color:var(--ink)}.wrm{border:0;background:none;color:var(--ink-2);cursor:pointer}
.wishact{display:flex;gap:6px;margin-top:8px}.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
@media (max-width:900px){.mapwrap{grid-template-columns:1fr;height:auto}.mapstage{height:72vh}.mlegend{display:none}}
iframe.mapembed{display:block;width:100%;height:clamp(520px,78vh,780px);border:0;border-radius:var(--r-m,6px);margin-top:6px;background:var(--surface)}
.embed main{padding:0;max-width:none}.embed .mapwrap{grid-template-columns:1fr;height:100vh;min-height:0;gap:0}
.embed .mside,.embed .maptools,.embed .trail{display:none}.embed .mapstage{border:0;border-radius:0}.embed .mlegend{bottom:10px}
"""

TIP_JS = """
(()=>{const tip=document.getElementById('tip');if(!tip)return;
function show(e,el){const d=JSON.parse(el.dataset.tip);tip.replaceChildren();
const t=document.createElement('div');t.className='t';t.textContent=d.t;tip.appendChild(t);
for(const [name,val,color] of d.r){const r=document.createElement('div');r.className='r';
const l=document.createElement('span');if(color){const k=document.createElement('em');k.style.background=color;l.appendChild(k)}
l.appendChild(document.createTextNode(name));const v=document.createElement('strong');v.textContent=val;r.append(l,v);tip.appendChild(r)}
tip.style.display='block';move(e)}
function move(e){const w=tip.offsetWidth,h=tip.offsetHeight;let x=e.clientX+14,y=e.clientY+14;
if(x+w>innerWidth-8)x=e.clientX-w-14;if(y+h>innerHeight-8)y=e.clientY-h-14;tip.style.left=x+'px';tip.style.top=y+'px'}
window.tips=root=>root.querySelectorAll('[data-tip]').forEach(el=>{el.addEventListener('pointerenter',e=>show(e,el));
el.addEventListener('pointermove',move);el.addEventListener('pointerleave',()=>tip.style.display='none');
el.addEventListener('focus',e=>{const b=el.getBoundingClientRect();show({clientX:b.right,clientY:b.top},el)});
el.addEventListener('blur',()=>tip.style.display='none')});window.tips(document)})();
"""


def e(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def num(value: Any, digits: int = 0) -> str:
    if value is None or isinstance(value, bool):
        return "–" if value is None else e(value)
    if isinstance(value, int) or (isinstance(value, float) and digits == 0 and value == int(value)):
        return f"{int(value):,}".replace(",", ".")
    if isinstance(value, float):
        text = f"{value:,.{digits or 2}f}"
        return text.replace(",", " ").replace(".", ",").replace(" ", ".")
    return e(value)


def compact(n: float) -> str:
    """1.284 / 12,9 Tsd. / 4,2 Mio. — kurze Zahlen für Kacheln und Achsen."""
    if n is None:
        return "–"
    a = abs(n)
    if a >= 1e6:
        return f"{n / 1e6:.1f} Mio.".replace(".", ",", 1)
    if a >= 1e4:
        return f"{n / 1e3:.1f} Tsd.".replace(".", ",", 1)
    return num(int(round(n)))


def bytes_(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}".replace(".", ",")
        n /= 1024
    return ""


# Navigation: {"links": [(Titel, Pfad)], "shops": [(slug, Name)], "shop": gewählter slug oder ""}.
Nav = dict[str, Any]

SHOP_JS = """
(()=>{const s=document.getElementById('shop');if(!s)return;s.addEventListener('change',()=>{
document.cookie='shop='+encodeURIComponent(s.value)+';path=/;max-age=31536000;samesite=lax';
const u=new URL(location.href);u.searchParams.delete('store');location.href=u.toString()})})();
"""


def page(title: str, body: str, nav: Nav, active: str = "/", stamp: str = "", script: str = "", wide: bool = False,
         head: bool = True) -> bytes:
    """Eine Navigationsebene: Übersicht, die Werkzeuge, System — aus dem Werkzeug-Register erzeugt."""
    links = "".join(
        ("<span class=gap></span>" if href == "/system" else "")
        + f'<a href="{e(href)}"{" class=on" if href == active else ""}>{e(label)}</a>'
        for label, href in nav["links"]
    )
    shops = nav.get("shops") or []
    if len(shops) > 1:
        # Ein Shop für alle Seiten (Cookie); „alle“ = zusammen.
        opts = "".join(f'<option value="{e(v)}"{" selected" if v == nav.get("shop", "") else ""}>{e(t)}</option>'
                       for v, t in [("", "alle Shops"), *shops])
        links = links.replace("<span class=gap></span>", f"<span class=gap></span><select id=shop aria-label=Shop>{opts}</select>", 1)
    return (
        '<!doctype html><html lang="de"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{e(title)} · BrickLink</title><style>{CSS}</style><body><main{' class=wide' if wide else ''}>"
        f"<nav class=main><span class=brand>BrickLink</span>{links}</nav>"
        + (f'<header class=top><h1>{e(title)}</h1><span class=stamp>{e(stamp)}</span></header>' if head else "")
        + f"{body}</main><div id=tip role=tooltip></div><script>{TIP_JS}{SHOP_JS}</script>{script}</body></html>"
    ).encode()


def fmt_float(v: float) -> str:
    """Preise unter 1 mit bis zu 4 Nachkommastellen (0,0412), sonst 2 — deutsches Format."""
    if abs(v) >= 1 and v == int(v):
        return num(int(v))
    digits = 4 if abs(v) < 1 else 2
    text = f"{v:,.{digits}f}"
    if digits == 4:
        whole, frac = text.split(".")
        frac = frac.rstrip("0").ljust(2, "0")
        text = f"{whole}.{frac}"
    return text.replace(",", " ").replace(".", ",").replace(" ", ".")


def money(v: Any, cur: str = "EUR") -> str:
    if v is None:
        return "–"
    sym = {"EUR": "€", "USD": "$", "GBP": "£"}.get(cur, cur)
    if abs(v) >= 1000:
        return f"{num(int(round(v)))} {sym}"
    return f"{fmt_float(float(v))} {sym}"


def thumb(url: Any) -> str:
    """Vorschaubild von img.bricklink.com (öffentlich, kein API-Kontingent); fehlt es, bleibt die
    Stelle leer. Kein Referrer: BrickLink muss nicht wissen, woher der Aufruf kommt."""
    if not url:
        return ""
    return (f'<img class=th src="{e(url)}" alt="" loading=lazy decoding=async referrerpolicy=no-referrer '
            "onerror=\"this.style.visibility='hidden'\">")


def table(title: str, columns: list[str], rows: list[list[Any]], sub: str = "") -> str:
    """Kleine serverseitige Tabelle (System-Seite). Zahlenspalten rechtsbündig."""
    head = f"<h2>{e(title)}</h2>" + (f"<p class=sub>{e(sub)}</p>" if sub else "")
    if not rows:
        return f"<section class=card>{head}<p class=note>Keine Einträge.</p></section>"
    numeric = [all(isinstance(r[i], (int, float)) or r[i] is None for r in rows) for i in range(len(columns))]
    th = "".join(f'<th class="{"n" if numeric[i] else ""}">{e(c)}</th>' for i, c in enumerate(columns))
    body = "".join(
        "<tr>" + "".join(f'<td class="{"n" if numeric[i] else ""}">{e(num(v) if numeric[i] else v)}</td>' for i, v in enumerate(r)) + "</tr>"
        for r in rows
    )
    return f"<section class=card>{head}<div class=scroll><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div></section>"


# ── Werkzeugseite ────────────────────────────────────────────────────────────

TOOL_JS = r"""
(()=>{const spec=JSON.parse(document.getElementById('spec').textContent);
const $=id=>document.getElementById(id),el=(t,c,txt)=>{const n=document.createElement(t);if(c)n.className=c;if(txt!=null)n.textContent=txt;return n};
let st={},limit=200,timer=null,seq=0,cur='EUR',cols=[],facetKeys=new Set(),detail=null;
function fromUrl(){const url=new URLSearchParams(location.search);st={};
for(const c of spec.controls)st[c.key]=url.has(c.key)?url.get(c.key):String(c.default??'');
for(const [k,v] of url)if(!(k in st)&&k!=='limit')st[k]=v}
fromUrl();
const qs=()=>{const q=new URLSearchParams();for(const k in st)if(st[k]!=='')q.set(k,st[k]);return q};
// Innerhalb eines Werkzeugs (Liste → Detail → zurück) bleibt alles im Zustand: Filter, Zeitraum,
// Sortierung. Der Browser-Zurück-Knopf geht denselben Weg (history + popstate).
function go(next){st=next;limit=200;history.pushState(null,'','?'+qs().toString());controls();load()}
addEventListener('popstate',()=>{fromUrl();limit=200;controls();load()});
const NUM=new Set(['money','int','num','pct','factor','trend','days']);
const OPS={num:[['gt','>'],['ge','≥'],['lt','<'],['le','≤'],['eq','='],['ne','≠'],['between','von … bis'],['empty','leer'],['notempty','nicht leer']],
text:[['contains','enthält'],['notcontains','enthält nicht'],['eq','ist'],['ne','ist nicht'],['starts','beginnt mit'],['empty','leer'],['notempty','nicht leer']]};
const opsFor=c=>NUM.has(c.kind)?OPS.num:OPS.text;
function filters(){const box=$('filters');box.replaceChildren();box.append(el('span','flabel','Filter'));
for(const k of Object.keys(st).filter(k=>k.startsWith('f.'))){const [,key,op]=k.split('.');const col=cols.find(c=>c.key===key);if(!col)continue;
if(op==='eq'&&facetKeys.has(key))continue;
const opl=(opsFor(col).find(o=>o[0]===op)||[op,op])[1];const val=op==='between'?st[k].replace('..',' bis '):(op==='empty'||op==='notempty'?'':st[k]);
const chip=el('button','chip',(col.kind==='item'?'Teil':col.label)+' '+opl+(val?' '+val:''));chip.type='button';chip.title='Filter entfernen';chip.append(el('span','x','✕'));
chip.onclick=()=>{delete st[k];limit=200;filters();load()};box.append(chip)}
const add=el('button','addf','+ Filter');add.type='button';add.onclick=()=>builder(box,add);box.append(add)}
function builder(box,add){add.hidden=true;const f=el('form','fbuild'),cs=el('select'),os=el('select'),v1=el('input'),v2=el('input'),sep=el('span',null,'bis');
cs.setAttribute('aria-label','Spalte');os.setAttribute('aria-label','Bedingung');v1.setAttribute('aria-label','Wert');v2.setAttribute('aria-label','bis');
for(const c of cols.filter(c=>c.filter!==false)){const o=el('option',null,c.kind==='item'?'Teil (Nr., Name, Farbe)':c.label);o.value=c.key;cs.append(o)}
const col=()=>cols.find(c=>c.key===cs.value);
const upd=()=>{const op=os.value,none=op==='empty'||op==='notempty',num=NUM.has(col().kind);v1.hidden=none;v2.hidden=sep.hidden=op!=='between';
v1.inputMode=v2.inputMode=num?'decimal':'text';v1.placeholder=num?(op==='between'?'von':'Zahl'):'Text'};
const sync=()=>{os.replaceChildren();for(const [v,l] of opsFor(col())){const o=el('option',null,l);o.value=v;os.append(o)}upd()};
cs.onchange=sync;os.onchange=upd;
const ok=el('button',null,'Übernehmen');ok.type='submit';const no=el('button',null,'Abbrechen');no.type='button';no.onclick=()=>filters();
f.onsubmit=ev=>{ev.preventDefault();const op=os.value;const val=op==='between'?v1.value.trim()+'..'+v2.value.trim():(op==='empty'||op==='notempty'?'1':v1.value.trim());
if(!val||val==='..')return;st['f.'+cs.value+'.'+op]=val;limit=200;filters();load()};
f.append(cs,os,v1,sep,v2,ok,no);box.append(f);sync();v1.focus()}
function facets(list){const box=$('facets');box.replaceChildren();facetKeys=new Set((list||[]).map(f=>f.key));
for(const f of list||[]){const k='f.'+f.key+'.eq',sel=st[k]||'',g=el('div','facet');g.setAttribute('role','group');g.setAttribute('aria-label',f.label);
g.append(el('span','k',f.label));
const pick=v=>{const n={...st};if(v)n[k]=v;else delete n[k];go(n)};
if(f.values.length<=8){const all=el('button');all.type='button';all.append('alle ',el('span','n',f.total.toLocaleString('de-DE')));
all.setAttribute('aria-pressed',!sel);all.onclick=()=>pick('');g.append(all);
for(const [v,n] of f.values){const b=el('button');b.type='button';
if(cols.find(c=>c.key===f.key)?.kind==='status'&&v in LV)b.dataset.lv=LV[v];b.append(v,' ',el('span','n',n.toLocaleString('de-DE')));
b.setAttribute('aria-pressed',v.toLowerCase()===sel.toLowerCase());b.disabled=!n&&v.toLowerCase()!==sel.toLowerCase();b.onclick=()=>pick(v);g.append(b)}}
else{const s=el('select');s.setAttribute('aria-label',f.label);const o0=el('option',null,'alle ('+f.total.toLocaleString('de-DE')+')');o0.value='';s.append(o0);
for(const [v,n] of f.values){const o=el('option',null,v+' ('+n.toLocaleString('de-DE')+')');o.value=v;if(v.toLowerCase()===sel.toLowerCase())o.selected=true;s.append(o)}
s.onchange=()=>pick(s.value);g.append(s)}
box.append(g)}}
// Sicherheit der Zuordnung, absteigend: Signalbalken + Füllgrad + Wort (nicht Farbe allein).
const LV={'eindeutig':4,'wahrscheinlich':3,'unsicher':2,'möglich':1,'kein Treffer':0};
function badge(v){const b=el('span','badge',v);if(v in LV)b.dataset.lv=LV[v];return b}
function shopCell(r,col){const c=el('td','shopcell'),v=r[col.key],u=r[col.key+'_user'];if(v==null||v===''){c.textContent='–';return c}
if(!u){c.textContent=String(v);return c}
const a=el('a',null,String(v));a.href='/w/shop?u='+encodeURIComponent(u)+(st.days?'&days='+encodeURIComponent(st.days):'');
const x=el('a','ext','↗');x.href='https://store.bricklink.com/'+encodeURIComponent(u);x.target='_blank';x.rel='noopener noreferrer';
x.title='Shop auf BrickLink öffnen';x.setAttribute('aria-label',String(v)+' auf BrickLink öffnen');c.append(a,x);return c}
function spark(sp){if(!sp||!sp.points||sp.points.length<2)return null;
const ns='http://www.w3.org/2000/svg',w=240,h=40,pts=sp.points,t0=pts[0][0],t1=pts[pts.length-1][0],ys=pts.map(p=>p[1]),
lo=Math.min(...ys),hi=Math.max(...ys),pad=(hi-lo)*0.12||1,x=t=>2+(w-4)*(t-t0)/((t1-t0)||1),y=v=>h-3-(h-6)*(v-(lo-pad))/((hi+pad)-(lo-pad));
let d='M'+x(pts[0][0]).toFixed(1)+' '+y(pts[0][1]).toFixed(1);for(let i=1;i<pts.length;i++)d+='H'+x(pts[i][0]).toFixed(1)+'V'+y(pts[i][1]).toFixed(1);
const svg=document.createElementNS(ns,'svg'),mk=(n,a)=>{const q=document.createElementNS(ns,n);for(const k in a)q.setAttribute(k,a[k]);svg.append(q);return q};
svg.setAttribute('viewBox','0 0 '+w+' '+h);svg.setAttribute('class','spark');svg.setAttribute('role','img');
svg.setAttribute('aria-label',sp.label+': '+nf(ys[0],0)+' → '+nf(ys[ys.length-1],0)+' (min '+nf(lo,0)+', max '+nf(hi,0)+')');
mk('path',{class:'area',d:d+'V'+h+'H'+x(pts[0][0]).toFixed(1)+'Z'});mk('line',{class:'ref',x1:2,x2:w-2,y1:y(ys[0]).toFixed(1),y2:y(ys[0]).toFixed(1)});
mk('path',{class:'line',d});mk('circle',{class:'end',cx:x(pts[pts.length-1][0]).toFixed(1),cy:y(ys[ys.length-1]).toFixed(1),r:3});return svg}
// Statuszeile des Userscripts (Datenstand der Shopseite): ein Knoten, der das Neuzeichnen übersteht.
const snapNode=el('span');snapNode.id='snapstate';snapNode.setAttribute('aria-live','polite');
// Ausschnitt des Beziehungsgraphen: Mitte = dieses Teil, außen die stärksten Nachbarn (näher = stärker,
// größer = mehr gemeinsame Bestellungen, gefüllt = habt ihr). Jeder Knoten führt zu seiner Teilseite.
// Ausschnitt des Beziehungsgraphen auf der Teilseite: dieselbe Komponente wie /map (eingebettet,
// ohne Seitenleiste) — Bilder, im Lager/fehlt, Chance, Kantengewicht. Klick führt zur Teilseite des Knotens.
function egograph(g){const box=$('graph');if(!g||!g.nodes||!g.nodes.length){box.replaceChildren();box.hidden=true;return}box.hidden=false;
const pq=new URLSearchParams(location.search),shop=(document.getElementById('shop')||{}).value||'';
const qs2='type='+encodeURIComponent(pq.get('type')||'P')+'&no='+encodeURIComponent(pq.get('no')||'')+'&color='+encodeURIComponent(pq.get('color')||'0')+(shop?'&store='+encodeURIComponent(shop):'');
const cur=box.querySelector('iframe');if(cur&&cur.dataset.q===qs2)return;box.replaceChildren();
const ml=el('a','btn','In der Map öffnen →');ml.href='/map?'+qs2;ml.style.float='right';
const fr=el('iframe','mapembed');fr.src='/map?embed=1&'+qs2;fr.dataset.q=qs2;fr.loading='lazy';fr.title='Beziehungsgraph dieses Teils';
box.append(ml,el('div','label','Oft zusammen gekauft — Ausschnitt der Map (Klick auf ein Teil öffnet dessen Seite)'),fr)}
function crumbs(en){const nav=$('crumbs');nav.replaceChildren();nav.hidden=!en||!en.list;if(!en||!en.list)return;
const back=el('button','back','← zurück');back.type='button';
back.onclick=()=>{if(document.referrer.startsWith(location.origin+'/')&&history.length>1)history.back();else location.href=en.list};
const list=el('a',null,en.list_label||'Händler');list.href=en.list;nav.append(back,list,el('span',null,en.name));nav.lastChild.setAttribute('aria-current','page')}
function entity(en,tiles,sp){const box=$('entity');box.replaceChildren();crumbs(en);$('summary').hidden=!!en;
if(!en){box.hidden=true;delete box.dataset.snapshotUser;return}box.hidden=false;
const top=el('div','entity-top'),id=el('div','eid'),meta=el('p','meta');meta.append(el('span','cc',en.country),en.meta);
if(en.img){const im=el('img','eimg');im.src=en.img;im.alt='';im.referrerPolicy='no-referrer';im.onerror=()=>{im.remove()};id.append(im)}
const txt=el('div');txt.append(el('h1',null,en.name),meta);id.append(txt);
const acts=el('div','actions');if(en.external){const x=el('a','btn',en.ext_label||'auf BrickLink ↗');x.href=en.external;x.target='_blank';x.rel='noopener noreferrer';acts.append(x)}
top.append(id,acts);let gal=null;
if(en.gallery&&en.gallery.length){const g=el('div','gallery');gal=g;for(const x of en.gallery){const f=el('figure');const im=el('img');im.loading='lazy';
im.referrerPolicy='no-referrer';im.alt=x.title;im.src=x.img;im.onerror=()=>{im.style.visibility='hidden'};f.append(im,el('figcaption',null,x.title));g.append(f)}}const dl=el('dl','kpis');
for(const t of tiles||[]){const d=el('div'),dd=el('dd',null,t.kind==='text'?String(t.value??'–'):fmt(t.kind,t.value));if(t.detail)dd.append(el('small',null,t.detail));
d.append(el('dt',null,t.label),dd);dl.append(d)}
const svg=spark(sp);if(svg){const d=el('div','wide'),dd=el('dd');dd.append(svg);d.append(el('dt',null,sp.label),dd);dl.append(d)}
const asof=el('p','asof'+(en.stale?' stale':''));asof.append(en.stamp,snapNode);box.append(top);if(gal)box.append(gal);box.append(dl,asof);
if(en.snapshot){box.dataset.snapshotUser=en.snapshot.u;box.dataset.snapshotLast=en.snapshot.last||''}}
const nf=(v,d)=>v.toLocaleString('de-DE',{minimumFractionDigits:d,maximumFractionDigits:d});
const sym=()=>({EUR:'€',USD:'$',GBP:'£'})[cur]||cur;
const moneyf=v=>v==null?'–':(Math.abs(v)>=1000?nf(Math.round(v),0):Math.abs(v)<1&&v!==0?v.toLocaleString('de-DE',{minimumFractionDigits:2,maximumFractionDigits:4}):nf(v,2))+' '+sym();
function fmt(kind,v){if(v==null||v==='')return kind==='days'?'keine Nachfrage':'–';
switch(kind){case 'money':return moneyf(v);case 'int':return nf(Math.round(v),0);case 'pct':return (Math.abs(v)<10?v.toLocaleString('de-DE',{maximumFractionDigits:1}):nf(v,0))+' %';
case 'factor':return nf(v,2)+'×';case 'trend':return nf(v,2)+'×';
case 'days':return v>3650?'> 10 Jahre':nf(Math.round(v),0);case 'num':return typeof v==='number'?v.toLocaleString('de-DE',{maximumFractionDigits:1}):String(v);
default:return String(v)}}
function range(r){const ns='http://www.w3.org/2000/svg',w=130,h=18,svg=document.createElementNS(ns,'svg');
svg.setAttribute('width',w);svg.setAttribute('height',h);svg.setAttribute('role','img');
const mx=Math.max(r.mkt_p75||0,r.price||0,r.suggest||0)*1.12||1,x=v=>4+(w-8)*v/mx;
const add=(n,a)=>{const q=document.createElementNS(ns,n);for(const k in a)q.setAttribute(k,a[k]);svg.appendChild(q)};
add('line',{x1:4,x2:w-4,y1:9,y2:9,stroke:'var(--hair)','stroke-width':2,'stroke-linecap':'round'});
if(r.mkt_p25!=null)add('line',{x1:x(r.mkt_p25),x2:x(r.mkt_p75),y1:9,y2:9,stroke:'var(--track)','stroke-width':8,'stroke-linecap':'round'});
if(r.mkt_p50!=null)add('line',{x1:x(r.mkt_p50),x2:x(r.mkt_p50),y1:4,y2:14,stroke:'var(--s1)','stroke-width':2});
if(r.suggest!=null)add('circle',{cx:x(r.suggest),cy:9,r:4,fill:'none',stroke:'var(--ink-2)','stroke-width':1.5});
add('circle',{cx:x(r.price),cy:9,r:4.5,fill:'var(--ink)',stroke:'var(--surface)','stroke-width':2});
svg.setAttribute('aria-label','gezahlt '+moneyf(r.mkt_p25)+' bis '+moneyf(r.mkt_p75)+', Median '+moneyf(r.mkt_p50));return svg}
function item(r){const w=el('div'),t=el('div','t');const label=r.item_no+(r.name?' · '+r.name:'');
if(r.item_type&&r.item_no){const a=el('a',null,label);a.href='/w/teil?type='+encodeURIComponent(r.item_type)+'&no='+encodeURIComponent(r.item_no)+'&color='+encodeURIComponent(r.color_id??0);t.append(a)}else t.textContent=label;
const sub=[r.color&&r.color!=='(Not Applicable)'?r.color:null,r.cond==='N'?'neu':r.cond==='U'?'gebraucht':null,r.shop].filter(Boolean).join(' · ');
w.append(t);if(sub)w.append(el('div','s',sub));return w}
function controls(){const box=$('controls');box.replaceChildren();
for(const c of spec.controls){if(c.views&&!c.views.includes(st.view))continue;if(c.kind==='hidden')continue;let node;
if(c.kind==='segments'){node=el('div','seg');node.setAttribute('role','group');node.setAttribute('aria-label',c.label);
for(const [v,l] of c.options){const b=el('button',v===st[c.key]?'on':'',l);b.type='button';b.setAttribute('aria-pressed',v===st[c.key]);
b.onclick=()=>{const n={...st,[c.key]:v};delete n.sort;delete n.dir;if(detail)delete n[detail];for(const k in n)if(k.startsWith('f.'))delete n[k];go(n)};node.append(b)}box.append(node);continue}
const lab=el('label',null,c.label);
if(c.kind==='select'){node=el('select');for(const [v,l] of c.options){const o=el('option',null,l);o.value=v;if(v===st[c.key])o.selected=true;node.append(o)}
node.onchange=()=>{go({...st,[c.key]:node.value})}}
else{node=el('input');node.type=c.kind==='number'?'number':'search';node.id='c-'+c.key;node.value=st[c.key];if(c.min!=null)node.min=c.min;if(c.max!=null)node.max=c.max;
node.placeholder=c.placeholder||(c.default==null?'automatisch':'');node.oninput=()=>{st[c.key]=node.value;limit=200;clearTimeout(timer);timer=setTimeout(load,c.kind==='search'?350:600)}}
lab.append(node);box.append(lab)}}
function linkCell(r,col){const c=el('td'),v=r[col.key],href=r[col.key+'_url'];if(v==null||v===''||!href){c.textContent=v==null||v===''?'–':String(v);return c}
const a=el('a',null,String(v));a.href=href;if(/^https?:/.test(href)){a.target='_blank';a.rel='noopener noreferrer'}
else if(href.startsWith('/w/'+spec.name+'?')){const u=new URL(href,location.origin);a.href='?'+new URLSearchParams({...Object.fromEntries(qs()),...Object.fromEntries(u.searchParams)}).toString();
a.onclick=ev=>{if(ev.metaKey||ev.ctrlKey||ev.shiftKey)return;ev.preventDefault();go({...st,...Object.fromEntries(u.searchParams)})}}
c.append(a);return c}
// Gestapelte Säulen je Tag aus JSON {title, kind, days, series:[[Name, Farbe, Werte]], total, extra} — gebaut wie
// ui.stacked_columns (≤ 24 px, 2 px Lücke, 4 px gerundetes Ende, Haarlinien-Raster, Tooltip je Säule), nur DOM-Knoten und textContent.
function chart(c){const b=$('chart');b.replaceChildren();b.hidden=!c;if(!c)return;b.append(el('div','sub',c.title));
const lg=el('div','clegend');for(const [n,col] of c.series){const s=el('span'),k=el('em');k.style.background=col;s.append(k,document.createTextNode(n));lg.append(s)}
b.append(lg);const ns='http://www.w3.org/2000/svg',w=560,h=190,L=44,R=8,T=10,B=24,pw=w-L-R,ph=h-T-B,n=c.days.length,f=v=>fmt(c.kind,v),
tot=c.days.map((_d,i)=>c.series.reduce((a,s)=>a+s[2][i],0)),mx=Math.max(1,...tot),m=10**Math.floor(Math.log10(mx/5)),
st=[1,2,2.5,5,10].map(s=>s*m).find(v=>v>=mx/5),top=st*Math.ceil(mx/st),y=v=>T+ph-ph*v/top,band=pw/Math.max(1,n),bw=Math.min(24,band*.62),
svg=document.createElementNS(ns,'svg'),mk=(p,nm,a,t)=>{const q=document.createElementNS(ns,nm);for(const k in a)q.setAttribute(k,a[k]);if(t!=null)q.textContent=t;p.append(q);return q},
P=v=>v.toFixed(1);svg.setAttribute('viewBox','0 0 '+w+' '+h);svg.setAttribute('class','chart');svg.setAttribute('role','img');svg.setAttribute('aria-label',c.title);
const g=mk(svg,'g',{class:'grid'});for(let i=0;i*st<=top+1e-9;i++){const v=i*st;mk(g,'line',{x1:L,x2:w-R,y1:P(y(v)),y2:P(y(v))});mk(g,'text',{x:L-6,y:P(y(v)+4),'text-anchor':'end'},f(v))}
c.days.forEach((d,i)=>{const x=L+band*i+(band-bw)/2,col=mk(svg,'g',{class:'col'}),segs=c.series.filter(s=>s[2][i]>0);let base=T+ph;
segs.forEach((s,j)=>{const hg=ph*s[2][i]/top,y0=base-hg,y1=base-(j?2:0);base-=hg;if(y1-y0<.5)return;
const r=j===segs.length-1&&y1-y0>4?4:0;mk(col,'path',{fill:s[1],d:r?'M'+P(x)+','+P(y1)+' V'+P(y0+r)+' Q'+P(x)+','+P(y0)+' '+P(x+r)+','+P(y0)+' H'+P(x+bw-r)+
' Q'+P(x+bw)+','+P(y0)+' '+P(x+bw)+','+P(y0+r)+' V'+P(y1)+' Z':'M'+P(x)+','+P(y1)+' V'+P(y0)+' H'+P(x+bw)+' V'+P(y1)+' Z'})});
const rows=c.series.map(s=>[s[0],f(s[2][i]),s[1]]).concat([[c.total,f(tot[i]),null]],(c.extra||[])[i]||[]);
mk(svg,'rect',{class:'hit',tabindex:0,x:P(L+band*i),y:T,width:P(band),height:ph,'data-tip':JSON.stringify({t:d,r:rows})});
if(n<=8||i%Math.max(1,Math.floor(n/7))===0||i===n-1)mk(svg,'text',{x:P(L+band*i+band/2),y:h-6,'text-anchor':'middle'},d.slice(8,10)+'.'+d.slice(5,7)+'.')});
mk(svg,'line',{class:'base',x1:L,x2:w-R,y1:T+ph,y2:T+ph});b.append(svg);if(window.tips)window.tips(b)}
function extra(xs){const box=$('extra');box.replaceChildren();for(const x of (Array.isArray(xs)?xs:xs?[xs]:[]))extraOne(box,x)}
function extraOne(box,x){if(!x||!x.rows)return;box.append(el('h2',null,x.title));
const t=el('table'),h=el('tr');for(const col of x.columns)h.append(el('th',['text','link','item'].includes(col.kind)?'':'n',col.label));
const th=el('thead');th.append(h);t.append(th);const tb=el('tbody');
for(const r of x.rows){const tr=el('tr');for(const col of x.columns){tr.append(cell(r,col))}tb.append(tr)}
t.append(tb);const w=el('div','scroll');w.append(t);box.append(w);if(!x.rows.length)box.append(el('p','note','Keine.'))}
function nav(href){const u=new URL(href,location.origin);
if(u.pathname==='/w/'+spec.name)go({...st,...Object.fromEntries(u.searchParams)});else location.href=href}
function thumbs(r,col){const c=el('td','thumbs'),list=r[col.key]||[];
for(const x of list){const im=el('img');im.loading='lazy';im.referrerPolicy='no-referrer';im.alt='';im.src=x.img;im.title=x.title;
im.onerror=()=>{im.style.visibility='hidden'};c.append(im)}
if((r.lots||0)>list.length)c.append(el('span','more','+'+((r.lots||0)-list.length)));return c}
function cell(r,col){const v=r[col.key];if(col.kind==='thumbs')return thumbs(r,col);
if(col.kind==='link')return linkCell(r,col);if(col.kind==='shop')return shopCell(r,col);
if(col.kind==='status'){const c=el('td');if(v)c.append(badge(v));else c.textContent='–';return c}
if(col.kind==='range'){const c=el('td');c.append(range(r));return c}
const c=el('td',col.kind==='text'?(col.key==='partner'?'wrap':''):'n',fmt(col.kind,v));
if(col.kind==='trend'&&v!=null)c.classList.add('trend',v>=1?'up':'down');return c}
function render(res){cur=res.currency||cur;cols=res.columns;detail=res.detail||null;
let gone=false;if(!(detail&&st[detail]))for(const k of Object.keys(st))if(k.startsWith('f.')&&!cols.some(c=>c.key===k.split('.')[1])){delete st[k];gone=true}
if(gone){const q=new URLSearchParams();for(const k in st)if(st[k]!=='')q.set(k,st[k]);history.replaceState(null,'','?'+q.toString())}
facets(res.facets);filters();entity(res.entity,res.summary,res.spark);egograph(res.graph);const sum=$('summary');sum.replaceChildren();
for(const t of res.summary||[]){const c=el('div','card tile');c.append(el('div','label',t.label),el('div','value',t.kind==='text'?String(t.value):fmt(t.kind,t.value)));
if(t.detail)c.append(el('div','detail',t.detail));sum.append(c)}
const head=$('head'),body=$('body');head.replaceChildren();body.replaceChildren();const tr=el('tr');
for(const col of res.columns){const th=el('th',(['item','text','range','link','shop','status'].includes(col.kind)?'':'n')+(col.sort?' sort':''),col.label);
if(col.kind==='item')tr.append(el('th'));
if(col.sort){th.tabIndex=0;if(res.sort===col.key)th.setAttribute('aria-sort',res.dir==='asc'?'ascending':'descending');
const go=()=>{st.dir=(res.sort===col.key&&res.dir==='desc')?'asc':'desc';st.sort=col.key;load()};th.onclick=go;th.onkeydown=e=>{if(e.key==='Enter')go()}}
tr.append(th)}head.append(tr);
const frag=document.createDocumentFragment();
for(const r of res.rows){const row=el('tr');for(const col of res.columns){const v=r[col.key];
if(col.kind==='item'){const ci=el('td','img');if(r.img){const im=el('img','th');im.loading='lazy';im.referrerPolicy='no-referrer';im.alt='';im.src=r.img;
im.onerror=()=>{im.style.visibility='hidden'};ci.append(im)}row.append(ci);const cp=el('td','part');cp.append(item(r));row.append(cp);continue}
row.append(cell(r,col))}
// Ganze Zeile anklickbar, wenn das Werkzeug ein Ziel nennt (Bestellung, Teil …); Links in der Zeile bleiben Links.
if(r.row_url){row.classList.add('rowlink');row.tabIndex=0;
row.onclick=ev=>{if(ev.target.closest('a,button')||getSelection().toString())return;nav(r.row_url)};
row.onkeydown=ev=>{if(ev.key==='Enter')nav(r.row_url)}}
frag.append(row)}
body.append(frag);
$('count').textContent=res.total.toLocaleString('de-DE')+' Treffer'+(res.total>res.rows.length?' · erste '+res.rows.length.toLocaleString('de-DE')+' gezeigt':'');
$('more').hidden=res.total<=res.rows.length;$('note').textContent=res.note||'';$('basis').textContent=res.basis||'';
const ex=$('export');ex.hidden=!res.export;if(res.export){ex.textContent=res.export.label;
const q=qs();q.delete('limit');ex.href=res.export.href+'?'+q.toString();ex.setAttribute('download',res.name+'-wanted-list.xml')}
extra(res.extra);chart(res.chart);const bk=$('back');bk.hidden=!(detail&&st[detail]);
bk.onclick=()=>{const n={...st};delete n[detail];go(n)};
$('empty').hidden=res.rows.length>0;
for(const k in res.auto||{}){const i=$('c-'+k);if(i&&i.value===''){i.placeholder='auto: '+nf(res.auto[k],0);i.title='aus euren Daten abgeleitet — Wert eintragen, um ihn zu überschreiben'}}}
async function load(){const my=++seq,q=qs();
history.replaceState(null,'','?'+q.toString());q.set('limit',limit);$('count').textContent='lädt …';$('table').setAttribute('aria-busy','true');
try{const r=await fetch('/api/tools/'+spec.name+'?'+q.toString());if(!r.ok)throw new Error(await r.text());const res=await r.json();if(my===seq)render(res)}
catch(err){if(my===seq){$('count').textContent='Fehler: '+String(err.message||err).slice(0,300)}}
finally{if(my===seq)$('table').removeAttribute('aria-busy')}}
$('more').onclick=()=>{limit+=200;load()};
// Das Userscript meldet einen neuen Datenstand der Shopseite → neu laden.
document.addEventListener('bricklink:snapshot',()=>load());controls();load()})();
"""


def tool_page(spec: dict[str, Any], nav: Nav) -> bytes:
    """Leere Hülle; Bedienelemente und Daten baut das Skript aus spec und /api/tools/<name>."""
    data = json.dumps(spec, ensure_ascii=False, default=str).replace("</", "<\\/")
    body = (
        f"<p class=question>{e(spec.get('question'))}"
        + (" <span class=stamp>· gilt für alle Shops (nur Marktdaten)</span>" if nav.get("shop") and not spec.get("shop") else "")
        + "</p>"
        "<button id=back class=back type=button hidden>← zurück zur Liste</button>"
        "<nav id=crumbs class=crumbs aria-label=Pfad hidden></nav>"
        "<section id=entity class='card entity' hidden></section><section id=graph class='card graphbox' hidden></section>"
        "<div id=summary class='grid tiles'></div><section id=chart class=card hidden></section>"
        "<section class=card><div id=controls class=controls></div><div id=facets class=facets></div><div id=filters class=filters></div>"
        "<div class=scroll><table id=table><thead id=head></thead><tbody id=body></tbody></table></div>"
        "<p id=empty class=note hidden>Nichts gefunden — Vorgaben lockern oder Suche ändern.</p>"
        "<p><span id=count class=count></span> <button id=more type=button hidden>200 weitere</button> <a id=export class=btn hidden></a></p>"
        "<div id=extra></div><p id=note class=note></p><p id=basis class=note></p></section>"
        f"<script type=application/json id=spec>{data}</script>"
    )
    # Versteckte Werkzeuge (Shopseite) bringen ihren eigenen Kopf mit (Entität), kein zweites h1.
    return page(spec["title"], body, nav, f"/w/{spec['name']}", script=f"<script>{TOOL_JS}</script>", wide=True,
                head=not spec.get("hidden"))

# ── Diagramme ────────────────────────────────────────────────────────────────


def _nice_max(v: float) -> float:
    if v <= 0:
        return 1.0
    mag = 10 ** (len(str(int(v))) - 1)
    for step in (1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if step * mag >= v:
            return step * mag
    return 10 * mag


def _tick(v: float) -> str:
    return f"{v / 1000:g} Tsd." if v >= 10000 else num(int(v))


def _tip(title: str, rows: list[tuple[str, str, str | None]]) -> str:
    return e(json.dumps({"t": title, "r": rows}, ensure_ascii=False))


def stacked_columns(days: list[str], series: list[tuple[str, str, list[float]]], cap: float | None, cap_label: str = "") -> str:
    """Gestapelte Säulen je Tag (≤ 24 px, 2 px Flächenlücke, 4 px gerundetes Datenende, gerade
    an der Basislinie), Haarlinien-Raster, optionaler Deckel als Referenzlinie, Tooltip je Säule."""
    w, h, left, right, top, bottom = 560, 190, 44, 8, 10, 24
    pw, ph = w - left - right, h - top - bottom
    totals = [sum(s[2][i] for s in series) for i in range(len(days))]
    ymax = _nice_max(max([cap or 0, *totals, 1]))
    y = lambda v: top + ph - ph * (v / ymax)  # noqa: E731
    band = pw / max(1, len(days))
    bw = min(24.0, band * 0.62)
    out = [f'<svg class=chart viewBox="0 0 {w} {h}" role="img" aria-label="Säulendiagramm">']
    out.append("<g class=grid>")
    for i in range(5):
        v = ymax * i / 4
        out.append(f'<line x1="{left}" x2="{w - right}" y1="{y(v):.1f}" y2="{y(v):.1f}"/><text x="{left - 6}" y="{y(v) + 4:.1f}" text-anchor="end">{_tick(v)}</text>')
    out.append("</g>")
    if cap:
        out.append(f'<line x1="{left}" x2="{w - right}" y1="{y(cap):.1f}" y2="{y(cap):.1f}" stroke="var(--ink-2)" stroke-width="1"/>'
                   f'<text x="{w - right}" y="{y(cap) - 5:.1f}" text-anchor="end">{e(cap_label)}</text>')
    for i, day in enumerate(days):
        x = left + band * i + (band - bw) / 2
        base = top + ph
        segs = [(name, color, vals[i]) for name, color, vals in series if vals[i] > 0]
        out.append('<g class=col>')
        for j, (name, color, v) in enumerate(segs):
            hgt = ph * v / ymax
            gap = 2 if j > 0 else 0
            y0, y1 = base - hgt, base - gap
            if y1 - y0 < 0.5:
                base -= hgt
                continue
            if j == len(segs) - 1 and y1 - y0 > 4:
                r = 4
                out.append(f'<path fill="{color}" d="M{x:.1f},{y1:.1f} V{y0 + r:.1f} Q{x:.1f},{y0:.1f} {x + r:.1f},{y0:.1f} '
                           f'H{x + bw - r:.1f} Q{x + bw:.1f},{y0:.1f} {x + bw:.1f},{y0 + r:.1f} V{y1:.1f} Z"/>')
            else:
                out.append(f'<path fill="{color}" d="M{x:.1f},{y1:.1f} V{y0:.1f} H{x + bw:.1f} V{y1:.1f} Z"/>')
            base -= hgt
        out.append("</g>")
        rows = [(name, num(int(vals[i])), color) for name, color, vals in series] + [("Summe", num(int(totals[i])), None)]
        out.append(f'<rect class=hit tabindex=0 x="{left + band * i:.1f}" y="{top}" width="{band:.1f}" height="{ph}" data-tip="{_tip(day, rows)}"/>')
        if len(days) <= 8 or i % max(1, len(days) // 7) == 0 or i == len(days) - 1:
            out.append(f'<text x="{left + band * i + band / 2:.1f}" y="{h - 6}" text-anchor="middle">{e(day[8:10])}.{e(day[5:7])}.</text>')
    out.append(f'<line class=base x1="{left}" x2="{w - right}" y1="{top + ph}" y2="{top + ph}"/></svg>')
    return "".join(out)


def progress_line(points: list[tuple[str, float]], target: float, unit: str) -> str:
    """Kumulativer Fortschritt über die Tage: 2-px-Linie, 10-%-Fläche, Endpunkt mit Wert,
    Ziel als Referenzlinie. Tooltip je Punkt."""
    w, h, left, right, top, bottom = 560, 190, 52, 70, 12, 24
    pw, ph = w - left - right, h - top - bottom
    ymax = _nice_max(target)
    y = lambda v: top + ph - ph * (v / ymax)  # noqa: E731
    n = len(points)
    x = (lambda i: left + pw * i / (n - 1)) if n > 1 else (lambda i: left + pw / 2)
    out = [f'<svg class=chart viewBox="0 0 {w} {h}" role="img" aria-label="Fortschritt">', "<g class=grid>"]
    for i in range(5):
        v = ymax * i / 4
        out.append(f'<line x1="{left}" x2="{w - right}" y1="{y(v):.1f}" y2="{y(v):.1f}"/><text x="{left - 6}" y="{y(v) + 4:.1f}" text-anchor="end">{e(compact(v))}</text>')
    out.append("</g>")
    out.append(f'<line x1="{left}" x2="{w - right}" y1="{y(target):.1f}" y2="{y(target):.1f}" stroke="var(--ink-2)" stroke-width="1"/>'
               f'<text x="{w - right + 6}" y="{y(target) + 4:.1f}">Ziel {e(compact(target))}</text>')
    if points:
        pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, (_d, v) in enumerate(points))
        if n > 1:
            area = f"{x(0):.1f},{top + ph} {pts} {x(n - 1):.1f},{top + ph}"
            out.append(f'<polygon points="{area}" fill="var(--wash)"/>')
            out.append(f'<polyline points="{pts}" fill="none" stroke="var(--s1)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>')
        lx, ly = x(n - 1), y(points[-1][1])
        out.append(f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="4.5" fill="var(--s1)" stroke="var(--surface)" stroke-width="2"/>')
        out.append(f'<text x="{lx + 8:.1f}" y="{ly + 4:.1f}" style="fill:var(--ink);font-weight:600">{e(compact(points[-1][1]))}</text>')
        for i, (d, v) in enumerate(points):
            band = pw / max(1, n)
            out.append(f'<rect class=hit tabindex=0 x="{x(i) - band / 2:.1f}" y="{top}" width="{band:.1f}" height="{ph}" '
                       f'data-tip="{_tip(d, [(unit, num(int(v)), "var(--s1)"), ("vom Ziel", f"{100 * v / target:.1f} %".replace(".", ","), None)])}"/>')
        first, last = points[0][0], points[-1][0]
        out.append(f'<text x="{x(0):.1f}" y="{h - 6}" text-anchor="{"start" if n > 1 else "middle"}">{e(first[8:10])}.{e(first[5:7])}.</text>')
        if n > 1:
            out.append(f'<text x="{x(n - 1):.1f}" y="{h - 6}" text-anchor="end">{e(last[8:10])}.{e(last[5:7])}.</text>')
    out.append(f'<line class=base x1="{left}" x2="{w - right}" y1="{top + ph}" y2="{top + ph}"/></svg>')
    return "".join(out)


def bar(value: float, total: float) -> str:
    pct = max(0.0, min(100.0, 100.0 * value / total)) if total else 0.0
    return f'<div class=bar><span style="width:{pct:.1f}%"></span></div>'


def _secs(v: float | None) -> str:
    if not v:
        return "–"
    return f"{round(v)} s" if v < 120 else f"{v / 60:.0f} min"


def _ago(ts: Any, now: float) -> str:
    if not ts:
        return "–"
    mins = (now - float(ts)) / 60
    if mins < 2:
        return "gerade eben"
    return f"vor {mins:.0f} min" if mins < 120 else f"vor {mins / 60:.1f} h".replace(".", ",")


def fmt(kind: str, v: Any, cur: str = "EUR") -> str:
    """Wie fmt() im Werkzeug-Skript, für serverseitige Listen."""
    if v is None or v == "":
        return "keine Nachfrage" if kind == "days" else "–"
    if kind == "money":
        return money(v, cur)
    if kind == "int":
        return num(int(round(v)))
    if kind == "pct":
        return f"{v:.1f} %".replace(".", ",").replace(",0 %", " %") if abs(v) < 10 else f"{num(int(round(v)))} %"
    if kind in ("factor", "trend"):
        return f"{v:.2f}×".replace(".", ",")
    if kind == "days":
        return "> 10 Jahre" if v > 3650 else f"{num(int(round(v)))} Tage"
    if kind == "num" and isinstance(v, float):
        return f"{v:,.1f}".replace(",", " ").replace(".", ",").replace(" ", ".")
    return str(v)


def _problems(status: dict[str, Any]) -> str:
    return "".join(f'<div class=problem><span class="state critical"><i aria-hidden=true>✕</i></span><span>{e(p)}</span></div>'
                   for p in status["problems"])


def _state_pill(status: dict[str, Any], now: float) -> str:
    runs = status.get("recent_runs", [])
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    finished = max((r["started"] + r["seconds"] for r in runs if r["day"] == today and r.get("ok")), default=None)
    if not status["healthy"]:
        state = '<span class="state critical"><i aria-hidden=true>✕</i>Handlungsbedarf</span>'
    elif status.get("running"):
        state = '<span class="state warning"><i aria-hidden=true>…</i>Tageslauf läuft</span>'
    else:
        state = '<span class="state good"><i aria-hidden=true>✓</i>Alles aktuell</span>'
    when = f"Tageslauf heute fertig {time.strftime('%H:%M', time.gmtime(finished))} UTC" if finished else \
        f"Tageslauf ab {status['schedule']['run_hour_utc']}:00 UTC"
    return f"<div class=pill>{state}<span>{e(when)}</span></div>"


def _card(res: dict[str, Any], href: str, cur: str) -> str:
    """Eine Handlungsliste der Übersicht: Kennzahlen des Werkzeugs, die ersten Zeilen nach seiner
    Hauptgröße, Link zur vollen Liste."""
    cols = {c["key"]: c for c in res.get("columns", [])}
    main = cols.get(res.get("sort") or "", {"key": "", "kind": "num", "label": ""})
    figures = " · ".join(f"{fmt(t['kind'], t['value'], cur) if t.get('kind') != 'text' else t['value']} {t['label']}"
                         for t in (res.get("summary") or [])[:2])
    rows = []
    for r in res.get("rows") or []:
        name = html.unescape(str(r.get("name") or ""))
        sub = " · ".join(x for x in (r.get("color") if r.get("color") != "(Not Applicable)" else None,
                                      {"N": "neu", "U": "gebraucht"}.get(r.get("cond") or ""), r.get("shop")) if x)
        rows.append(
            f"<div class=row><div class=who>{thumb(r.get('img'))}<div><div class=t>{e(r.get('item_no'))}{' · ' + e(name) if name else ''}</div>"
            f"<div class=s>{e(sub)}</div></div></div><div class=v>{e(fmt(main['kind'], r.get(main['key']), cur))}</div></div>"
        )
    return (
        f"<section class=card><h2>{e(res['title'])}</h2><p class=sub>{e(figures)}</p>"
        + (f"<div class=sub style='margin:0;text-align:right'>{e(main.get('label'))}</div><div class=list>{''.join(rows)}</div>"
           if rows else "<p class=note>Gerade nichts — oder noch zu wenig Daten.</p>")
        + f"<a class=more href='{e(href)}'>Alle ansehen →</a></section>"
    )


def overview(status: dict[str, Any], ov: dict[str, Any], cards: list[tuple[dict[str, Any], str]], cov: dict[str, Any],
             nav: Nav, stores: list[str], sync_minutes: int) -> bytes:
    now = time.time()
    shop = ov.get("shop") or {}
    cur = shop.get("currency", "EUR")
    stock = ov.get("stock") or {}

    r30, prev = shop.get("revenue_30"), shop.get("revenue_prev")
    if r30 is not None and prev:
        ch = (r30 - prev) / prev * 100
        delta = (f'<span class="delta {"up" if ch >= 0 else "down"}">{"▲" if ch >= 0 else "▼"} {abs(ch):.0f} % '
                 f"ggü. den 30 Tagen davor ({e(money(prev, cur))})</span>")
    else:
        delta = "<span class=sub>kein Vergleichszeitraum</span>"
    weekly = shop.get("weekly") or []
    chart = stacked_columns([w[0] for w in weekly], [("Umsatz", "var(--s1)", [w[1] for w in weekly])], None) if weekly else ""
    shops = dict(nav.get("shops") or []).get(nav.get("shop") or "") or (" und ".join(stores) if len(stores) <= 2 else f"{len(stores)} Shops")
    revenue = (
        f"<section class=card><div class=sub style='margin:0'>Umsatz letzte 30 Tage · {e(shops)}, Warenwert</div>"
        f"<div class=hero>{e(money(r30, cur))}</div>{delta}"
        f"<p class=sub style='margin-top:6px'>{num(shop.get('orders_30') or 0)} Bestellungen · Ø {e(money(shop.get('avg_order'), cur))} je Bestellung</p>"
        f"<div class=sub style='margin:10px 0 2px'>Umsatz je Woche, letzte {len(weekly)} Wochen</div>{chart}</section>"
    )
    dead = ov.get("dead") or {}
    dead_share = (dead.get("value") or 0) / stock["value"] * 100 if stock.get("value") else None
    tiles = (
        "<div class=stack>"
        f"<div class='card tile'><div class=label>Lagerwert zu Listenpreisen</div><div class=value>{e(money(stock.get('value'), cur))}</div>"
        f"<div class=detail>{num(stock.get('lots') or 0)} Lots · {num(stock.get('units') or 0)} Teile</div></div>"
        f"<div class='card tile'><div class=label>davon {e(dead.get('label') or 'Ladenhüter')}</div><div class=value>{e(money(dead.get('value'), cur))}</div>"
        f"<div class=detail>{(f'{dead_share:.0f} % des Lagers · ' if dead_share is not None else '')}{num(dead.get('lots') or 0)} Lots, "
        f"{e(dead.get('rule') or '')}</div></div>"
        f"<div class='card tile'><div class=label>Einstand erfasst</div><div class=value>{e(money(stock.get('cost'), cur))}</div>"
        f"<div class=detail>bei {num(stock.get('lots_with_cost') or 0)} von {num(stock.get('lots') or 0)} Lots</div></div>"
        "</div>"
    )
    todo = "<div class='grid four'>" + "".join(_card(res, href, cur) for res, href in cards) + "</div>"

    sync = status.get("shop_sync") or {}
    tokens = [f"{st['label']}: Web-Token läuft in {30 - st['web_token_age_days']:.0f} Tagen ab"
              for st in status["stores"] if st.get("web_token_age_days") is not None and st["web_token_age_days"] >= 23]
    pct = cov.get("value_pct")
    data = (
        "<section class=card><div class=strip>"
        f"<div><div class=label>Einzelverkäufe im Ledger</div><div class=value>{(str(pct).replace('.', ',') + ' % des Marktumsatzes') if pct is not None else '–'}</div>"
        f"{bar(pct or 0, 100)}</div>"
        f"<div><div class=label>Eigene Shops abgeglichen</div><div class=value>{'✓ ' if sync.get('ok') else ''}{e(_ago(sync.get('at'), now))}</div>"
        f"<div class=sub style='margin:0'>{e(' · '.join(tokens)) if tokens else f'Bestellungen und Lager alle {sync_minutes} Min'}</div></div>"
        "</div><a class=more href='/system'>Sync und Technik →</a></section>"
    )
    body = (f"<div>{_problems(status)}</div>" if status["problems"] else "") + f"<div class='grid lead'>{revenue}{tiles}</div>{todo}{data}"
    stamp = time.strftime("%d.%m.%Y %H:%M UTC", time.gmtime(now))
    return page("Übersicht", _state_pill(status, now) + body, nav, "/", stamp)


def dashboard(status: dict[str, Any], cov: dict[str, Any], nav: Nav) -> bytes:
    """System: nur, was sich ändert oder kaputt sein kann — Zustand, Kontingent, Ledger-Fortschritt,
    Abgleich, Läufe, Warteschlange."""
    now = time.time()
    pg = status["priceguide"]
    sales = pg.get("sales") or {}
    hist = status.get("history") or {}
    runs = status.get("recent_runs", [])
    # Nur der jüngste offene Lauf läuft wirklich, und nur wenn die Sperre gehalten wird; ältere
    # offene Läufe wurden abgebrochen (Neustart, kill).
    live_id = next((i for i, r in enumerate(runs) if r["running"]), None) if status.get("running") else None
    for i, r in enumerate(runs):
        r["state"] = "läuft" if i == live_id else ("abgebrochen" if r["running"] else ("ok" if r["ok"] else "Fehler"))

    problems = _problems(status)
    for name, job in status["jobs"].items():
        if not job["last_run_ok"] and job["last_detail"].get("error"):
            problems += (f'<div class=problem><span class="state warning"><i aria-hidden=true>!</i></span>'
                         f'<span>{e(name)}: {e(job["last_detail"]["error"])[:400]}</span></div>')
    if status["waiting"]:
        problems += (f'<div class=problem style="border-left-color:var(--warning)"><span class="state warning"><i aria-hidden=true>!</i></span>'
                     f'<span>Wartet auf ersten Lauf: {e(", ".join(status["waiting"]))}</span></div>')

    lines = sum((h.get("lines") or 0) for h in hist.get("ledger", []))
    sp = status.get("sets") or {}
    pct = cov.get("value_pct")
    tiles = [
        ("Einzelverkäufe im Ledger", f"{str(pct).replace('.', ',')} %" if pct is not None else "–",
         f"des Marktumsatzes · {compact(cov.get('targets_done') or 0)} von {compact(cov.get('targets') or 0)} Zielen", (pct or 0, 100)),
        ("Erstdurchlauf", f"noch ~{num(round(sales.get('days_left') or 0))} Tage" if sales.get("days_left") else "fertig",
         f"{compact(lines)} Verkaufszeilen seit Start", None),
        ("Set-Inhalte", compact(sp.get("fetched_total") or 0), f"noch {num(sp.get('open') or 0)} Sets offen" if sp else "noch kein Lauf", None),
    ]
    tile_html = "".join(
        f'<div class="card tile"><div class=label>{e(label)}</div><div class=value>{e(value)}</div>'
        f'<div class=detail>{e(detail)}</div>{bar(*meter) if meter else ""}</div>'
        for label, value, detail, meter in tiles
    )

    quota = hist.get("quota") or []
    days = sorted({q["day"] for q in quota})
    charts = []
    for st in status["stores"]:
        if not st["api"]:
            continue
        by_day = {q["day"]: q for q in quota if q["store"] == st["slug"]}
        bg = [float((by_day.get(d) or {}).get("background", 0)) for d in days]
        mcp = [float((by_day.get(d) or {}).get("interactive", 0)) for d in days]
        cap = st.get("api_cap") or st["api_budget"]
        charts.append(
            f"<div><div class=sub style='margin:0 0 4px'><strong style='color:var(--ink)'>{e(st['label'])}</strong> · heute "
            f"{num(st['api_used_today'])} von {num(cap)}</div>"
            + (stacked_columns(days, [("Hintergrund-Jobs", "var(--s1)", bg), ("MCP (interaktiv)", "var(--s2)", mcp)], cap, f"Deckel {num(cap)}")
               if days else "<p class=note>Noch keine Buchungen.</p>")
            + "</div>"
        )
    quota_card = (
        "<section class=card><h2>Store-API-Kontingent je BrickLink-Tag</h2>"
        "<p class=sub>Ein Zähler je Konto, Tageswechsel 06:00 UTC.</p>"
        "<div class=legend><span><b style='background:var(--s1)'></b>Hintergrund-Jobs</span><span><b style='background:var(--s2)'></b>MCP (interaktiv)</span></div>"
        f"<div class=small-multiples>{''.join(charts)}</div></section>"
    )
    pts = sorted({h["day"]: float(h["fetched_total"]) for h in hist.get("ledger", [])}.items())
    target = float(sales.get("targets") or 0)
    ledger_card = (
        "<section class=card><h2>Einzelverkäufe: abgefragte Ziele</h2>"
        f"<p class=sub>Eigenes Sortiment zuerst, dann der Markt nach {e({'revenue': 'Umsatz', 'units': 'Stückzahl', 'sales': 'Verkäufen'}.get(pg.get('sales_order'), pg.get('sales_order')))}.</p>"
        + (progress_line(pts, target, "Ziele") if pts and target else "<p class=note>Noch kein Lauf.</p>")
        + "</section>"
    )

    sync = status.get("shop_sync") or {}
    backup = status.get("state_backup") or {}
    sources = status.get("shop_sources") or {}
    detail = status["jobs"].get("shops", {}).get("last_detail") or {}
    shop_rows = []
    for st in status["stores"]:
        d = detail.get(st["slug"]) if isinstance(detail.get(st["slug"]), dict) else {}
        src = {"web": "Web-Export", "api": "Store API (ohne Web-Token)"}.get(sources.get(st["slug"]) or d.get("source"), "–")
        age = st.get("web_token_age_days")
        token = "fehlt" if not st["web"] else (f"{num(int(age))} von 30 Tagen" if age is not None else "?")
        shop_rows.append([st["label"], _ago(st.get("synced_at"), now), src, token])
    sync_card = table(
        "Shops und Abgleich", ["Shop", "Abgeglichen", "Quelle", "Web-Token im Dienst"], shop_rows,
        f"Abgleich alle {status['schedule'].get('shop_sync_minutes', '–')} Min · letzter "
        + ("✓ " if sync.get("ok") else "✕ " if sync else "") + _ago(sync.get("at"), now)
        + f" · Sicherung state.db {_ago(backup.get('at'), now)}",
    )
    runs_card = table(
        "Letzte Läufe", ["Job", "Start (UTC)", "Dauer", "Ergebnis"],
        [[r["job"], time.strftime("%d.%m. %H:%M", time.gmtime(r["started"])),
          f"{r['seconds'] // 60} min" if r["seconds"] >= 60 else f"{r['seconds']} s", r["state"]] for r in runs[:10]],
    )
    hs = status.get("sellers") or {}
    if hs.get("enabled"):
        tr = hs.get("traffic_today") or {}
        days = sorted((hs.get("traffic_history") or {}).items())[-14:]
        agents = " · ".join(
            f"{e(name)}: {_ago(ag.get('at'), now)}, {num(int(ag.get('pace') or 0))} s Abstand"
            + ("" if ag.get("live", True) else " (zählt gerade nicht: ohne Verbindung oder im Rückzug)")
            + (f" (geprüft zuletzt bei {num(int(ag['limit']))} s)" if ag.get("limit") else "")
            + (f", <strong>Rückzug bis {time.strftime('%H:%M', time.gmtime(ag['pause']['until']))} UTC ({e(ag['pause'].get('reason'))})</strong>"
               if (ag.get("pause") or {}).get("until", 0) > now else "")
            for name, ag in (hs.get("agents") or {}).items() if now - ag.get("at", 0) < 7 * 86400
        )
        seller_card = (
            "<section class=card><h2>Händler-Sync (Shopverzeichnis, alle Länder)</h2>"
            f"<p class=sub>Das eigene Land so oft es die Kapazität hergibt, alle übrigen mindestens alle {hs.get('rest_minutes')} min — "
            f"abgerufen vom NAS: direkt, über den Router bei Max und über das Agent-Lab, je eigene IP. "
            f"{num(hs.get('stores') or 0)} Shops in {num(hs.get('countries') or 0)} Ländern · letzter Abruf {_ago(hs.get('last_fetch'), now)}"
            + (f" · Takt je Land: {_secs(hs['cadence'].get('home_s'))} im eigenen Land, übrige im Median {e(hs['cadence'].get('median'))} min, "
               f"langsamstes {e(hs['cadence'].get('max'))} min" if hs.get("cadence") else "")
            + (f" · Plan: eigenes Land alle {_secs(hs['plan'].get('home_s'))}, {num(hs['plan']['at_target'])} von "
               f"{num(hs['plan']['countries'])} übrigen Ländern im {e(hs.get('rest_minutes'))}-Minuten-Takt"
               + (f", Rest im Median alle {e(hs['plan']['median_min'])} min (Kapazität begrenzt durch BrickLinks Bot-Prüfung)"
                  if hs["plan"]["at_target"] < hs["plan"]["countries"] else "") if hs.get("plan") else "")
            + f"</p><p class=sub>Abrufer: {agents or '–'}</p>"
            f"<div class=sub style='margin:0'>Netz heute {bytes_(tr.get('bytes', 0))} · {num(tr.get('requests', 0))} Abrufe</div>"
            + (stacked_columns([d for d, _v in days], [("Netz (MB)", "var(--s1)", [v["bytes"] / 1e6 for _d, v in days])], None)
               if len(days) > 1 else "")
            + "</section>"
        )
    else:
        seller_card = ""
    nxt = [[f"{t} {no}", c, cond, "eigenes" if tier == 0 else "Markt", w] for t, no, c, cond, tier, w in (pg.get("sales_next") or [])[:10]]
    next_card = table("Einzelverkäufe: als Nächstes", ["Teil", "Farbe", "Zust.", "Rang", "Gewicht"], nxt,
                      "Bereits Abgefragtes kommt erst zum Nachführen wieder.")
    size = status["bytes"]
    body = (
        (f"<div>{problems}</div>" if problems else "")
        + f"<div class='grid tiles'>{tile_html}</div>"
        + f"<div class='grid two'>{quota_card}{ledger_card}</div>"
        + f"<div class='grid two'>{sync_card}{runs_card}</div>"
        + f"<div class='grid two'>{next_card}{seller_card}</div>"
        + f"<p class=note>Speicher: Snapshots {bytes_(size['lake'])} · Rohdaten {bytes_(size['raw'])} · "
          '<a href="/api/status">Zustand als JSON</a> · <a href="/api/tools">Werkzeuge als JSON</a> · <a href="/metrics">Metriken</a></p>'
    )
    stamp = "Stand " + time.strftime("%d.%m.%Y %H:%M UTC", time.gmtime(now))
    return page("Sync und Technik", _state_pill(status, now) + body, nav, "/system", stamp)


MAP_JS = r"""(()=>{
const $=id=>document.getElementById(id),el=(t,c,x)=>{const n=document.createElement(t);if(c)n.className=c;if(x!=null)n.textContent=x;return n};
const store=(document.getElementById('shop')||{}).value||new URLSearchParams(location.search).get('store')||'';
const cvs=$('map'),g=cvs.getContext('2d'),N=new Map(),A=new Map(),pos=new Map(),IM=new Map(),Q=[];
let version=null,focus=null,prev=null,sel=null,hover=null,filter='all',cam={x:0,y:0,s:1},anim=null,dirty=true,active=0,trail=[];
const reduce=matchMedia('(prefers-reduced-motion: reduce)').matches,R1=180,R2=340,EMBED=document.body.classList.contains('embed');
const C={};function colors(){const cs=getComputedStyle(document.documentElement);
for(const k of ['ink','ink-2','hair','axis','surface','plane','raised','s1','s2','accent','on-accent'])C[k]=cs.getPropertyValue('--'+k).trim()||'#888';dirty=true}
colors();matchMedia('(prefers-color-scheme: dark)').addEventListener('change',colors);
const K=n=>n.t+'|'+n.no+'|'+n.c,clip=(s,m)=>s.length>m?s.slice(0,m-1)+'…':s,nf=v=>Number(v).toLocaleString('de-DE');
const q=k=>{const [t,no,c]=k.split('|');return 'type='+encodeURIComponent(t)+'&no='+encodeURIComponent(no)+'&color='+c};
// ── Daten: Knoten + Nachbarn, im Client gecacht; neue Graph-Version verwirft den Cache ──
async function load(keys){keys=[...new Set(keys)].filter(k=>k&&!A.has(k));
for(let i=0;i<keys.length;i+=40){const r=await fetch('/api/graph/nodes?store='+encodeURIComponent(store)+'&keys='+encodeURIComponent(keys.slice(i,i+40).join(',')));
const d=await r.json();if(d.building){await new Promise(res=>setTimeout(res,1500));return load(keys)}
if(version&&d.version!==version){N.clear();A.clear()}version=d.version;
for(const k in d.nodes)N.set(k,d.nodes[k]);for(const k in d.adj)A.set(k,d.adj[k])}}
const W=new Map();function weight(a,b){const id=a+'>'+b;if(W.has(id))return W.get(id);let w=0;
for(const x of A.get(a)||[])if(x[0]===b){w=x[1];break}if(!w)for(const x of A.get(b)||[])if(x[0]===a){w=x[1];break}W.set(id,w);return w}
function nInfo(a,b){for(const x of A.get(a)||[])if(x[0]===b)return x[2];for(const x of A.get(b)||[])if(x[0]===a)return x[2];return 0}
const passes=k=>{const n=N.get(k);return !!n&&(filter==='all'||(filter==='missing'?!n.own:n.own))};
// ── Layout: deterministisch radial. Ring 1 = 8 stärkste + 4 beste fehlende Nachbarn, der vorige Fokus bleibt immer drin ──
function ring1(f){const adj=(A.get(f)||[]).filter(a=>passes(a[0]));let r=adj.slice(0,8).map(a=>a[0]);
const miss=adj.slice(8).filter(a=>{const n=N.get(a[0]);return n&&!n.own&&n.chance!=null}).sort((a,b)=>N.get(b[0]).chance-N.get(a[0]).chance).slice(0,4).map(a=>a[0]);
r=[...r,...miss];if(r.length<12)for(const a of adj)if(r.length<12&&!r.includes(a[0]))r.push(a[0]);
if(prev&&prev!==f&&N.has(prev)&&!r.includes(prev)){r=r.slice(0,11);r.push(prev)}return r}
function layout(){const t=new Map();t.set(focus,{x:0,y:0,ring:0,parent:null,a:0});const r1=ring1(focus),m=Math.max(r1.length,1),spread=2*Math.PI/m*0.78;
r1.forEach((k,i)=>{const a=-Math.PI/2+2*Math.PI*i/m;t.set(k,{x:Math.cos(a)*R1,y:Math.sin(a)*R1,ring:1,parent:focus,a})});
for(const k of r1){const p=t.get(k),kids=(A.get(k)||[]).map(a=>a[0]).filter(x=>!t.has(x)&&passes(x)).slice(0,4);
kids.forEach((c,j)=>{const a=p.a+(kids.length>1?(j/(kids.length-1)-0.5)*spread:0);t.set(c,{x:Math.cos(a)*R2,y:Math.sin(a)*R2,ring:2,parent:k,a})})}
for(const [k,v] of t){const o=pos.get(k),pp=v.parent&&pos.get(v.parent),f=o||pp||v;pos.set(k,{...v,x:f.x,y:f.y,sx:f.x,sy:f.y,tx:v.x,ty:v.y})}
for(const k of [...pos.keys()])if(!t.has(k))pos.delete(k);anim={t0:performance.now(),d:reduce?0:260};dirty=true}
// ── Bilder: max. 6 gleichzeitig, Fokus → Ring 1 → Ring 2, rund vorgerendert, Fehler gemerkt ──
function thumb(n,ring){let e=IM.get(n.img);if(!e){e={st:'q',pri:ring};IM.set(n.img,e);Q.push(n.img);pump()}else if(e.st==='q'&&ring<e.pri)e.pri=ring;return e.st==='ok'?e.c:null}
function pump(){Q.sort((a,b)=>IM.get(a).pri-IM.get(b).pri);while(active<6&&Q.length){const u=Q.shift(),e=IM.get(u);e.st='load';active++;
const im=new Image();im.referrerPolicy='no-referrer';im.decoding='async';
im.onload=()=>{const S=112,c=document.createElement('canvas');c.width=c.height=S;const x=c.getContext('2d');x.beginPath();x.arc(S/2,S/2,S/2,0,7);x.clip();
x.fillStyle='#fff';x.fillRect(0,0,S,S);const sc=Math.min(S/im.naturalWidth,S/im.naturalHeight)*0.84,w=im.naturalWidth*sc,h=im.naturalHeight*sc;
x.drawImage(im,(S-w)/2,(S-h)/2,w,h);e.c=c;e.st='ok';active--;dirty=true;pump()};
im.onerror=()=>{e.st='err';active--;pump()};im.src=u}}
// ── Zeichnen nur bei Bedarf ── (Fortschritt aus performance.now() und geklemmt: der rAF-Zeitstempel kann älter sein als
// der Animationsstart — in gedrosselten iframes um Sekunden; ungeklemmt flogen die Knoten dann aus dem Bild)
function frame(now){requestAnimationFrame(frame);let moving=false;
if(anim){const p=anim.d?Math.min(1,Math.max(0,(performance.now()-anim.t0)/anim.d)):1,e=1-Math.pow(1-p,3);for(const v of pos.values()){v.x=v.sx+(v.tx-v.sx)*e;v.y=v.sy+(v.ty-v.sy)*e}if(p>=1)anim=null;moving=true}
if(dirty||moving){dirty=false;draw();window.__mapFrames=(window.__mapFrames||0)+1}}
const view=()=>{const Wd=cvs.clientWidth,H=cvs.clientHeight;return {W:Wd,H,cx:Wd/2+cam.x,cy:H/2+cam.y+14,s:cam.s}};
// Beide Ringe passen in die Fläche (auch am Handy); Werkzeugleiste oben und Verlauf unten abgezogen (eingebettet gibt es beide nicht).
const fit=()=>{const Wd=cvs.clientWidth,H=cvs.clientHeight;return Math.min(1.15,Math.max(0.42,Math.min(Wd-24,H-(EMBED?40:120))/(2*R2+150)))};
function rad(v,s){const b=v.ring===0?40:v.ring===1?25:19;return b*Math.min(1.35,Math.max(0.55,s))}
function draw(){const d=devicePixelRatio||1,{W:Wd,H,cx,cy,s}=view();if(cvs.width!==Math.round(Wd*d)||cvs.height!==Math.round(H*d)){cvs.width=Math.round(Wd*d);cvs.height=Math.round(H*d)}
g.setTransform(d,0,0,d,0,0);g.clearRect(0,0,Wd,H);const X=v=>cx+v.x*s,Y=v=>cy+v.y*s;
// Messblatt: Maßkreise mit Skala, Fadenkreuz am Fokus
g.save();g.strokeStyle=C.hair;g.lineWidth=1;for(const R of [R1,R2]){const r=R*s;g.beginPath();g.arc(cx,cy,r,0,7);g.stroke();
for(let a=0;a<360;a+=5){const L=a%30===0?8:3,t=a*Math.PI/180;g.beginPath();g.moveTo(cx+Math.cos(t)*(r-L),cy+Math.sin(t)*(r-L));g.lineTo(cx+Math.cos(t)*r,cy+Math.sin(t)*r);g.stroke()}}
g.setLineDash([2,5]);g.beginPath();const E=R2*s+30;g.moveTo(cx-E,cy);g.lineTo(cx+E,cy);g.moveTo(cx,cy-E);g.lineTo(cx,cy+E);g.stroke();g.setLineDash([]);
g.restore();
// Kanten: Breite = Bindung; Ocker, wenn das Ziel fehlt (kräftiger, je höher die Chance), sonst Petrol-Haarlinie
for(const [k,v] of pos){if(!v.parent)continue;const p=pos.get(v.parent);if(!p)continue;const n=N.get(k),w=weight(v.parent,k),miss=n&&!n.own;
if(filter==='own'&&miss)continue;g.strokeStyle=miss?C.s2:C.s1;g.globalAlpha=miss?0.35+0.6*((n.chance||0)/100):0.4;g.lineWidth=0.8+5.5*w*Math.min(1.3,s);
if(k===hover||v.parent===hover){g.globalAlpha=1}
const x1=X(p),y1=Y(p),x2=X(v),y2=Y(v),mx=(x1+x2)/2,my=(y1+y2)/2;g.beginPath();g.moveTo(x1,y1);g.quadraticCurveTo(mx+(cy-my)*0.1,my+(mx-cx)*0.1,x2,y2);g.stroke()}
g.globalAlpha=1;for(const [k,v] of [...pos.entries()].sort((a,b)=>b[1].ring-a[1].ring))node(k,v,X(v),Y(v),s)}
function node(k,v,x,y,s){const n=N.get(k);if(!n)return;const r=rad(v,s),hl=k===hover||k===sel;
if(v.ring===2&&r<12&&!hl){g.fillStyle=n.own?C.s1:C.s2;g.beginPath();g.arc(x,y,4,0,7);g.fill();return}
g.save();g.beginPath();g.arc(x,y,r,0,7);g.fillStyle=C.surface;g.fill();const im=thumb(n,v.ring);
if(im)g.drawImage(im,x-r,y-r,2*r,2*r);else{g.fillStyle=C['ink-2'];g.font='600 '+Math.max(8,r*0.42)+'px system-ui';g.textAlign='center';g.textBaseline='middle';g.fillText(clip(n.no,7),x,y)}
g.lineWidth=n.own?3:2;g.strokeStyle=n.own?C.s1:C.s2;g.setLineDash(n.own?[]:[4,3]);g.beginPath();g.arc(x,y,r+2,0,7);g.stroke();g.setLineDash([]);
if(!n.own&&n.chance!=null){g.lineWidth=4;g.lineCap='round';g.strokeStyle=C.s2;g.beginPath();g.arc(x,y,r+8,-Math.PI/2,-Math.PI/2+2*Math.PI*Math.max(0.02,n.chance/100));g.stroke();
const bx=x+r*0.78,by=y-r*0.78;g.fillStyle=C.s2;g.beginPath();g.arc(bx,by,10,0,7);g.fill();g.fillStyle='#fff';g.font='700 9.5px system-ui';g.textAlign='center';g.textBaseline='middle';g.fillText(String(n.chance),bx,by+0.5)}
if(n.own){g.fillStyle=C.s1;g.beginPath();g.arc(x+r*0.74,y-r*0.74,6,0,7);g.fill();g.strokeStyle='#fff';g.lineWidth=1.6;g.beginPath();g.moveTo(x+r*0.74-3,y-r*0.74);g.lineTo(x+r*0.74-0.8,y-r*0.74+2.4);g.lineTo(x+r*0.74+3.2,y-r*0.74-2.6);g.stroke()}
if(hl){g.lineWidth=2;g.strokeStyle=C.accent;g.beginPath();g.arc(x,y,r+13,0,7);g.stroke()}
if(v.ring<2||hl){g.textAlign='center';g.textBaseline='top';g.fillStyle=C.ink;g.font=(v.ring===0?'700 13px':'600 11px')+' system-ui';g.fillText(n.no,x,y+r+11);
if(v.ring===0||hl){g.fillStyle=C['ink-2'];g.font='11px system-ui';g.fillText(clip((n.color?n.color+' · ':'')+(n.name||''),38),x,y+r+26)}}g.restore()}
// ── Treffer, Tooltip, Zeigen/Ziehen/Zoomen ──
function hit(px,py){const {cx,cy,s}=view();let best=null,bd=1e9;for(const [k,v] of pos){const r=rad(v,s)+6,dx=px-(cx+v.x*s),dy=py-(cy+v.y*s),dd=dx*dx+dy*dy;if(dd<r*r&&dd<bd){bd=dd;best=k}}return best}
const tip=$('mtip');function showTip(k,px,py){if(!k){tip.hidden=true;return}const n=N.get(k),v=pos.get(k);if(!n){tip.hidden=true;return}
tip.replaceChildren(el('b',null,n.no+(n.name?' · '+n.name:'')),el('div',null,[n.color,n.own?'im Lager':'fehlt'+(n.chance!=null?' · Chance '+n.chance:'')].filter(Boolean).join(' · ')));
if(v&&v.parent){const w=weight(v.parent,k);tip.append(el('div','mute','Bindung '+Math.round(w*100)+' % · '+nf(nInfo(v.parent,k))+' gemeinsame Bestellungen'))}
tip.append(el('div','mute','≈ '+nf(n.demand)+' Bestellungen/Monat'));tip.hidden=false;
const b=cvs.getBoundingClientRect(),tw=tip.offsetWidth;tip.style.left=Math.min(px+14,b.width-tw-8)+'px';tip.style.top=(py+14)+'px'}
const pts=new Map();let drag=null,pinch=null;
cvs.addEventListener('pointerdown',e=>{cvs.setPointerCapture(e.pointerId);pts.set(e.pointerId,{x:e.offsetX,y:e.offsetY});
if(pts.size===2){const [a,b]=[...pts.values()];pinch={d:Math.hypot(a.x-b.x,a.y-b.y),s:cam.s};drag=null}else drag={x:e.offsetX,y:e.offsetY,cx:cam.x,cy:cam.y,moved:false}});
cvs.addEventListener('pointermove',e=>{if(pts.has(e.pointerId))pts.set(e.pointerId,{x:e.offsetX,y:e.offsetY});
if(pinch&&pts.size===2){const [a,b]=[...pts.values()];cam.s=Math.min(2.6,Math.max(0.35,pinch.s*Math.hypot(a.x-b.x,a.y-b.y)/pinch.d));dirty=true;return}
if(drag){const dx=e.offsetX-drag.x,dy=e.offsetY-drag.y;if(Math.abs(dx)+Math.abs(dy)>4)drag.moved=true;if(drag.moved){cam.x=drag.cx+dx;cam.y=drag.cy+dy;dirty=true;tip.hidden=true;return}}
const k=hit(e.offsetX,e.offsetY);if(k!==hover){hover=k;dirty=true;mark()}cvs.style.cursor=k?'pointer':'grab';if(e.pointerType==='mouse')showTip(k,e.offsetX,e.offsetY)});
cvs.addEventListener('pointerup',e=>{pts.delete(e.pointerId);if(pts.size<2)pinch=null;const d=drag;drag=null;if(!d||d.moved)return;const k=hit(e.offsetX,e.offsetY);
if(!k){sel=null;dirty=true;card(focus);return}
// Touch: erster Tipp wählt aus (Karte), zweiter fokussiert. Maus: Klick fokussiert.
if(e.pointerType==='touch'&&sel!==k){sel=k;dirty=true;card(k);showTip(k,e.offsetX,e.offsetY);return}if(EMBED){openPage(k);return}if(k!==focus)focusOn(k)});
cvs.addEventListener('pointerleave',()=>{hover=null;tip.hidden=true;dirty=true;mark()});
cvs.addEventListener('wheel',e=>{e.preventDefault();const {W:Wd,H}=view(),f=Math.exp(-e.deltaY*0.0016),ns=Math.min(2.6,Math.max(0.35,cam.s*f)),k=ns/cam.s,
px=e.offsetX-Wd/2,py=e.offsetY-H/2;cam.x=px-(px-cam.x)*k;cam.y=py-(py-cam.y)*k;cam.s=ns;dirty=true},{passive:false});
cvs.addEventListener('dblclick',e=>{if(!hit(e.offsetX,e.offsetY)){cam={x:0,y:0,s:fit()};dirty=true}});
new ResizeObserver(()=>{dirty=true}).observe(cvs);
// ── Fokus, Karte, Listen, Verlauf ──
function openPage(k){(window.top||window).location.href='/w/teil?'+q(k)}
async function focusOn(k,push=true){if(!k)return;if(EMBED)push=false;prev=focus;focus=k;sel=k;
if(push)history[push==='replace'?'replaceState':'pushState']({k},'','?'+q(k)+(store?'&store='+encodeURIComponent(store):''));
await load([k]);if(!N.has(k)){$('mcard').replaceChildren(el('p','note','Dieses Teil kommt im Beziehungsgraphen nicht vor.'));return}
cam={x:0,y:0,s:fit()};layout();card(k);trailAdd(k);announce(k);side();
const r1=ring1(k);await load(r1);if(focus!==k)return;layout();side()}
function badge(n){const b=el('span','mbadge '+(n.own?'own':'miss'),n.own?'im Lager':'fehlt');return b}
function card(k){const box=$('mcard');box.replaceChildren();const n=N.get(k||focus);if(!n)return;
const im=el('img','big');im.src=n.img;im.alt='';im.referrerPolicy='no-referrer';im.onerror=()=>{im.style.visibility='hidden'};
const h=el('h2',null,n.no+(n.name?' · '+n.name:''));const meta=el('p','mmeta');meta.append(badge(n),' ',[n.color,{P:'Teil',M:'Minifigur',S:'Set'}[n.t]||n.t].filter(Boolean).join(' · '));
box.append(im,h,meta);const kv=el('dl','mkv');const add=(a,b)=>{const d=el('div');d.append(el('dt',null,a),el('dd',null,b));kv.append(d)};
if(!n.own&&n.chance!=null)add('Chance',n.chance+' / 100');add('Nachfrage','≈ '+nf(n.demand)+' Bestellungen/Monat');
if(n.qty)add('Menge (3 Bestellungen)',nf(n.qty));const nb=(A.get(n.k)||[]).length;add('Nachbarn im Graphen',String(nb));box.append(kv);
const acts=el('div','macts'),t=el('a','btn','Teilseite');t.href='/w/teil?'+q(n.k);const bl=el('a','btn','BrickLink ↗');
bl.href='https://www.bricklink.com/v2/catalog/catalogitem.page?'+n.t+'='+encodeURIComponent(n.no)+(n.t==='P'?'&C='+n.c:'')+'#T=P';bl.target='_blank';bl.rel='noopener noreferrer';acts.append(t,bl);
if(k&&k!==focus){const f=el('button','btn primary','zentrieren');f.type='button';f.onclick=()=>focusOn(k);acts.prepend(f)}
if(!n.own){const w=el('button','btn','+ Merkliste');w.type='button';w.onclick=()=>wishAdd(n);acts.append(w)}box.append(acts)}
function side(){const ol=$('missing');ol.replaceChildren();const seen=new Set(),cand=[];
for(const k of [...pos.keys(),...(A.get(focus)||[]).map(a=>a[0])]){const n=N.get(k);if(!n||n.own||seen.has(k))continue;seen.add(k);cand.push(n)}
cand.sort((a,b)=>(b.chance??-1)-(a.chance??-1)||b.demand-a.demand);
for(const n of cand.slice(0,14)){const li=el('li');li.dataset.k=n.k;const b=el('button','mrow');b.type='button';const im=el('img');im.src=n.img;im.alt='';im.loading='lazy';im.referrerPolicy='no-referrer';
im.onerror=()=>{im.style.visibility='hidden'};const tx=el('span','mtx');tx.append(el('b',null,n.no),el('span',null,clip((n.color?n.color+' · ':'')+(n.name||''),40)));
b.append(im,tx,el('span','mpill',n.chance!=null?String(n.chance):'–'));b.onclick=()=>focusOn(n.k);b.onmouseenter=()=>{hover=n.k;dirty=true};b.onmouseleave=()=>{hover=null;dirty=true};
li.append(b);ol.append(li)}if(!cand.length)ol.append(el('li','note','Alles in der Nähe habt ihr schon.'))}
function mark(){for(const li of $('missing').children)li.classList.toggle('on',li.dataset.k===hover)}
function trailAdd(k){trail=trail.filter(x=>x!==k);trail.push(k);if(trail.length>10)trail.shift();const ol=$('trail');ol.replaceChildren();
for(const x of trail){const n=N.get(x);if(!n)continue;const li=el('li'),b=el('button',x===focus?'on':'');b.type='button';b.title=n.no+(n.name?' · '+n.name:'');
const im=el('img');im.src=n.img;im.alt=n.no;im.referrerPolicy='no-referrer';b.append(im,el('span',null,n.no));b.onclick=()=>focusOn(x);li.append(b);ol.append(li)}}
function announce(k){const n=N.get(k);if(n)$('live').textContent='Fokus: '+n.no+' '+(n.name||'')+' '+(n.color||'')+', '+(n.own?'im Lager':'fehlt')+(n.chance!=null?', Chance '+n.chance:'')}
// ── Merkliste je Store (dieser Browser), Export als Wanted List ──
const WK='bl-wish:'+store;function wishes(){try{return JSON.parse(localStorage.getItem(WK)||'[]')}catch(e){return []}}
function wishSave(l){try{localStorage.setItem(WK,JSON.stringify(l))}catch(e){}wishRender()}
function wishAdd(n){const l=wishes();if(!l.some(x=>x.k===n.k))l.push({k:n.k,no:n.no,t:n.t,c:n.c,img:n.img,qty:n.qty||1,label:n.no+(n.color?' '+n.color:'')});wishSave(l)}
function wishRender(){const ol=$('wish'),l=wishes();ol.replaceChildren();$('wcount').textContent=l.length?'('+l.length+')':'';
for(const w of l){const li=el('li','wrow'),im=el('img');im.src=w.img;im.alt='';im.referrerPolicy='no-referrer';const lab=el('button','wlab',w.label);lab.type='button';lab.onclick=()=>focusOn(w.k);
const qn=el('input');qn.type='number';qn.min=1;qn.value=w.qty;qn.setAttribute('aria-label','Menge '+w.label);qn.onchange=()=>{const l2=wishes();const x=l2.find(y=>y.k===w.k);if(x){x.qty=Math.max(1,parseInt(qn.value)||1);wishSave(l2)}};
const rm=el('button','wrm','✕');rm.type='button';rm.setAttribute('aria-label','entfernen');rm.onclick=()=>wishSave(wishes().filter(y=>y.k!==w.k));li.append(im,lab,qn,rm);ol.append(li)}
$('wexport').disabled=!l.length;$('wclear').disabled=!l.length}
$('wexport').onclick=()=>{const esc=s=>String(s).replace(/[<&>]/g,c=>({'<':'&lt;','&':'&amp;','>':'&gt;'})[c]);
const x='<INVENTORY>'+wishes().map(w=>'<ITEM><ITEMTYPE>'+esc(w.t)+'</ITEMTYPE><ITEMID>'+esc(w.no)+'</ITEMID><COLOR>'+(+w.c||0)+'</COLOR><MINQTY>'+(+w.qty||1)+'</MINQTY><CONDITION>X</CONDITION><NOTIFY>N</NOTIFY></ITEM>').join('')+'</INVENTORY>\n';
const a=el('a');a.href=URL.createObjectURL(new Blob([x],{type:'application/xml'}));a.download='merkliste'+(store?'-'+store:'')+'-wanted-list.xml';document.body.append(a);a.click();a.remove()};
$('wclear').onclick=()=>wishSave([]);
// ── Suche: entprellt, veraltete Antworten verworfen ──
let qt=null,qa=null;const qi=$('q'),qr=$('qres');
qi.addEventListener('input',()=>{clearTimeout(qt);qt=setTimeout(async()=>{if(qa)qa.abort();const v=qi.value.trim();if(!v){qr.hidden=true;return}qa=new AbortController();
try{const r=await fetch('/api/graph/search?store='+encodeURIComponent(store)+'&q='+encodeURIComponent(v),{signal:qa.signal});const d=await r.json();qr.replaceChildren();
for(const n of d.results){N.set(n.k,n);const b=el('button','mrow');b.type='button';const im=el('img');im.src=n.img;im.alt='';im.referrerPolicy='no-referrer';const tx=el('span','mtx');
tx.append(el('b',null,n.no),el('span',null,clip((n.color?n.color+' · ':'')+(n.name||''),46)));b.append(im,tx,badge(n));b.onclick=()=>{qr.hidden=true;qi.value='';focusOn(n.k)};qr.append(b)}
if(!d.results.length)qr.append(el('p','note','Nichts gefunden.'));qr.hidden=false}catch(e){}},200)});
qi.addEventListener('keydown',e=>{if(e.key==='Enter'){const b=qr.querySelector('button');if(b)b.click()}if(e.key==='Escape'){qr.hidden=true;qi.blur()}});
// ── Tastatur ──
function ringOrder(){return [...pos.entries()].filter(([,v])=>v.ring===1).sort((a,b)=>a[1].a-b[1].a).map(([k])=>k)}
document.addEventListener('keydown',e=>{const t=e.target,typing=t&&(t.tagName==='INPUT'||t.tagName==='TEXTAREA'||t.isContentEditable);
if(e.key==='/'&&!typing){e.preventDefault();qi.focus();return}if(typing)return;
if(e.key==='Backspace'){e.preventDefault();history.back();return}
if(document.activeElement!==cvs)return;const o=ringOrder();if(!o.length)return;
if(e.key==='ArrowRight'||e.key==='ArrowDown'||e.key==='ArrowLeft'||e.key==='ArrowUp'){e.preventDefault();const i=o.indexOf(sel),d=(e.key==='ArrowRight'||e.key==='ArrowDown')?1:-1;
sel=o[(i<0?0:(i+d+o.length))%o.length];hover=sel;dirty=true;card(sel);announce(sel);mark()}
if(e.key==='Enter'&&sel&&sel!==focus){e.preventDefault();EMBED?openPage(sel):focusOn(sel)}});
for(const b of document.querySelectorAll('.mfilter button'))b.onclick=()=>{filter=b.dataset.f;for(const x of document.querySelectorAll('.mfilter button'))x.setAttribute('aria-pressed',x===b);layout();side()};
$('mreset').onclick=()=>{cam={x:0,y:0,s:fit()};dirty=true};
addEventListener('popstate',()=>{const p=new URLSearchParams(location.search);if(p.get('no'))focusOn((p.get('type')||'P')+'|'+p.get('no')+'|'+(p.get('color')||'0'),false)});
requestAnimationFrame(frame);wishRender();
(async()=>{const p=new URLSearchParams(location.search);if(p.get('no')){focusOn((p.get('type')||'P')+'|'+p.get('no')+'|'+(p.get('color')||'0'),false);return}
const r=await fetch('/api/graph/start?store='+encodeURIComponent(store));const d=await r.json();for(const n of d.results)N.set(n.k,n);
if(d.results.length)focusOn(d.results[0].k,'replace');else $('mcard').replaceChildren(el('p','note','Der Beziehungsgraph ist noch nicht berechnet (Tageslauf).'))})();
})();
"""


def map_page(nav: Nav, embed: bool = False) -> bytes:
    """Beziehungsgraph als „endlose“ Mindmap: Fokus in der Mitte, Ring 1/2 = Nachbarn, Bilder je Teil.
    Alles Weitere (Daten, Layout, Interaktion) macht MAP_JS über /api/graph/*."""
    body = (
        "<div class=mapwrap><div class=mapstage>"
        "<canvas id=map tabindex=0 aria-label='Beziehungsgraph. Pfeiltasten wählen einen Nachbarn, Enter zentriert ihn, Rücktaste geht zurück, Schrägstrich sucht.'></canvas>"
        "<div class=maptools><span class=mtitle>Map</span>"
        "<div class=msearch><input id=q type=search autocomplete=off placeholder='Teil suchen – Nr. oder Name  ( / )' aria-label='Teil suchen'>"
        "<div id=qres class=qres hidden></div></div>"
        "<div class=mfilter role=group aria-label=Anzeige><button type=button data-f=all aria-pressed=true>alle</button>"
        "<button type=button data-f=missing aria-pressed=false>fehlend</button><button type=button data-f=own aria-pressed=false>im Lager</button></div>"
        "<button id=mreset class=mbtn type=button title='Ansicht zurücksetzen (Doppelklick auf freie Fläche)'>⌖</button></div>"
        "<div id=mtip class=mtip hidden></div>"
        "<div class=mlegend><div><i class=own></i>im Lager</div><div><i class=miss></i>fehlt</div><div><i class=arc></i>Bogen/Zahl = Chance (0–100)</div>"
        "<div>Linienbreite = Bindung · Ocker = Ziel fehlt</div><div>innerer Kreis = direkt zusammen gekauft · äußerer = zweiter Schritt</div></div>"
        "<ol id=trail class=trail aria-label=Verlauf></ol></div>"
        "<aside class=mside><section id=mcard class=mcard aria-live=polite><p class=note>lädt …</p></section>"
        "<section class=mlist><h2>Fehlend in der Nähe</h2><ol id=missing></ol></section>"
        "<section class=mlist><h2>Merkliste <span id=wcount></span></h2><ol id=wish></ol>"
        "<div class=wishact><button id=wexport class=btn type=button>Als Wanted List (XML)</button><button id=wclear class=btn type=button>leeren</button></div></section></aside>"
        "<div id=live class=sr aria-live=polite></div></div>"
    )
    if embed:
        # Für die Teilseite (iframe): nur die Bühne, ohne Navigation und Seitenleiste.
        return ('<!doctype html><html lang="de"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                f"<title>Map</title><style>{CSS}</style><body class=embed><main class=wide>{body}</main>"
                f"<script>{MAP_JS}</script></body></html>").encode()
    return page("Map", body, nav, "/map", script=f"<script>{MAP_JS}</script>", wide=True, head=False)
