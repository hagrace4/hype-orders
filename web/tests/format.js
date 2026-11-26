// Price precision on both pages must match Hyperliquid: 5 significant figures.
// Zoom step labels: nSigFigs n groups at 10^(intDigits - n); full precision = one tick.
const fs = require("fs");
const grab = (html, name) => { const i = html.indexOf(`function ${name}(`); if (i < 0) throw new Error(`no ${name}`);
  let d = 0; for (let k = html.indexOf("{", i); k < html.length; k++) { if (html[k] === "{") d++; else if (html[k] === "}" && --d === 0) return html.slice(i, k + 1); } };
let fail = 0;
const eq = (label, got, want) => { const ok = got === want; if (!ok) fail++; console.log(`${ok ? "ok  " : "FAIL"} ${label}: ${got}${ok ? "" : ` (want ${want})`}`); };
for (const page of ["index.html", "liquidations.html"]) {
  const html = fs.readFileSync(`${__dirname}/../html/${page}`, "utf8");
  const env = {}; new Function("env", `${grab(html, "pxDecimals")}\n${grab(html, "fmtPx")}\n${page === "index.html" ? grab(html, "zoomStep") + "\nenv.zoomStep = zoomStep;" : ""}\nenv.fmtPx = fmtPx;`)(env);
  eq(`${page} BRENTOIL 90.1`, env.fmtPx(90.1, 90.345), "90.100");
  eq(`${page} CL 83.811`, env.fmtPx(83.811, 83.811), "83.811");
  eq(`${page} SP500 7075.1`, env.fmtPx(7075.1, 7075.1), "7075.1");
  eq(`${page} XYZ100 25859`, env.fmtPx(25859, 25859), "25859");
  eq(`${page} sub-1 price`, env.fmtPx(0.12345, 0.12345), "0.12345");
  if (env.zoomStep) {
    eq("BRENTOIL wide step", env.zoomStep(3, 90.345), "0.1");
    eq("BRENTOIL mid step", env.zoomStep(4, 90.345), "0.01");
    eq("BRENTOIL fine step", env.zoomStep(null, 90.345), "0.001");
    eq("SP500 wide step", env.zoomStep(3, 7075.1), "10");
    eq("XYZ100 fine step", env.zoomStep(null, 25859), "1");
  }
}
process.exit(fail ? 1 : 0);
