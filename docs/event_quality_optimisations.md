# Event quality & crawl optimisations

Design doc for accuracy and crawl-cost improvements in `listgen` / `poc/backend`.  
**Status:** agreed slice implemented (presence, domain memory, hopeless prefilter, keyword gate, skip log). Listing-domain expansion still deferred.

---

## Goals

1. Keep fewer non-events in exports (Švica-class noise).
2. Spend less crawl time on hopeless / duplicate hosts.
3. Make every drop/skip auditable so we can tune without guessing.

Non-goals (deferred): growing `LISTING_DOMAINS` and expanding listing pages into official URLs; full lead-cleanup Claude skill.

---

## Pipeline stages (where gates apply)

```
Discovery (DDG)
  → soft filters / url_score / geo bonus
  → listing expand (known LISTING_DOMAINS only)
  → links CSV + deduped crawl queue
       [A] queue prefilter (don’t crawl)
  → crawl site (multi-page, same domain)
       [B] keyword gate (first page OR root) — don’t crawl deeper / don’t export
       [C] event presence (date + city allowlist) — don’t export
       [D] domain memory (one crawl per host / denylist)
  → extract contacts → confidence → lead rank
       [E] lead-level drops (future: email↔host, roles) — drop lead, crawl already done
  → export + skip log
```

### Drop lead vs don’t crawl

| Decision | Meaning | When |
|----------|---------|------|
| **Don’t crawl** | Never fetch (or stop before deep crawl). URL marked done / skipped. | Hopeless URL, denylisted host, domain already crawled this run, mill pattern, keyword gate fail with no JSON-LD Event |
| **Drop lead** | Pages may have been fetched; nothing (or no lead row) goes to Conferences/Leads export. | Presence fail (no date/city); later contact-quality rules |
| **Keep** | Export conference (+ leads if emails found). | Passed keyword (or JSON-LD Event) **and** presence |

Keyword miss with JSON-LD `@type=Event` → **keep going** (treat as pass for keyword gate).

---

## Already implemented

### 1. Event presence hard gate
- **Module:** `poc/backend/event_presence.py`
- **Rule:** day-level event date **and** city from country `city_allowlist` (expanded ~50+, aliases) on **any** crawled page of the site.
- **Hour:** optional; `+15` confidence if a clock time appears anywhere (`TIME_PRESENCE_BONUS`).
- **Wired in:** `pipeline.run_crawl_phase`, `listgen/runner.py` (skip export + fill `event_date` / `venue_city`).
- **Data:** `listgen/countries/europe.json` → `city_allowlist`; search still uses short `cities` list.
- **API:** `listgen/country_data.get_city_allowlist(country)`.

### 2. Same-run domain memory + persistent denylist
- **Module:** `listgen/domain_memory.py`
- **Same run:** at most **one crawl URL per host** (best `url_score`); after a host is crawled, other URLs on that host are skipped (first crawl already follows same-domain pages).
- **Future runs:** mill/listing **path/host patterns** → `listgen/output/domain_denylist.json`.
- **Presence fail:** same-run skip only; permanent deny only if mill/listing pattern.
- **Settings:** `crawl.one_url_per_domain`, `crawl.domain_denylist_file`.

### 3. Listing gateways (existing, limited list)
- **Config:** `LISTING_DOMAINS` / tickets in `poc/backend/config.py`
- **Behaviour:** resolve official outbound links; do not treat listing page as organizer site.
- **Not expanded in this workstream:** growing that list from Švica aggregators (deferred).

### 4. Queue prefilter: hopeless URLs (**don’t crawl**) — **SHIPPED**
- **Module:** `poc/backend/url_prefilter.py`
- Host / path / file / scheme denylists; applied in `build_crawl_queue` and runner.
- Reasons: `hopeless_host`, `hopeless_path`, `hopeless_file`, `hopeless_scheme`.

### 5. Keyword gate (first **or** root; JSON-LD Event exception) — **SHIPPED**
- **Modules:** `poc/backend/event_keyword_gate.py`, `poc/backend/event_keywords.py`
- Probe start URL + site root before deep crawl; pass on synonym hit or JSON-LD `@type=Event`.
- Language pack = region `event_synonyms` + EN + `CONFERENCE_KEYWORDS` + settings `extra_event_synonyms`.

