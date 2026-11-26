// buildLadder(): fine levels nearest price, then mid, then wide buckets, then liquidation-only
// rows. Bids bucket [px, px+step), asks (px-step, px]. Nothing counted twice; every
// liquidation on its side of mark in exactly one row; liquidation-only dust (< $1k) dropped.
const fs = require("fs");
const html = fs.readFileSync(`${__dirname}/../html/index.html`, "utf8");
const grab = name => { const i = html.indexOf(`function ${name}(`); if (i < 0) throw new Error(`no ${name}() in index.html`);
  let d = 0; for (let k = html.indexOf("{", i); k < html.length; k++) { if (html[k] === "{") d++; else if (html[k] === "}" && --d === 0) return html.slice(i, k + 1); } };
eval(["pxDecimals", "fmtPx", "zoomStep", "niceStepNum", "buildLadder"].map(grab).join("\n"));
let fail = 0;
const ok = (label, cond, extra = "") => { if (!cond) fail++; console.log(`${cond ? "ok  " : "FAIL"} ${label}${cond ? "" : " " + extra}`); };
const close = (a, b) => Math.abs(a - b) < 1e-6;
const SIG = { fine: null, mid: 4, wide: 3 };
// mark 1000.05: fine step 0.1, mid 1, wide 10
const book = {
  fine: { asks: [[1000.1, 100, 1], [1000.4, 200, 2], [1000.9, 50, 1]], bids: [[1000.0, 300, 3], [999.5, 100, 1]] },
  // each coarser bucket contains the finer levels inside it, as on the exchange
  mid:  { asks: [[1001, 400, 5], [1003, 80, 1]],  bids: [[1000, 300, 3], [999, 500, 2]] },
  wide: { asks: [[1010, 900, 9], [1020, 60, 1]],  bids: [[1000, 300, 3], [990, 570, 3]] },
};
const liq = [[1002.6, -1, 5000, 10, 0, 1], [1000.95, -1, 3000, 10, 1, 1], [999.2, 1, 4000, 5, 2, 1],
             [1150, -1, 20000, 3, 3, 1], [880, 1, 500, 2, 4, 1], [800, 1, 9e9, 1, 5, 1]];
const rows = buildLadder(1000.05, book, liq, SIG, 15);
const at = (side, px) => rows.filter(r => r.side === side && close(r.px, px));
const sum = side => rows.filter(r => r.side === side).reduce((a, r) => a + r.usd, 0);

ok("asks: mid 1001 keeps only its remainder (400 - 100 - 200 - 50)", at("ask", 1001).length === 1 && close(at("ask", 1001)[0].usd, 50), JSON.stringify(at("ask", 1001)));
ok("asks: wide 1010 keeps remainder of (1000,1010] (900 - 350 fine - 50 - 80 mid)", close(at("ask", 1010)[0].usd, 420), JSON.stringify(at("ask", 1010)));
ok("asks total = wide total over the same span", close(sum("ask"), 900 + 60), sum("ask"));
ok("bids: mid 1000 bucket fully covered by fine -> no mid row at 1000", !at("bid", 1000).some(r => r.zoom === "mid"));
ok("bids: wide 990 keeps remainder of [990,1000) (570 - 100 - 400)", close(at("bid", 990)[0].usd, 70));
ok("bids: fine 999.5 inside mid 999 bucket is subtracted (500 - 100)", close(at("bid", 999)[0].usd, 400));
ok("bids: wide 1000 bucket fully shown already -> no wide row at 1000", !at("bid", 1000).some(r => r.zoom === "wide"));
ok("bids total = wide total over the same span", close(sum("bid"), 300 + 570), sum("bid"));
ok("rows sorted high to low", rows.every((r, i) => i === 0 || rows[i - 1].px >= r.px));
const liqTot = rows.reduce((a, r) => a + (r.liq || 0), 0);
ok("liq within range placed exactly once (5000+3000+4000+20000; 880 dust dropped; 800 out of range)", close(liqTot, 32000), liqTot);
ok("short liquidating at 1000.95 sits on the ask side", rows.some(r => r.side === "ask" && r.liq === 3000 && r.px >= 1000.95));
ok("long at 999.2 lands in the mid 999 bid row", close(at("bid", 999)[0].liq, 4000));
ok("1150 beyond the book -> liq-only far row on a nice grid", rows.some(r => r.zoom === "far" && r.liq === 20000 && r.usd === 0));
ok("liquidation-only dust (< $1k) dropped", !rows.some(r => r.usd === 0 && (r.liq || 0) < 1000));

const partial = buildLadder(1000.05, { wide: book.wide }, [], SIG, 15);
ok("missing fine/mid: wide alone still renders both sides", partial.filter(r => r.side === "ask").length === 2 && partial.filter(r => r.side === "bid").length === 2);
ok("no book at all: empty ladder, no throw", buildLadder(1000.05, undefined, [], SIG, 15).length === 0);
process.exit(fail ? 1 : 0);
