// foldRows(): key rows are never folded; every run of other rows between key rows becomes one
// fold (or is shown when opened, or when it is a single row). What the user opened is a
// list of PRICE RANGES per side, not fold keys: key rows reshuffle every few seconds (top-3 book
// levels), which used to give the fold a new key and close it while it was being read.
const fs = require("fs");
const html = fs.readFileSync(`${__dirname}/../html/index.html`, "utf8");
const grab = name => { const i = html.indexOf(`function ${name}(`); if (i < 0) throw new Error(`no ${name}() in index.html`);
  let d = 0; for (let k = html.indexOf("{", i); k < html.length; k++) { if (html[k] === "{") d++; else if (html[k] === "}" && --d === 0) return html.slice(i, k + 1); } };
eval(grab("foldRows"));
eval(grab("addRange"));
eval(grab("cutRange"));
eval(grab("keepNear"));
let fail = 0;
const ok = (label, cond, extra = "") => { if (!cond) fail++; console.log(`${cond ? "ok  " : "FAIL"} ${label}${cond ? "" : " " + extra}`); };
// asks listed far -> near (high -> low): 110 key, 109..105 small, 104 key, 103 small, 102..101 small
const R = (px, usd, key) => ({ px, usd, key, side: "ask" });
const rows = [R(110, 9e6, 1), R(109, 1), R(108, 2), R(107, 3), R(106, 4), R(105, 5), R(104, 8e6, 1), R(103, 6), R(102, 7), R(101, 8)];
const isKey = r => !!r.key;

const items = foldRows(rows, isKey, [], "ask");
const shownKeys = items.filter(it => it.type === "row" && it.r.key).map(it => it.r.px);
ok("every key row is shown", JSON.stringify(shownKeys) === "[110,104]", JSON.stringify(shownKeys));
const folds = items.filter(it => it.type === "fold");
ok("two folds: between 110 and 104, and between 104 and the mark", folds.length === 2, JSON.stringify(items.map(i => i.type)));
ok("folds partition the small rows (5 + 3)", folds[0].rows.length === 5 && folds[1].rows.length === 3);
ok("fold sums its book value", folds[0].usd === 1 + 2 + 3 + 4 + 5);
ok("fold carries its price range", folds[0].hi === 109 && folds[0].lo === 105);
ok("fold keys come from their price range", folds[0].key === "ask:109:105" && folds[1].key === "ask:103:101", folds.map(f => f.key).join());
ok("order preserved high -> low", items.map(it => it.type === "row" ? it.r.px : it.hi).every((v, i, a) => i === 0 || a[i - 1] > v));

const opened = foldRows(rows, isKey, [[105, 109]], "ask");
const unfolded = items => items.filter(it => it.type === "row" && it.inFold).map(it => it.r.px);
ok("an opened range shows its rows in place, marked as unfolded", JSON.stringify(unfolded(opened)) === "[109,108,107,106,105]", JSON.stringify(unfolded(opened)));
ok("other folds stay folded", opened.filter(it => it.type === "fold").length === 1);
const head = opened.findIndex(it => it.type === "open");
ok("an opened fold keeps a header row (to collapse it again) right above its rows",
   head >= 0 && opened[head].lo === 105 && opened[head].hi === 109 && opened[head].rows.length === 5 && opened[head].usd === 15 &&
   opened[head + 1].type === "row" && opened[head + 1].inFold === opened[head].key, JSON.stringify(opened[head]));
ok("only opened folds get a header", opened.filter(it => it.type === "open").length === 1);

// the bug: the rows around / inside an opened fold change importance between refreshes
const K = (keys, extra = []) => [...rows.map(r => ({ ...r, key: keys.includes(r.px) ? 1 : 0 })), ...extra].sort((a, b) => b.px - a.px);
ok("stays open when its upper bounding row stops being key",
   JSON.stringify(unfolded(foldRows(K([104]), isKey, [[105, 109]], "ask"))) === "[109,108,107,106,105]", JSON.stringify(unfolded(foldRows(K([104]), isKey, [[105, 109]], "ask"))));
const lowerGone = foldRows(K([110]), isKey, [[105, 109]], "ask");
ok("stays open when its lower bounding row stops being key (only the opened prices unfold)",
   JSON.stringify(unfolded(lowerGone)) === "[109,108,107,106,105]" && lowerGone.filter(it => it.type === "fold").length === 1,
   JSON.stringify(lowerGone.map(it => it.type + (it.r ? it.r.px : it.key))));
const split = foldRows(K([110, 107, 104]), isKey, [[105, 109]], "ask");
ok("stays open when a row inside becomes key: both halves open, the key row shown",
   JSON.stringify(unfolded(split)) === "[109,108,106,105]" && split.filter(it => it.type === "open").length === 2 &&
   split.some(it => it.type === "row" && it.r.px === 107 && !it.inFold), JSON.stringify(split.map(it => it.type + (it.r ? it.r.px : it.key))));
