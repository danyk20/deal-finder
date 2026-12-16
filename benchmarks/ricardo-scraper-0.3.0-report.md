# ricardo-scraper 0.3.0: repeated scrapes become very slow or stall

Reported 2026-12-16, from the Deal Finder project, which calls `ricardo_scraper.scrape()` as a library.

## Summary

With 0.3.0, the first two scrapes took about half as long as with 0.2.4. The third was slower than 0.2.4. The fourth had not finished after about 3.5 minutes, so we stopped it. Nothing was printed to explain the delay.

The leading suspect is Cloudflare challenging the parallel browsers, combined with long, unlogged waits in `BrowserSession.goto()`. **This is not confirmed.** We did not capture page titles, screenshots or stack traces.

**Requested:**

1. Find out what the workers are waiting on.
2. Make the number of browsers configurable, with a safer default.
3. Log challenge waits, and put a limit on the total time.

## Measurements

Each search was one `scrape()` call that started and closed its own browsers. Every completed search returned 5 listings.

| # | Query | 0.2.4 | 0.3.0 |
|---|---|---|---|
| 1 | Dyson V11 | 49.0 s | 23.0 s |
| 2 | Herman Miller Aeron | 41.6 s | 19.3 s |
| 3 | Brompton | 41.8 s | **69.0 s** |
| 4 | Thule Chariot | 41.6 s | **stopped after about 3.5 min, unfinished** |
| 5 | Sony WH-1000XM4 | 51.0 s | not run |

Limits of this comparison:

- **Each search ran once per version.**
- **The spacing differed.** In the 0.3.0 run, searches were 5 s apart. In the 0.2.4 run, searches on other sites ran in between, so Ricardo searches were roughly 15-45 s apart. The shorter gaps may have contributed to the slowdown.
- **The 0.3.0 run came about an hour after the 0.2.4 run**, from the same machine.

## What we saw during the stalled search

- Five Camoufox browsers were running, which matches 5 listings on an 8-core machine.
- They were about 3 min 20 s old and still active, at roughly 0-15% CPU each. Some of their content processes were only 14-17 s old, so pages were probably still being loaded or reloaded. This looks more like slow retrying than a complete deadlock.
- The 1-minute load average was 31.9, and macOS reported 40% of memory free. Local overload may have contributed.
- The first three searches logged no warnings. **Warnings from the fourth are unknown:** our benchmark saves them only when a search finishes, so any network-retry warnings were lost.

## Environment

| | |
|---|---|
| Machine | Apple M2, 8 cores, 16 GB RAM, macOS 27.3 |
| Python | 3.13.0 |
| ricardo-scraper | 0.3.0 (compared with 0.2.4) |
| camoufox / playwright | 0.4.11 / 1.60.0 |
| Browser build | 152.0.4-zeta.1 (the pinned build) |

## Reproduce

This makes live requests to ricardo.ch. Let the connection rest first, and stop it if a search passes 3 minutes.

```python
import logging
import time

from ricardo_scraper import scrape

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(threadName)s %(message)s")

for query in ["Dyson V11", "Herman Miller Aeron", "Brompton", "Thule Chariot", "Sony WH-1000XM4"]:
    start = time.perf_counter()
    result = scrape(query, locale="de", detail=True, category=None, max_results=5,
                    delay=1.5, verbose=True, headless=True)
    print(f"{query}: {time.perf_counter() - start:.1f}s, {len(result.listings)} listings", flush=True)
    time.sleep(5)
```

## Possible causes

Line numbers refer to `ricardo_scraper.py` in 0.3.0.

### 1. Cloudflare challenges plus long silent waits (most likely)

- `_worker_count()` (line 278) returns `os.cpu_count()`. `delay` applies per browser, so 5 browsers load pages at almost the same time. The 0.3.0 changelog itself warns that this makes a block more likely.
- While the page title looks like a challenge, `goto()` (line 207) waits up to 10 × 2 s, and does so for up to 4 attempts. That is **80 s of waiting per call, plus page load time, with no log message**.
- It then returns normally, even if the challenge never cleared. `extract_product_jsonld()` waits another 3 s and returns `None`.
- `visit_all_listings()` (line 765) now gives each such listing a second try. That makes **about 166 s of waiting per blocked listing**, before page load time. A blocked search page can add another 80 s.

Together, these waits are long enough to explain a search of 3.5 minutes or more without a deadlock.

### 2. Overloaded machine

Each browser starts several processes. Slow page loads could trigger the 60 s navigation timeout, which `goto()` retries up to 3 times. Those retries do log a warning, but we would have lost it for search 4.

### 3. A browser that stops responding

`page.title()` and `page.evaluate()` are called without a time limit, and `_BrowserPool.close()` (line 407) calls `thread.join()` without one. One unresponsive browser could therefore block the whole scrape. We have no direct evidence of this.

## Suggested investigation

1. Log, for each `goto()` call: worker, URL, attempt, HTTP status, page title and elapsed time. A title such as "Just a moment..." would confirm cause 1.
2. If a scrape passes 90 s, save a screenshot from the worker's own thread and dump all thread stacks with `faulthandler.dump_traceback(all_threads=True)`.
3. Compare 1, 2, 3 and 5 browsers, with the same gap between searches and a rest period between configurations. Run 1 browser on 0.3.0 too: it separates the effect of parallel loading from the other 0.3.0 changes.
4. Repeat one slow configuration with 60 s between searches, to see whether the request rate matters.

Please keep the number of live requests small, and stop when a block is confirmed.

## Suggested changes

1. **Add a `workers` argument** to `scrape()` and a `--workers` CLI option. Default to a small fixed number, such as 1 or 2, unless testing shows more is reliable. The CPU count says nothing about how many requests ricardo.ch accepts.
2. **Log a warning** when a challenge page is detected, and again when `goto()` gives up on it.
3. **Report a block clearly.** Raise a specific error, or set the listing's `error` field, instead of treating it as "no product data". A blocked first search page currently looks the same as a search with no results.
4. **Back off across all workers** when one is challenged, for example by continuing with a single browser. Don't immediately retry blocked listings in parallel.
5. **Add an overall time limit** to `scrape()`, returning the listings collected so far.

Please keep the 0.3.0 fix that reads location, seller and attributes from `__next_f`. Deal Finder needs those fields.

## Done when

- The cause of the stall is identified from logs, page titles or stack traces.
- Callers can set the number of browsers.
- Five searches in a row, with 5 listings each and 5 s between them, finish without a stall at the default setting. Ideally each takes no longer than with 0.2.4 (about 42-51 s).
- A blocked scrape ends within a known time and says that it was blocked.
- Tests without network access cover the worker limit, the challenge warning, the block error and the time limit.