### 6. Skip / drop reason log — **SHIPPED**
- **Module:** `listgen/skip_log.py`
- JSONL at `output.skip_log_file` (stamped per run); end-of-run counts by `stage/reason`.

### 7. Parallel crawl workers — **SHIPPED** (default off)
- **Setting:** `crawl.workers` in `settings.json` (1–8, default **1**), or `--crawl-workers N` on the command line (the flag wins).
- **Why:** the crawl phase is network-bound and ran one site at a time: about 50–60 h for a 8–10k-site queue (Jun–Jul 2026 runs) and about a day for the 5.5k-site November queue at the 16 s per site measured below. (The November run itself ended after ~13 h only because ~3,450 sites failed instantly in two network drops — see section 8. Of the sites it did fetch, the keyword gate rejected roughly two thirds.)
- **Module:** `listgen/parallel.py` (`run_pipelined`) + `_crawl_target` / `prepare_target` / `finish_target` in `listgen/runner.py`.
- **How it splits the work:**
  - *main thread* — skip rules (domain memory, hopeless URLs), then all writes: journal, checkpoint, dedup index, domain memory and denylist, workbook, links CSV.
  - *worker threads* — gateway resolution, the start/root probe, keyword gate, `crawl_site`, presence gate, extraction, row building. Workers touch no run state; the skip log is locked.
- **`workers = 1`** runs everything inline in the old order. It produces the same workbook rows, skip counts, done keys and console output as before this change (checked against the previous runner).
- **Same host:** two targets on one host are never fetched at once; the second waits and is then checked against domain memory exactly as a serial run would. Official sites that a gateway resolves to are not checked against in-flight hosts, so two gateways resolving to the same site can both crawl it; the dedup index drops the duplicate rows.
- **Ctrl-C / crash:** sites still in flight are not marked done, so a resume crawls them again (at most `workers` sites). A worker that is mid-fetch finishes or times out in the background before the process exits.
- **Cost:** each worker may start its own headless Chromium for JS-rendered sites (typically a few hundred MB each). Start with 3–4 and watch memory. Parsing is CPU-bound under Python's GIL and the journal/checkpoint writes stay serial, so expect a few times faster, not N times. **Measured** on 100 random sites of the November queue (journal-resume mode, real network): 1 worker 27.3 min; 4 workers 6.4–8.5 min (3.2–4.3x faster over four runs). Peak memory including Chromium: about 0.75 GB with 1 worker, 1.2–1.9 GB with 4 (budget 2 GB). Results matched: the same 16 conferences and 11 leads in every run, and 99 of 100 sites ended with the same outcome (the one other site was crawled shallower by the serial run, a transient site response; re-run serially it matched).
- **Output differences with N > 1:** the order rows are added and which of two *duplicate* rows is kept can differ between runs. Each site's `[crawl i/N]` line and progress lines are printed together when the site finishes, in completion order (a slow site does not hold back the others), not while it is fetched; skip lines are still printed at dispatch.
- **Thread safety — trafilatura is serialised.** `trafilatura.extract` parses with one module-level lxml parser shared by every caller, and lxml parsers must not be used by two threads at once. Unlocked, a 4-worker crawl died in about 1 of 3 real runs (exit `0xC0000005`, access violation inside `lxml.etree`, seconds after the start), and about 3% of fresh 4-thread processes crashed in isolation. `crawler._extract_text` now holds a lock around that one call (0 crashes in 200 launches); BeautifulSoup builds its own parser per call and needs none. Any new code that calls trafilatura (or shares an lxml parser) from the crawl threads must go through the same lock.
- **Not parallelised:** discovery (DuckDuckGo search). It is rate-limited and parallel queries risk a block.

