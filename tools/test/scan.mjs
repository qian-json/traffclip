// Scan check against the live DOTD streams: two scans of one region, results, learned views,
// and the cache across a reload. Run from the repo root: node tools/test/cdp.mjs tools/test/scan.mjs
export default async ({ ev, sleep, cdp }) => {
  const check = (label, ok, got) => {
    console.log(`${ok ? 'ok  ' : 'FAIL'} ${label}${ok ? '' : ` (got ${JSON.stringify(got)})`}`);
    if (!ok) process.exitCode = 1;
  };
  const scan = () => ev(`new Promise((r) => { runScan(true); const t = setInterval(() => { if (!scanState.running) { clearInterval(t); r(true); } }, 500); })`);
  const views = () => ev(`(async () => { let n = 0, k = 0; for (const c of cams.filter((c) => c.region === 'Alexandria')) { const h = await scanDb.get('views', c.id); if (h) { k++; n += h.views.length; } } return [k, n]; })()`);

  await ev(`setRegion('Alexandria'); 1`);
  const n = await ev(`cams.filter((c) => shows(c, false)).length`);
  check('Alexandria on screen', n > 10, n);

  await scan();
  const first = await ev(`({ at: !!scanState.at, scanned: scanState.scanned, odd: scanState.results.size, unclear: scanState.unclear })`);
  check('first scan finishes', first.at && first.scanned > 0, first);
  const [seen, kept] = await views();
  check('every judged camera remembers its view', seen === first.scanned - first.unclear && kept === seen, [seen, kept, first]);
  const sorted = await ev(`[...scanState.results.values()].every((r, i, a) => !i || rank(a[i - 1], r) <= 0)`);
  check('results ranked', sorted);

  await scan();
  const second = await ev(`({ scanned: scanState.scanned, odd: scanState.results.size, moved: [...scanState.results.values()].filter((r) => r.moved).length })`);
  const [, kept2] = await views();
  check('second scan matches most views to the first', kept2 < seen + 3, [seen, kept2]);
  console.log(`     first: ${first.odd} unusual of ${first.scanned}; second: ${second.odd} unusual, ${second.moved} moved`);

  await cdp('Page.reload');
  await sleep(2500);
  const restored = await ev(`scanState.results.size`);
  check('results survive a reload', restored === second.odd, [restored, second.odd]);
};
