// Vest view: kOf(m) is the factor to multiply a Hyperliquid price by, or 1 whenever the page
// must show Hyperliquid prices (Hyperliquid view, no Vest pair, bad factor, stale sample).
const fs = require("fs");
let fail = 0;
const ok = (label, cond, extra = "") => { if (!cond) fail++; console.log(`${cond ? "ok  " : "FAIL"} ${label}${cond ? "" : " " + extra}`); };
for (const page of ["index.html", "liquidations.html"]) {
  const html = fs.readFileSync(`${__dirname}/../html/${page}`, "utf8");
  const grab = name => { const i = html.indexOf(`function ${name}(`); if (i < 0) throw new Error(`no ${name}() in ${page}`);
    let d = 0; for (let k = html.indexOf("{", i); k < html.length; k++) { if (html[k] === "{") d++; else if (html[k] === "}" && --d === 0) return html.slice(i, k + 1); } };
  const stale = html.match(/const VEST_STALE_S = (\d+)/);
  ok(`${page}: stale limit is 120 s`, stale && stale[1] === "120");
  const env = {};
  new Function("env", `let VIEW = "hl"; let NOW = 0; const VEST_STALE_S = 120;
    const ageS = ts => ts == null ? null : Math.max(0, (NOW - ts) / 1000);
    ${grab("pxDecimals")}\n${grab("fmtPx")}\n${grab("vestOf")}\n${grab("kOf")}
    env.set = (v, now) => { VIEW = v; NOW = now; }; env.kOf = kOf; env.vestOf = vestOf; env.fmtPx = fmtPx;`)(env);
  const NOW = 1_795_420_000_000;
  const es = { mark: 7091.2, vest: { symbol: "SPX-USD-PERP", factor: 1.002029, ts: NOW - 20_000 } };
  env.set("hl", NOW);
  ok(`${page}: Hyperliquid view is identity`, env.kOf(es) === 1 && env.vestOf(es) === null);
  env.set("vest", NOW);
  ok(`${page}: Vest view uses the factor`, env.kOf(es) === 1.002029);
  ok(`${page}: handoff example 7091.2 -> 7105.6`, env.fmtPx(es.mark * env.kOf(es), es.mark * env.kOf(es)) === "7105.6",
     env.fmtPx(es.mark * env.kOf(es), es.mark * env.kOf(es)));
  ok(`${page}: no vest block (oil) -> 1`, env.kOf({ mark: 82.6, vest: null }) === 1 && env.kOf({ mark: 82.6 }) === 1);
  ok(`${page}: factor 0 / negative -> 1`, env.kOf({ vest: { factor: 0, ts: NOW } }) === 1 && env.kOf({ vest: { factor: -1, ts: NOW } }) === 1);
  ok(`${page}: sample 121 s old -> 1`, env.kOf({ vest: { factor: 1.002, ts: NOW - 121_000 } }) === 1);
  ok(`${page}: sample 119 s old -> factor`, env.kOf({ vest: { factor: 1.002, ts: NOW - 119_000 } }) === 1.002);
  ok(`${page}: missing ts -> 1`, env.kOf({ vest: { factor: 1.002 } }) === 1);
}
process.exit(fail ? 1 : 0);
