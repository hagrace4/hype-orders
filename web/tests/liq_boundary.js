// Boundary check for liquidations.html analyse(): a short liquidating 0.04 % above mark
// (inside the bucket that rounds to mark) must count as "up"; a long 0.04 % below as "down".
const fs = require("fs");
const html = fs.readFileSync(process.argv[2] || __dirname + "/../html/liquidations.html", "utf8");
const grab = name => { const i = html.indexOf(`function ${name}(`); let d = 0, j = html.indexOf("{", i);
  for (let k = j; k < html.length; k++) { if (html[k] === "{") d++; else if (html[k] === "}" && --d === 0) return html.slice(i, k + 1); } };
let rangePct = 2; const BUCKETS = 40;
const kOf = () => 1;   // Vest view (v0.7.0): analyse() records the display factor; Hyperliquid view here
eval(grab("niceStep")); eval(grab("analyse"));
const m = { mark: 100, display: { liq_show_usd: 1000 },
  positions: [[100.04, -1, 5000, 10, 0, 1], [99.96, 1, 7000, 10, 1, 1], [101.5, -1, 2000, 5, 2, 1]] };
const a = analyse(m);
const ok = a.upTotal === 7000 && a.downTotal === 7000 && a.upNear && a.upNear.px > 100 && a.downNear && a.downNear.px <= 100;
console.log(JSON.stringify({ upTotal: a.upTotal, downTotal: a.downTotal, upNear: a.upNear && a.upNear.px, downNear: a.downNear && a.downNear.px }), ok ? "PASS" : "FAIL");
process.exit(ok ? 0 : 1);
