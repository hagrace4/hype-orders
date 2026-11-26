// panesFrom(saved, coins, n): which market each of the n Walls panes shows. Saved picks win when
// they are still tracked markets; anything missing or unknown falls back to the default order.
const fs = require("fs");
const html = fs.readFileSync(`${__dirname}/../html/index.html`, "utf8");
const grab = name => { const i = html.indexOf(`function ${name}(`); if (i < 0) throw new Error(`no ${name}() in index.html`);
  let d = 0; for (let k = html.indexOf("{", i); k < html.length; k++) { if (html[k] === "{") d++; else if (html[k] === "}" && --d === 0) return html.slice(i, k + 1); } };
eval(grab("panesFrom"));
const short = c => c.split(":").pop();
eval(grab("covText"));
let fail = 0;
const ok = (label, got, want) => { const g = JSON.stringify(got), w = JSON.stringify(want); if (g !== w) fail++; console.log(`${g === w ? "ok  " : "FAIL"} ${label}${g === w ? "" : `: ${g} (want ${w})`}`); };
const C = ["xyz:SP500", "xyz:XYZ100", "xyz:CL", "xyz:BRENTOIL"];
ok("nothing saved: default order", panesFrom(null, C, 4), C);
ok("saved picks restored", panesFrom(["xyz:CL", "xyz:SP500", "xyz:SP500", "xyz:XYZ100"], C, 4), ["xyz:CL", "xyz:SP500", "xyz:SP500", "xyz:XYZ100"]);
ok("unknown saved market (e.g. removed) falls back to that pane's default", panesFrom(["BTC", "xyz:CL", "xyz:CL", "xyz:CL"], C, 4), ["xyz:SP500", "xyz:CL", "xyz:CL", "xyz:CL"]);
ok("short / garbage saved value", panesFrom(["xyz:CL"], C, 4), ["xyz:CL", "xyz:XYZ100", "xyz:CL", "xyz:BRENTOIL"]);
ok("non-array saved value", panesFrom("oops", C, 4), C);
ok("fewer markets than panes: wraps", panesFrom(null, ["a", "b"], 4), ["a", "b", "a", "b"]);
ok("no markets: no panes", panesFrom(null, [], 4), []);
// coverage label in each card's tool row (v0.9.0: book-only markets such as BTC)
ok("coverage shown as % of OI", covText({ liq: { coverage: { pct: 0.274 } }, display: { liq_tracked: true } }, "xyz:SP500"), "liq coverage 27% of OI");
ok("no coverage yet", covText({ liq: { coverage: null }, display: { liq_tracked: true } }, "xyz:CL"), "liq coverage —");
ok("book-only market says so", covText({ liq: { coverage: null }, display: { liq_tracked: false } }, "BTC"), "no liquidation data for BTC");
ok("older API without the flag behaves as before", covText({ liq: { coverage: null }, display: {} }, "xyz:CL"), "liq coverage —");
process.exit(fail ? 1 : 0);