ok("a new level appearing inside an opened range is shown open",
   unfolded(foldRows(K([110, 104], [R(106.5, 1)]), isKey, [[105, 109]], "ask")).includes(106.5));
ok("hiding one half of a split fold leaves the other half open",
   JSON.stringify(unfolded(foldRows(K([110, 107, 104]), isKey, cutRange([[105, 109]], 108, 109), "ask"))) === "[106,105]");

// next to the price (v0.9.1): the run between the mark and the nearest key row. Asks are listed
// far -> near, so theirs is the LAST run; bids near -> far, so theirs is the FIRST.
const nearAsk = foldRows(rows, isKey, [], "ask", true);
ok("near-price zone open: the asks between the last key row and the mark are shown",
   JSON.stringify(unfolded(nearAsk)) === "[103,102,101]" && nearAsk.filter(it => it.type === "fold").length === 1, JSON.stringify(unfolded(nearAsk)));
ok("it stays open when the price falls and new asks appear right at the mark",
   JSON.stringify(unfolded(foldRows([...rows, R(100.5, 1), R(100.2, 1)], isKey, [], "ask", true))) === "[103,102,101,100.5,100.2]");
ok("closed near-price fold is flagged near (opening it opens the zone)",
   foldRows(rows, isKey, [], "ask").filter(it => it.type === "fold").map(f => !!f.near).join() === "false,true");
const B = (px, usd, key) => ({ px, usd, key, side: "bid" });
const bids = [B(99, 1), B(98, 2), B(97, 3), B(96, 8e6, 1), B(95, 1), B(94, 1)];
const nearBid = foldRows(bids, isKey, [], "bid", true);
ok("bids: the near-price zone is the first run (above the first key row)",
   JSON.stringify(unfolded(nearBid)) === "[99,98,97]" && nearBid.find(it => it.type === "open").near === true &&
   nearBid.find(it => it.type === "fold").near !== true, JSON.stringify(nearBid.map(it => it.type + (it.r ? it.r.px : it.key))));
ok("bids: a near-price zone is only above the first key row", foldRows([B(99, 8e6, 1), B(98, 1), B(97, 1)], isKey, [], "bid", true)
   .filter(it => it.type === "open").length === 0);

// rows shown in the open near-price zone stay open after a key row appears between them and the mark
const zone = foldRows(rows, isKey, [], "ask", true);
const kept = keepNear([], zone);
ok("keepNear remembers the open near-price zone's prices", JSON.stringify(kept) === "[[101,103]]", JSON.stringify(kept));
ok("keepNear ignores other open folds", JSON.stringify(keepNear([], foldRows(rows, isKey, [[105, 109]], "ask"))) === "[]");
const drifted = foldRows(K([110, 104, 102]), isKey, kept, "ask", true);
ok("so they stay open when a new key row cuts them off from the mark",
   unfolded(drifted).includes(103) && drifted.some(it => it.type === "row" && it.r.px === 102 && !it.inFold), JSON.stringify(drifted.map(it => it.type + (it.r ? it.r.px : it.key))));

// range bookkeeping
ok("addRange merges overlapping ranges", JSON.stringify(addRange([[1, 3], [10, 12]], 2, 5)) === "[[1,5],[10,12]]", JSON.stringify(addRange([[1, 3], [10, 12]], 2, 5)));
ok("addRange keeps disjoint ranges sorted", JSON.stringify(addRange([[10, 12]], 1, 3)) === "[[1,3],[10,12]]");
const cut = cutRange([[100, 110]], 104, 106);
ok("cutRange removes the closed prices only", cut.length === 2 && cut[0][0] === 100 && cut[0][1] < 104 && cut[0][1] > 103.99 &&
   cut[1][0] > 106 && cut[1][0] < 106.01 && cut[1][1] === 110, JSON.stringify(cut));
ok("cutRange of a whole range empties it", cutRange([[100, 110]], 100, 110).length === 0);
ok("cutRange leaves other ranges alone", JSON.stringify(cutRange([[1, 2], [100, 110]], 100, 110)) === "[[1,2]]");

const single = foldRows([R(110, 9e6, 1), R(109, 1), R(108, 7e6, 1)], isKey, [], "ask");
ok("a one-row fold just shows the row (no header)", single.every(it => it.type === "row") && single.length === 3);
ok("all key: nothing folds", foldRows(rows.filter(isKey), isKey, [], "ask").every(it => it.type === "row"));
ok("no key rows: one fold to the mark", (() => { const f = foldRows(rows.filter(r => !r.key), isKey, [], "ask"); return f.length === 1 && f[0].type === "fold" && f[0].rows.length === 8; })());
ok("empty side: no items", foldRows([], isKey, [], "bid").length === 0);
process.exit(fail ? 1 : 0);