### 8. A failed fetch is not a verdict on the site — **SHIPPED**
- **Problem:** every fetch error became "no pages", and the site was marked done. On 24 Nov 2026 two network drops put 3,451 of 5,472 sites in that state within two minutes of run time.
- **Modules:** `poc/backend/fetch_errors.py` (which errors may pass later), `listgen/netguard.py` (pause while offline), `_crawl_target_guarded` in `listgen/runner.py`.
- **Retryable:** DNS failure, refused or reset connection, timeout, HTTP 408/429/500/502/503/504. A 404, 403 or 410 is still an answer about the site and is recorded as before.
- **Behaviour:** a site whose fetch failed is **not** marked done; the skip log gets `fetch/unreachable` and the end of the run says how many are pending. Resume retries them. Permanently dead domains therefore stay pending and are tried again on each resume.
- **Offline:** if a fetch fails and no connectivity check URL answers (`netguard.CHECK_URLS`), the crawl pauses until one does, then retries that site. Ctrl-C works while paused.
- **Repairing an older run:** `python -m listgen.requeue` shows which sites of the latest run were never fetched (`keyword_gate/no_pages`, plus ticket/listing pages whose outcome is not logged by URL); `--apply` backs up the run files to `listgen/output/backup_requeue_*/` and takes them off the done list; then `python -m listgen` resumes. Not while a crawl is running.
- **Known limit, unchanged:** if middle checkpoint parts (`checkpoint_*_partN.json`) have been deleted, the runner stops reading at the gap and does not see the newest done list, so a plain resume re-crawls the whole queue. `listgen.requeue --apply` reads past the gap and writes the done log, which the runner does use.

### 9. Settings that were silently ignored — **SHIPPED**
- **Problem:** `search.results_per_query` (50), `search.max_queries`, `crawl.max_pages_per_site` (12), `crawl.listing_max_per_run` (25) and `crawl.site_timeout_seconds` (180) never took effect. `apply_settings` rebinds `backend.config.NAME`, but the backend modules had already copied the defaults with `from backend.config import NAME` (15, 30, 10, 3 and 120). The Nov run therefore used the defaults; the highest search rank in its links file is 15. `extraction.use_llm: false` and `search.extra_event_synonyms` were lost the same way (the keyword gate never saw the extras).
- **Fix:** those modules read `config.NAME` at the point of use (`_config.NAME`), the LLM switch is a flag inside `config.is_llm_extraction_enabled` (`set_llm_extraction_override`), and the extra synonyms are updated in place. `scripts/test_settings_apply.py` checks every one of them and fails if a module copies an overridden name again.
- **Effect, measured:** one live query with `results_per_query: 50` returned 37 hits (was capped at 15).
- **3-month scopes:** `listgen/settings_2027_q1.json` … `q4.json` (Jan–Mar … Oct–Dec, `months_mode: all`, 220 tasks each, `crawl.workers: 4`). Each has its own file names (`results_2027_q1.xlsx`, `checkpoint_2027_q1.json`, …) and its own never-created `latest_run_file`, so a resume cannot attach to another run. Run with `python -m listgen listgen/settings_2027_q1.json`; run it again to resume. Hosts already in any `results_*.xlsx` in `listgen/output/` are skipped (`use_prior_results`), so later quarters build on the earlier ones. The presence gate prefers a date inside the quarter's three months and otherwise falls back to any date in the same year (`event_presence.choose_event_date`, pinned by `test_same_year_date_is_kept_when_month_misses`); only a page whose dates are all in other years is dropped (`outside_target_months`). So a Jan–Mar run also exports events dated later in the same year: 145 of 1,116 conference rows in the Q1 run.
- **Queries per city and field:** the quarter files use `query_mode: exhaustive` (64 queries; `sampled` would be 21). Measured live on Berlin + Healthcare, Jan–Mar, with the fixed settings: exhaustive 336 distinct search results, sampled 181 (only 59 in common), against about 230 found by the three Nov monthly tasks. Sampled over a quarter is therefore not an improvement; exhaustive is. It costs about three times the searches of sampled (220 tasks × 64 ≈ 14,000 searches per quarter), all serial with `request_delay_seconds` between them.
- **Search speed (measured 2026-12-10):** the first Q1 run took ~24.5 min per discovery task (~22 s per query, ~90 h for the quarter) although the 1.5 s delay and `results_per_query` were not the cause. Cause: every query was sent to all search engines through ddgs's aggregated mode, which waits for the slowest one, and from this network DuckDuckGo hangs on connect for ~21 s. Two more things hid it: ddgs 9.x has `bing` disabled, so `backend="bing"` silently meant "ask every engine" (a mis-measured 22 s row), and a timed-out request comes back from ddgs as "No results found". Engines that still answer: Yandex (~0.6 s, 10–14 hits per query), Yahoo (~0.8 s, intermittent); Brave, Google, Mojeek and Startpage return nothing instantly.
- **Fix:** `poc/backend/search_ddg.py` asks each engine separately and in parallel (`SEARCH_TIMEOUT_SECONDS` 8 s, was 25), merges and de-duplicates the answers, and pauses an engine that keeps failing: 3 timeouts/errors in a row, or 10 empty answers in a row, pauses it for 5 min (doubling up to 1 h; after a pause one failure pauses it again). A "no results" that took the whole timeout counts as a timeout. Engines the installed ddgs has disabled are never sent. Pauses live in memory, so a restart pays the first ~3 slow queries again. `scripts/test_search_backends.py` covers it (18 tests, no network).
- **Effect, measured on Berlin + Healthcare, Jan–Mar, exhaustive, links only:** ~3 min per task (was ~24 min); 820 raw links / 430 distinct URLs / crawl queue 284 (the earlier slow run: 650 / 338 / 142). A query takes 0.6–0.9 s once DuckDuckGo is paused, plus the 1.5 s delay, so a 64-query task is ~2.5–3 min, a quarter (220 tasks) roughly 10 h of discovery, and `sampled` (21 queries) roughly a third of that. Lowering `search.request_delay_seconds` shortens it further at the risk of the remaining engines rate-limiting.

