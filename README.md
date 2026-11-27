# AI Growth Engine

Two growth tools in one small app. The first measures how a brand shows up in AI assistant answers for a fixed set of buyer questions, and what the answers that leave it out cite instead. The second takes an inbound lead, checks who it really is, scores it on written rules, routes it and drafts a first message.

Rebuilt in November 2026 from an earlier prototype I made in August; the history starts at this public version. The two tools sit together because both answer where demand comes from and what to do with it next. The example brand is Bilance, a European budgeting app, chosen because it is a real challenger in a crowded category. This project has no affiliation with Bilance.

## Run it

**10 seconds, nothing to install.** Open the [report online](https://m7mdwb.github.io/ai-growth-engine/report.html), or download [`docs/report.html`](docs/report.html) and open it in a browser. It is one file with the data baked in. All four tabs work. Lead names, emails and drafts are redacted in this export.

**60 seconds, the app with the shipped demo data.** Needs Python 3.12 or newer.

```bash
pip install -r requirements.txt
uvicorn web.app:app --port 3010        # then open http://127.0.0.1:3010
```

No keys and no setup. On first start the app copies `data/demo.db` to a working database and renders from it. Buttons that collect new data return a declared seam until keys are added.

**Live.** Copy `.env.example` to `.env` and add keys.

```bash
python scripts/probe.py               # one real call per integration, PASS or FAIL
python -m aeo.run --limit 2 --engine claude   # a cheap rehearsal
python -m aeo.run                     # a full collection, about $3
python -m aeo.leads                   # the five fictional sample leads, about $0.10
python -m aeo.report                  # standalone HTML to out/report.html
pip install pytest && python -m pytest -q   # offline tests, no keys
```

## The example result

One collection on 27 November 2026, asked as a user in the Netherlands, on Claude with web search and Google AI Overviews. Ten buyer questions, the first four asked three times per engine: 36 readings in all.

**Bilance appears in 3 of 10 buyer questions.** It was linked on two, "best budgeting app that connects to European banks" and "best YNAB alternative in Europe", and named without a link on "best budgeting app in Europe". It was absent from the other seven, including the shared household budget, subscription tracking and AI assistant questions, which match features on its own site. On the two branded control questions it was linked by both engines every time, which is why controls are kept out of the count.

The apps named most often were YNAB (22 readings), Spendee (15), Wallet by BudgetBakers (14) and Monarch Money (13).

On the seven lost questions, the answers cited 150 sources. Each domain is sorted by a lookup table in the config, which I extended by hand after the run:

| Kind of source | Citations | Top domains |
|---|---|---|
| Other apps', banks' and vendors' own sites | 62 | joingerald.com, quicken.com, ramseysolutions.com, expense-budget-tracker.com, monavio.app |
| Blogs, roundups and other unclassified sites | 40 | blog.send.win, envelopebudgeting.com, thebrandsandbands.com, robberger.com, phroogal.com |
| A tracked competitor's own site | 15 | rocketmoney.com, monarch.com, emma-app.com, lunchmoney.app, copilot.money |
| Community and social | 15 | reddit.com, youtube.com, facebook.com, open.spotify.com, quora.com |
| Major press and finance media | 12 | forbes.com, cnbc.com, tomsguide.com, usnews.com, which.co.uk |
| App stores, review and comparison sites | 6 | play.google.com, apps.apple.com, saasworthy.com, alternativeto.net |

The largest block is other companies' own guides and comparison pages, so on these questions Bilance is competing with other apps' content as much as with third-party reviews. On the Google side, 48 of the 80 domains the AI Overviews cited on benchmark questions (60%) also ranked organically for the same question, so ordinary SEO carries over. The recommendations on the page follow from these tables, and all 60 domains they quote as evidence were checked against the run's citations.

Read it with its limits: one day, two engines, ten questions. In this run, 5 of the 20 Claude answers came back with search results but no citation objects, because the model routed its searches through code execution. Those readings could be mentioned but never linked. The AI Overviews text can also include the titles of its source cards, so a brand named only in a card title still counts as mentioned. A later commit restricts the search tool to direct calls, which fixed it on a retest, but this run predates the fix. The run cost $3.38 in API usage, $3.29 of it Claude and $0.09 Apify.

## AI visibility: how it works

```
config/queries.yaml   10 buyer questions, 2 branded controls, brand rules, competitor seeds
      |
aeo/engines.py        Claude with web search, Google AI Overviews (via Apify), 2 declared seams
      |
aeo/analyze.py        classify each answer, count the benchmark, sort cited sources, score
      |
aeo/db.py             SQLite: runs, observations, citations, competitors, recommendations
      |
aeo/recommend.py      a model writes 3 to 5 moves from the tables; a lookup checks its evidence
```

- **The question set is a contract.** Queries, brand aliases, seeds and owned domains are hashed into `query_set_hash`. Runs under different hashes are never drawn on one trend line.
- **Reported as a count.** "Appears in 3 of 10" keeps the denominator on the page. Branded questions such as "what is the Bilance app" are asked as controls and never counted.
- **Linked and mentioned are different states.** Linked means the answer carried a link to one of the brand's domains. Mentioned means it named the brand without one. They need different fixes.
- **Not measured is not absent.** An engine without a key, an error or an empty answer is stored as `unmeasured` and left out of every rate.
- **Repeats.** The first four questions are asked three times per engine. The page shows how many repeated cells disagreed with themselves, which is the noise floor.
- **The cited domains are the output.** For every lost question, each cited domain is sorted into review site, competitor site, press, community or editorial by a lookup table in the config.
- **The score.** Presence 40, citation quality 30, citation share 20, answer rank 10, with weights in the config. A component that cannot be measured is held out of the denominator instead of scored as zero.
- **Cost comes from each response.** Each observation stores its token usage and cost, and Apify's billed cost per run. `run.max_usd` stops a collection before it spends past the cap.

## Lead engine: how it works

```
name + work email
  -> domain check            personal mailbox: disqualified, no paid call
  -> Serper                  proposes a LinkedIn profile
  -> Apify                   reads the person, then the company
  -> reconcile               company website vs email domain, profile name vs mailbox
  -> disqualifiers           blocked roles, excluded industries, headcount floor (reconciled records only)
  -> score and route         arithmetic over config/leads.yaml
  -> draft                   the model infers pain points and writes a first message
```

- **Rules decide, the model writes.** The score is arithmetic over `config/leads.yaml`, so the same lead scores the same every time and every point shows its source. The model never sets the score, the route or the SLA.
- **Search only proposes.** The top hit for a name is often a different real person, whose record would score well. A record is accepted only if the company's website matches the email domain and the profile name matches the mailbox. A mismatch, or a profile with no name to compare, goes to a person.
- **Fit and intent are separate gates.** A large company with the right title cannot route hot without first-party behaviour such as a demo request.
- **Unknown is not zero.** A factor that could not be measured is listed as a gap. Revenue, valuation and funding are never asked of any source or model.
- **Headcount growth needs two readings.** Each lookup stores a snapshot, and growth is computed once a second reading at least seven days older exists.
- **The draft must cite its facts.** The model lists the record fields it used, and a draft that cites none is flagged.

The ICP in `config/leads.yaml` is an example for a made-up B2B SaaS seller. The five sample leads are fictional people at invented `.example` domains. Each carries a fixture record in place of a live lookup and then passes through the same gates as a real lead, which exercises five routes: hot, warm, disqualified, human review and revisit in six months.

## Declared seams

A seam is a part that is designed but not connected. It is stored and drawn as "not measured", never as a zero.

| Seam | State |
|---|---|
| ChatGPT and Perplexity engines | No adapter yet. Enabled in the config so the grid shows them as not measured. |
| Any engine or lead step without its key | Returns a seam with the reason; the shipped data still renders. |
| AI Overview sources | The scraper often returns the overview text without its source links. Those answers can be mentioned but not linked. |
| EU contact data with consent status | Listed in the enrichment waterfall, not built. |

## Limits

- One collection is a snapshot. Assistant answers change from day to day, and ten questions on two engines is a small sample. Read the result as a baseline.
- Competitors are counted only from the seed list. An app that is not seeded appears only as a cited domain.
- Brand and competitor matching is word-based. It cannot tell praise from criticism.
- Google AI Overviews come through a third-party scraper whose output shape changes.
- The lead engine depends on LinkedIn scrapers on Apify. Scraping personal data needs a lawful basis in the EU; this prototype has none beyond a demo, so its working database is gitignored and the shipped data is fictional.
- The local API has no authentication. Run it on your own machine only.
- No production results are claimed. Nothing here has run against a live funnel.

## Layout

| Path | What it is |
|---|---|
| `config/queries.yaml` | the AI-visibility contract: brand, seeds, engines, score weights, questions |
| `config/leads.yaml` | the lead policy: ICP, disqualifiers, routing, enrichment, fictional samples |
| `aeo/` | engines, analysis, collector, lead engine, enrichment, storage, report export |
| `web/` | FastAPI app and the single-page dashboard |
| `scripts/probe.py` | one real call per integration |
| `scripts/make_demo_db.py` | builds `data/demo.db` and `docs/report.html`, then checks both for personal data |
| `tests/` | offline tests |

## Credits

Built by Mohamed Bondok, with Claude Code doing the implementation. MIT licence.