### 10. English and native-language queries — **SHIPPED**
- **How languages are mixed:** a country profile lists its search languages (Germany: English + German; Switzerland: English, German, French). Per language every query is field word + event word + city + month, all in that language, plus one organiser query (`organizer contact` / `Veranstalter`) and year-only variants. In `exhaustive` mode that is 36 English + 28 German = 64 queries for a Germany task (English gets the settings' extra words meeting/seminar/workshop, German `tagung`). All queries go into one list, English first, to the same engines with the same region code (`de-de`, which biases toward the country, not the language); results are merged by URL, and the keyword gates accept the event words of both languages. If `max_queries` is set below the total, the German tail is cut first.
- **Problem:** the German field word was usually wrong. `get_field_terms` added the English word in lowercase as a second entry, and the query builder took list position 1 for every non-English language, so Healthcare, Pharmaceuticals, Security and Cybersecurity were searched in German with the English word (`healthcare konferenz Berlin Januar 2027`). The substring test `normalized in key` found "it" inside "security", so the IT field was searched as `security konferenz ...` (20 of the 220 tasks per quarter). Finance, Technology, Cancer, Bioinformatics and Engineering had no German word at all. Only AI (`KI`) was right. A country with three languages gave its second and third language the same word.
- **Fix:** `regions.get_field_term(field, lang)` returns the word for exactly that language, or the field as typed when there is none. Fields are matched by exact name, then by whole words (longest known field wins), plus a few aliases (`health`, `pharmaceutical`, `cyber security`). German words added for the six fields that had none (Finanzen, Technologie, Krebs, Bioinformatik, Ingenieurwesen; IT stays `IT`). Other languages still fall back to the English field word for those fields. The German words are my choices and live in `FIELD_TRANSLATIONS` in `poc/backend/regions.py`; change them there.
- **Effect, measured 2026-12-10 (live, Berlin, Jan–Mar, the 28 German queries, old word vs new word, scored against the 1,515 conference sites of the Nov run):** Healthcare (`healthcare` → `Gesundheit`) 173 → 130 distinct sites, 34 → 21 known conference sites; IT (`security` → `IT`) 134 → 142 sites, 17 → 18 known; Finance (`Finance` → `Finanzen`) 154 → 110 sites, 21 → 16 known. So the German words did **not** find more of the sites we already know, and the two query sets are complementary: only 53 of 130 sites (Healthcare) are in both, and of 41 known Healthcare sites only 7 are found by both. Caveat: the Nov run used the old words, so a "known conference site" test leans toward the old queries, and it does not measure which sites would be new, good leads. Decision (user, 2026-12-12): search German with both words.
- **Both words (option 2), `search.english_field_word_in_native_queries`, default on:** every non-English language is searched first with its native field word and then with the field as typed (`Gesundheit konferenz Berlin Januar 2027`, then `Healthcare konferenz Berlin Januar 2027`). A Germany task becomes 91 queries (36 English + 28 native-word + 27 typed-word German; the 28th typed-word query is a repeat of an English year-only one and is dropped), about +1 min per task at ~2.3 s per query. IT has the same word in both languages and stays at 63. Switzerland would search German and French each with both words. Set the key to `false` in a settings file to get back to 64. Present in `settings.json` and `settings_2027_q2..q4.json`; Q1 ran before this and used the old words. In `sampled` mode the month queries use the native word only; the base queries use both.
- **Not changed:** the English queries; tasks already finished keep the queries they were run with.

### 11. A page fetch that never finishes — **SHIPPED**
- **What happened (Q1 crawl, 2026-12-11):** 3,979 sites queued; the last site was dispatched at 08:57 and the run then printed nothing for 6.4 h until Ctrl-C. 3,792 sites were saved as done, 187 were not (about 170 earlier failed fetches that stay pending by design, plus the last few). One worker was stuck on `https://www.championat.com/hockey/_superleague/tournament/7092/teams/279586/result/` (queue position 3122); the other three workers finished everything else, and the main thread waits for the first finished worker, so a single stuck worker holds the end of the run. Reproduced with a local server that sends one byte per second: the old probe never returns.
- **Cause:** before a site is crawled, `run_crawl_phase` fetches its start page and root for the keyword gate (`probe_page` → `fetch_single_page`). `requests` only times out a connection that goes silent for 20 s, not one that keeps trickling bytes, and the 180 s `site_timeout_seconds` only wraps the crawl that comes after the gate. Nothing was logged while it waited.
- **Fix:** `probe_page` now has a hard overall limit, `PROBE_PAGE_TIMEOUT_SECONDS` (60 s, `poc/backend/config.py`), enforced on a daemon thread so an abandoned fetch cannot keep the process alive. A timeout is a retryable failure: the site is not judged, it stays pending ("could not be fetched — left pending") and is tried again on the next resume. `listgen/parallel.py` now names any site that has been in flight for 10 minutes (again every further 10) with a "Still waiting for <url>" line. Tests: `scripts/test_probe_deadline.py` (8 tests).
- **Not changed:** the serial path (`crawl.workers: 1`) has no stall message; other code in a worker that could block without limit (none found in the crawl phase) is not covered by the 60 s probe limit.
- **The process did not end after "Done." (Q2, 2026-12-13):** the run printed its summary and "Done.", then stayed alive for 30+ min with 0 % CPU and no log writes, which looked like a stalled crawl. Cause: a site that times out (`crawl_site`, 180 s) leaves its fetch on a non-daemon `ThreadPoolExecutor` thread, and a page that needed a browser leaves a Playwright driver (`node.exe`) running; Python waits for such threads at exit. All results were already saved. `python -m listgen` now ends with `os._exit` after flushing output and logs (`listgen/__main__.py`: `run` returns the exit code and still prints errors and the Ctrl-C traceback, exit code 130; `leave` flushes and exits). Test: `scripts/test_exit_after_done.py` (6 tests, one proves the old behaviour with a leftover thread). Not covered: `python -m listgen.requeue` and other entry points.

---

## Deferred

| Item | Why |
|------|-----|
| Expand `LISTING_DOMAINS` + listing→official for Švica aggregators | Test current gates first |
| Abort-only-on-first-page without root check | Replaced by first **or** root keyword rule |
| Email domain ↔ conference host match | Lead-quality; after event gates |
| Synonym/field tightening in settings | Product tuning; separate change |
| Claude lead-cleanup skill | Separate track |

---

## Config sketch (planned)

```json
"crawl": {
  "one_url_per_domain": true,
  "domain_denylist_file": "listgen/output/domain_denylist.json",
  "require_event_keyword": true,
  "keyword_check_root": true
},
"filters": {
  "hopeless_hosts": ["..."],
  "hopeless_path_markers": ["..."],
  "hopeless_extensions": ["..."]
},
"output": {
  "skip_log_file": "listgen/output/skip_log.jsonl"
}
```

Prefer code defaults in `poc/backend/config.py` (or `listgen/filters.py`) with optional settings overrides.

---

## Implementation order (when coding starts)

1. **Skip log** infrastructure (helper + wire existing domain_memory / presence skips).
2. **Hopeless URL prefilter** (host / path / file) → queue + log `dont_crawl`.
3. **Language pack helper** shared with query synonyms.
4. **Keyword gate** (start ∪ root text, JSON-LD Event exception) → log; separate from presence.
5. Tests: hopeless URLs; keyword EN/DE; JSON-LD bypass; log line shape.
6. Manual: small country/`--test` run; inspect skip_log reason histogram.

---

## Acceptance checks

- [ ] WhatsApp / Google Calendar / `.pdf` never enter deep crawl; appear in skip log.
- [ ] Company homepage with no event synonym and no JSON-LD Event is dropped; reason `keyword_gate`.
- [ ] Page with JSON-LD `Event` but weak wording still proceeds to presence gate.
- [ ] Real event: keyword on `/` only, date on `/agenda` → still exported.
- [ ] Second URL same host skipped; log `domain_already_crawled`.
- [ ] Run summary prints skip counts by reason.

---

## File touch list (expected)

| Area | Files |
|------|--------|
| Hopeless filters | new `poc/backend/url_denylist.py` or `listgen/url_prefilter.py`; `links_export.build_crawl_queue`; `runner` |
| Keyword + language | `event_presence.py` or new `event_keyword_gate.py`; `country_data` / `regions` synonym helper |
| Skip log | new `listgen/skip_log.py`; `runner` (+ optional pipeline) |
| Settings | `listgen/settings.json`, `settings_loader.py` |
| Tests | `scripts/test_url_prefilter.py`, `scripts/test_keyword_gate.py`, extend presence tests |

---

## Decision log

| Date | Decision |
|------|----------|
| 2026-07-29 | Hard gate: date + allowlisted city; hour = confidence bonus only |
| 2026-07-29 | One crawl per domain per run; mill patterns → persistent denylist |
| 2026-07-29 | Defer listing-domain expansion until after test |
| 2026-07-29 | Keyword on **first or root**; JSON-LD Event exempts keyword miss |
| 2026-07-29 | Separate don’t-crawl vs drop-lead; log all skips |
| 2026-07-29 | Document before implementing queue denylist + keyword gate + skip log |
| 2026-12-06 | Parallel crawl via `crawl.workers`, default 1 so existing runs are unchanged; discovery stays serial |
| 2026-12-06 | Real-data check (100 sites of the Nov queue): 4 workers 3.2–3.7x faster than 1, same 16 conferences / 11 leads. Found and fixed a native crash from concurrent trafilatura use (now locked) |
| 2026-12-07 | Fetch failures leave a site pending instead of done; crawl pauses while offline; `listgen.requeue` repairs older runs |
| 2026-12-09 | Five search/crawl settings (and `use_llm`, extra synonyms) were ignored because modules copied the defaults at import; now read at use, with a test. Added one settings file per 3-month scope |
| 2026-12-10 | Discovery was ~22 s per query because one dead search engine (DuckDuckGo from this network) held up every aggregated query. Engines are now asked separately with an 8 s timeout and paused when they keep failing: ~3 min per task instead of ~24 |
| 2026-12-10 | German queries used the English (or, for IT, the security) field word; each language now gets its own word, with German words for all 11 fields in settings.json |
| 2026-12-11 | A keyword-gate page fetch had no overall time limit and held the Q1 crawl for 6.4 h; probe fetches now stop at 60 s (site left pending) and workers stuck for 10 min are named in the log |
| 2026-12-13 | The Q2 process stayed alive after "Done." because timed-out fetch threads are not daemon threads; `python -m listgen` now exits itself once results are saved |
