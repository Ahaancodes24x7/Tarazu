# Tarazu

A free, open-source tool for settling gold and silver disputes between jewellers and karigars. When the metal that comes back does not match what was given out, Tarazu balances the pure metal and allows for scale and purity error. It then lists the record mistakes that could explain the gap and suggests the quickest check that would settle it.

It never accuses anyone. Metal is "unaccounted for", never "missing", "lost" or "stolen". Both sides can review the same screen. The workshop operator records their assent. It works offline, on a phone, in English, Hindi and Punjabi.

![The workshop view](pitch-deck/images/workshop.png)

Showing it to someone? [DEMO.md](DEMO.md) has the exact steps for a 7-minute and a 2-minute demo.

## Contents

1. [The problem](#the-problem)
2. [How Tarazu works](#how-tarazu-works)
3. [A worked example](#a-worked-example)
4. [The four ideas inside the engine](#the-four-ideas-inside-the-engine)
5. [Life of a case](#life-of-a-case)
6. [Architecture](#architecture)
7. [Screens](#screens)
8. [Reproduce the simulated evaluation](#reproduce-the-simulated-evaluation)
9. [Run it](#run-it)
10. [The Android app](#the-android-app)
11. [Running the physical trial](#running-the-physical-trial)
12. [Tests](#tests)
13. [What is where](#what-is-where)
14. [Evaluation and deployment limits](#evaluation-and-deployment-limits)
15. [What comes next](#what-comes-next)

## The problem

In jewellery job work, a jeweller gives a karigar a weighed amount of gold or silver. The karigar returns finished pieces, scrap and sweepings, and both sides agree a small loss (wastage) in advance. When the numbers do not match, there is a dispute.

```mermaid
flowchart LR
    A["Jeweller issues<br/>100.000 g of 22 K gold"] --> B["Karigar works<br/>melting, soldering, polishing"]
    B --> C["Metal returns<br/>95.000 g jewellery<br/>+ 4.000 g scrap"]
    C --> D{"Do the books<br/>balance?"}
    D -- "No: 0.916 g pure gold<br/>is unaccounted for" --> E["Today: settled by memory<br/>and pressure.<br/>The karigar usually pays."]
    D -- "With Tarazu" --> F["Evidence both sides can see:<br/>is the gap real, what could<br/>explain it, what to check first"]
```

Ledger software today records that the balance is off. It cannot tell whether the gap is real or just scale error, what could have caused it, or what to check first.

| What a dispute needs | Paper ledger | Fixed-tolerance spreadsheet | Tarazu |
|---|---|---|---|
| Separates a real gap from scale and purity error | No | One fixed number | Yes, for every weighing |
| Lists what could explain the gap | No | No | Yes, 9 causes |
| Says which check to do next | No | No | Yes, ranked |
| Same screen for jeweller and karigar | Two copies | No | Yes |
| History cannot be overwritten | Ink only | No | Yes, append-only |
| Wording that never accuses, in Hindi and Punjabi | Depends | No | Yes |

## How Tarazu works

```mermaid
flowchart TD
    S["Slips: photo, weight,<br/>unit, purity"] --> U["Convert units at the edge<br/>tola, masha, ratti to grams<br/>keep the original entry"]
    U --> L[("Append-only<br/>event ledger")]
    L --> B["Balance the pure metal<br/>as a range, using each<br/>scale's measured error"]
    B --> Q{"Is the whole range<br/>inside the agreed<br/>wastage?"}
    Q -- Yes --> OK["Balanced.<br/>Stay silent: no false alarm"]
    Q -- No --> X["Find explanations:<br/>small record changes that<br/>close the gap exactly"]
    X --> N["Pick the next check:<br/>most information<br/>per minute of effort"]
    N --> R["Record what the check found"]
    R --> C{"One explanation<br/>left?"}
    C -- "Not yet" --> N
    C -- Yes --> A["Append the fix as a<br/>new correcting record"]
    C -- "Budget used up or<br/>two cannot be separated" --> UN["Say 'unresolved' and<br/>list what is left.<br/>Never guess"]
    A --> SG["Settlement draft"]
    SG --> J["Jeweller signs"]
    SG --> K["Karigar signs"]
    J --> F["Final"]
    K --> F
```

## A worked example

This is the sample case used in the app and in the walkthrough. The figures are illustrative.

| Step | Record | Gross weight | Purity | Pure metal |
|---|---|---|---|---|
| 1 | Issued to karigar | 100.000 g | 0.916 | 91.600 g |
| 2 | Jewellery returned | 95.000 g | 0.916 | 87.020 g |
| 3 | Scrap returned | 4.000 g | 0.916 | 3.664 g |
| | Not accounted for | | | 0.916 g |

```mermaid
pie showData
    title Where the 91.600 g of pure gold went
    "Jewellery returned" : 87.020
    "Scrap returned" : 3.664
    "Not accounted for" : 0.916
```

The point difference is 0.916 g. The interactive [worked example](http://127.0.0.1:8000/demo.html) calculates the residual interval, candidate explanations, and next check from its current inputs.

## The four ideas inside the engine

### 1. Only pure metal has to balance

Copper and other alloy metals change the total weight but not the gold or silver in it. Every record is converted to pure metal:

```
pure metal = net weight × purity
gap = pure issued − pure returned − pure scrap − pure still at the bench − agreed wastage
```

Weights are stored as whole micrograms and calculated with exact decimals. Ordinary floating-point numbers, which can round, are never used for a settlement.

### 2. A gap is a range, not a single number

A weighing supplies a mass and its uncertainty bound. Purity has its own bound, taken from the assay or other documented evidence. Tarazu multiplies the nonnegative mass and fineness intervals and sums their contributions. When the loss agreement is percentage-based, it applies the same issued mass to both the issue and loss terms. An interval that includes zero is consistent with the agreement. A strictly positive interval indicates an unaccounted amount, and a strictly negative interval indicates a surplus. The propagation follows the measurement-model approach in the GUM and uses bounding intervals. [JCGM 100:2008](https://www.bipm.org/documents/20126/2071204/JCGM_100_2008_E.pdf)

Calibration uses the larger of scale readability and the maximum observed absolute error on a certified check weight. Each session reports a one-sided 95% lower limit for the fraction of readings it covers, assuming independent readings under the same conditions. The working bound uses the largest recorded session bound for that scale. [Wilks, 1941](https://doi.org/10.1214/aoms/1177731788)

### 3. Explanations, not accusations

Each explanation proposes an edit whose estimated effect overlaps the residual interval.

| ID | Explanation | Record change | Check that tests it |
|---|---|---|---|
| H1 | A finished piece came back but was not logged | Add a return | Count pieces against the order sheet |
| H2 | Scrap or sweepings were not logged | Add a scrap return | Weigh the scrap bag |
| H3 | Metal is still at the bench | Add a work-in-progress hold | Weigh the item at the bench |
| H4 | A return's purity differs from what was written | Change one purity | Assay that return |
| H5 | A weight was misread or a scale drifted | Shift one weight | Reweigh on a second scale |
| H6 | A unit or typing slip (a tola written as 10 g, not 11.66 g) | Correct one value | Compare the slip photo with the entry |
| H7 | A slip was entered twice | Remove one record | Match timestamps and photos |
| H8 | Stones or fixtures were not deducted | Reduce one net weight | Weigh the stones |
| H9 | Process loss beyond the agreed wastage | None | Offered only after H1 to H8 are ruled out |

Tarazu enumerates subset-minimal sets of up to three edits for small jobs. For larger candidate spaces it uses a bounded CP-SAT search on the server and a single-edit search in the offline build. Reweigh candidates use the recorded gross masses as a search envelope. Purity candidates stay within 0–1. The solver labels partial searches and leaves the diagnosis open when other explanations may remain. Multiple faults can hide one another when a single edit also fits the gap.

### 4. Choosing the next check

Tarazu ranks checks by expected Shannon entropy reduction per unit of cost. Its relative weights come from interval overlap and an equal starting weight per fault class, shared among that class's proposed edits. Check minutes and friction in the app are planning estimates. The physical trial can replace them with timing and friction ratings from its cost sheet. [Shannon, 1948](https://doi.org/10.1002/j.1538-7305.1948.tb01338.x)

A diagnosis requires one surviving candidate and positive check evidence for each edit. Applying it requires entering the measured values and uncertainty bounds. The server recalculates the ledger and appends the corrections together only if the measured evidence closes the balance.

## Life of a case

```mermaid
stateDiagram-v2
    [*] --> Recording: slips entered
    Recording --> Balanced: range inside the wastage
    Recording --> Investigating: real gap
    Investigating --> Investigating: check recorded, explanations drop out
    Investigating --> Explained: one explanation left
    Investigating --> Unresolved: budget used up or two cannot be separated
    Explained --> Corrected: fix appended as a new record
    Corrected --> Balanced
    Balanced --> Draft: settlement drafted
    Draft --> HalfSigned: one party signs
    HalfSigned --> Settled: the other party signs
    Settled --> [*]
```

Rules the software enforces:

1. No accusation. The wording checker forbids "missing", "lost" and "stolen" in all three languages, and a test covers it.
2. Same screen. The jeweller and the karigar see the same figures, explanations and suggested check.
3. Own account only. The server refuses a karigar's request for another karigar's jobs.
4. Nothing is overwritten. The database rejects edits and deletions. A mistake is fixed by a correction that points to the record it fixes, with a reason.
5. Settlements are drafts until both parties sign.
6. No AI model does arithmetic. Every balance comes from exact decimal code.
7. Simulated data is labelled as simulated on screen and in every result.

## Architecture

```mermaid
flowchart LR
    subgraph Device["Browser or phone (works offline)"]
        UI["The Bench workspace<br/>app.html, app.js, bench.js"]
        WT["Chalkboard walkthrough<br/>demo.html, chalk.js"]
        SW["Service worker<br/>offline shell, sync later"]
    end
    subgraph Server["Tarazu server on your own machine (FastAPI)"]
        API["api.py<br/>REST endpoints"]
        UN["units.py<br/>tola, masha, ratti to µg"]
        LE["ledger.py<br/>append-only events,<br/>interval balance"]
        EX["explain.py<br/>H1 to H9,<br/>CP-SAT for pairs"]
        CK["checks.py<br/>information gain per cost"]
        WO["wording.py<br/>EN, HI, PA sentences"]
        HA["harness.py<br/>simulated benchmark"]
    end
    DB[("SQLite file<br/>append-only triggers")]
    PH[("data/slips<br/>slip photos")]
    UI <--> API
    WT <--> API
    SW -.-> UI
    API --> UN --> LE
    LE --> EX --> CK --> WO
    API --> HA
    LE <--> DB
    API <--> PH
```

Nothing is sent to a cloud service. There is no account and no tracking. The only outside requests are for web fonts, which are cached after the first visit.

### Main API endpoints

| Method and path | What it does |
|---|---|
| `POST /api/quick` | Analyse a set of slips without saving them (used by the walkthrough and replay) |
| `GET /api/jobs`, `POST /api/jobs` | List or create jobs |
| `GET /api/jobs/{id}` | Full analysis of a job: balance range, explanations, next check |
| `POST /api/jobs/{id}/events` | Append a record |
| `POST /api/events/{id}/approve` | Confirm a record as jeweller or karigar |
| `POST /api/jobs/{id}/checks` | Record what a check found |
| `POST /api/jobs/{id}/apply` | Append the fix for the remaining explanation as a correcting record |
| `POST /api/jobs/{id}/settlements`, `POST /api/settlements/{id}/approve` | Draft a settlement and sign it |
| `POST /api/instruments/{id}/calibrate` | Work out a scale's error from repeat weighings |
| `POST /api/documents` | Upload a slip photo |
| `GET /api/parties/{id}/export` | A karigar exports his own account (JSON or CSV) |
| `POST /api/harness/run` | Run the simulated benchmark |

## Screens

| The workshop | The bench, case resolved |
|---|---|
| ![Workshop](pitch-deck/images/workshop.png) | ![Bench](pitch-deck/images/explained.png) |
| Every job is placed on a spectrum by its gap. Drag across it to filter. Each card's balance tilts by that job's real gap. | Each record is a weight on its pan, and the missing metal is a dashed outline. Record the evidence and the beam levels. |

| Preview an explanation | Step through the records |
|---|---|
| ![Preview](pitch-deck/images/bench_preview.png) | ![Replay](pitch-deck/images/bench_replay.png) |
| Pick an explanation to see the balance as if it were true. Nothing is recorded and nobody is blamed. | Replay the records in order to see where the gap appeared. Each step is recalculated by the engine. |

| Check card | Two signatures |
|---|---|
| ![Check card](pitch-deck/images/check_card.png) | ![Seals](pitch-deck/images/seals.png) |
| The card flips over to record what the check found. | Each party signs a wax seal. The settlement is final only after both have signed. |

| Scale calibration | On a phone |
|---|---|
| ![Calibration](pitch-deck/images/calibration.png) | ![Mobile](pitch-deck/images/mobile_bench.png) |

### The guided walkthrough, in seven steps

The chalkboard walkthrough at `/demo.html` explains one full dispute. Every number on it is computed by the engine, and it switches between English, Hindi and Punjabi.

| 1. The job, from the slips | 2. Only pure metal counts | 3. The gap: 0.916 g |
|---|---|---|
| ![1](pitch-deck/images/walk1.png) | ![2](pitch-deck/images/walk2.png) | ![3](pitch-deck/images/walk3.png) |

| 4. Real gap, not scale error | 5. 12 explanations fit | 6. The most useful next check |
|---|---|---|
| ![4](pitch-deck/images/walk4.png) | ![5](pitch-deck/images/walk5.png) | ![6](pitch-deck/images/walk6.png) |

| 7. Words that never accuse | The same board in Hindi |
|---|---|
| ![7](pitch-deck/images/walk7.png) | ![Hindi](pitch-deck/images/chalk_hi_check.png) |

## Reproduce the simulated evaluation

Open **Evaluation** in the local workbench and press **Run**. The page calculates detection, first-choice accuracy, correct diagnoses, false alerts, multi-fault performance, check counts, and runtime from its selected seed and run counts. It reports a one-sided exact 95% upper confidence bound for false alerts. [Clopper and Pearson, 1934](https://doi.org/10.1093/biomet/26.4.404)

The following command reproduces the three larger runs used for the audit. Each seed generates 200 clean cases, 100 development cases for the fixed-tolerance baseline, 40 cases per single-fault class, 30 cases per fault-size sweep cell, and 40 two-fault cases.

```sh
cd backend
python -c "import json; from tarazu.harness import run_suite; print(json.dumps([run_suite(s, 200, 100, 40, 30, 40) for s in (2026, 4559, 8191)], indent=2))"
```

The two-fault metric requires both injected faults for a correct diagnosis. A one-fault answer in a two-fault case counts as incorrect. Runtime reports the first request and the median of four repeats. The benchmark data is synthetic and the results apply to the selected fault generator.

## Run it

```
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python run.py
```

| Address | What opens |
|---|---|
| http://127.0.0.1:8000 | The landing page |
| http://127.0.0.1:8000/app.html | The workspace. On an empty workspace, press Load sample workshop to add five sample jobs, each labelled Sample. |
| http://127.0.0.1:8000/demo.html | The chalkboard walkthrough |
| http://127.0.0.1:8000/phone.html | The mobile preview: the live workspace inside a phone frame, with device sizes and a switch to the offline app build (start that with `python tools/serve_app.py`) |

Keyboard shortcuts in the workspace: Ctrl K opens the command palette, ? lists all shortcuts, and g then j, i, e or s jumps between pages.

## The Android app

Tarazu also runs as an installable Android app that needs no server and no internet. The phone runs the same Python engine as the server, compiled to WebAssembly, so there is one engine and one set of tests.

```mermaid
flowchart LR
    subgraph Phone["Android phone (no network needed)"]
        UI["The Bench screens<br/>same HTML, CSS, JS"] -- "/api calls, in memory" --> W["Background worker"]
        W --> PY["Python engine in WebAssembly<br/>(Pyodide): tarazu.api with<br/>tarazu.lite in place of FastAPI"]
        PY --> DB[("SQLite on the phone,<br/>saved to app storage<br/>after every change")]
    end
```

How it stays fast and small (measured in Chromium at phone size: first start about 7 s, a returning visit shows the workshop in 0.2 s, each analysis about 50 ms):

1. The engine and its pure-Python libraries are precompiled to bytecode in one 3.8 MB archive, so the phone never compiles source code at start-up.
2. FastAPI is not shipped. `tarazu.lite` is a small in-process dispatcher that runs the same endpoint functions and pydantic validation. The whole API test suite runs against it as well as against FastAPI, so both give the same answers.
3. Only two compiled packages are loaded (SQLite and pydantic-core). The app is about 20 MB.
4. The engine runs in a background worker, so the screen never freezes. The walkthrough opens inside the app and reuses the running engine.
5. Fonts are bundled. A content security policy stops the pages from contacting anything outside the phone.
6. Returning visits open in about 0.2 s: the last read-only answers are kept on the phone, the screen is drawn from them at once, and it refreshes itself when the engine is ready. Anything that changes data always waits for the engine.
7. Downloads, saved records and package installation overlap while WebAssembly starts.

Build it:

```
cd mobile
npm install
npm run build        # builds mobile/www and syncs it into the Android project
npm run open         # opens Android Studio; or: cd android && ./gradlew assembleDebug
```

You need Python 3.12, Node 22 and, for the APK, Java 21 and the Android SDK. Without a local Android SDK, push to GitHub: the workflow in `.github/workflows/android.yml` runs every test, builds the APK and attaches it to the run as `tarazu-android-apk`.

## Running the physical trial

`backend/tarazu/trial.py` is the toolkit for the real benchmark in protocol sections 5 to 8. It works on a folder of plain CSV sheets, so the people at the bench can fill them in with any spreadsheet program.

```mermaid
flowchart LR
    A[init] --> B[instrument] --> C[costs] --> D["schedule<br/>(sealed key)"] --> E["prereg<br/>(commit it)"]
    E --> F["clean and fault runs"] --> G[blind] --> H[phase3] --> I[freeze] --> J["evaluate<br/>(opens the key)"] --> K[review]
```

| Command | What it does |
|---|---|
| `init` | Creates every sheet: runs, records, ground truth, instrument readings, costs, joint review, consent, payment, data ledger |
| `instrument` | Phase 0: each scale's uncertainty, drift, linearity, tare effect and day-to-day spread, with warnings when the data is thinner than the protocol asks |
| `costs` | Builds the check-cost profile from the jeweller's and the karigar's separate ratings |
| `schedule` | A random, blind fault schedule. The key is sealed and its SHA-256 published, so it cannot be changed afterwards unnoticed |
| `prereg`, `verify` | Pre-registration of metrics, thresholds, the development split and a fingerprint of the engine code. `verify` fails if anything changed |
| `blind` | Runs Tarazu on the visible records only and stores each output with the code version |
| `phase3` | Record-level faults (transcription, duplicates, unit mix-ups, pairs, cancelling faults, malformed entries) on copies of clean runs |
| `freeze`, `evaluate` | Freezes the test set, then opens the key only if every integrity check passes, and scores every pre-registered criterion with exact intervals |
| `review` | Phase 4: whether the jeweller and the karigar each read the screen correctly |
| `simulate` | Fills a workspace with simulated data so the whole pipeline can be practised first |
| `baselines`, `score-baselines` | Identical blind case sheets for the chatbot (B3) and the human expert (B4), then their answers scored against the key next to Tarazu on the same cases |
| `figures` | The paper's charts as SVG, straight from `results.json` |
| `card`, `release` | The dataset card, and the redacted public dataset (operators coded, photos removed, withdrawn participants dropped) with checksums |

The step-by-step guide, materials checklist, safety notes and consent scripts in English, Hindi and Punjabi are in [docs/trial](docs/trial/TRIAL_GUIDE.md). The paper outline, with each claim mapped to the file that will hold its evidence, is in [docs/paper](docs/paper/PAPER_OUTLINE.md).

## Tests

```
cd backend
python -m pytest -q
```

59 tests pass. They cover:

1. The worked example above.
2. Pure metal being conserved over random sequences of records (property-based tests with Hypothesis).
3. A gap inside the error range never being flagged.
4. One test for each fault type F1 to F9.
5. Explanations being minimal and physically possible.
6. The exhaustive search finding exactly the minimal explanations, and agreeing with CP-SAT.
7. Check selection, including saying "unresolved".
8. The no-accusation wording rule in all three languages.
9. The database refusing edits and deletions.
10. A karigar being unable to see another karigar's jobs.
11. The full flow: issue, check, fix, two-sided settlement, and slip photo upload.
12. The whole API suite again through the app's in-process dispatcher.
13. The trial toolkit: sealed keys, pre-registration checks, refusal to open a tampered key, a full simulated dry run, and the baseline, figure, dataset-card and release steps.

## What is where

| Path | What it does |
|---|---|
| `backend/tarazu/units.py` | Converts tola, masha, ratti and g to whole micrograms |
| `backend/tarazu/ledger.py` | Append-only events, corrections replayed, gap as a range with the agreed wastage |
| `backend/tarazu/explain.py` | H1 to H9 as record changes; an exact, exhaustive search for minimal sets of up to three, with OR-Tools CP-SAT for very large searches |
| `backend/tarazu/checks.py` | Information gain per unit of cost; stop, confirm or say unresolved; simulator for the baselines |
| `backend/tarazu/wording.py` | English, Hindi and Punjabi sentences; list of forbidden words |
| `backend/tarazu/harness.py` | Simulated workshop, random fault insertion, baselines, size sweep |
| `backend/tarazu/api.py` | FastAPI server; also serves the frontend |
| `backend/tarazu/lite.py` | The app's in-process stand-in for FastAPI |
| `backend/tarazu/instrument.py` | The scale-uncertainty rule and the Phase 0 instrument study |
| `backend/tarazu/trial.py` | The physical-trial toolkit |
| `backend/tarazu/paper.py` | Baseline sheets and scoring, paper figures, dataset card and release |
| `frontend/app.html`, `assets/js/app.js`, `assets/css/app.css` | The Bench workspace |
| `frontend/assets/js/bench.js` | Interactive balances, the gap spectrum and the case balance |
| `frontend/demo.html`, `assets/js/chalk.js` | The chalkboard walkthrough |
| `frontend/index.html`, `assets/js/landing.js` | The landing page |
| `frontend/assets/js/speech.js` | Reads on-screen sentences aloud |
| `frontend/assets/js/tour.js` | Guided tour of the workspace |
| `frontend/sw.js` | Offline shell for the web version |
| `frontend/assets/js/engine-worker.js` | Runs the Python engine on the phone |
| `mobile/` | The Android app (Capacitor); `tools/build_mobile.py` builds its web bundle |
| `docs/trial/` | Trial guide and consent scripts |
| `docs/paper/` | Paper outline and reading list |
| `frontend/phone.html`, `assets/js/phone.js` | The mobile preview page |
| `tools/serve_app.py` | Serves the offline app build for the preview |
| `DEMO.md` | Exact demo steps |
| `pitch-deck/` | Pitch deck (HTML and PDF) and the screenshots used above |

The frontend is plain JavaScript modules with no build step. The server gzips text, revalidates pages with ETags and caches the content-hashed fonts for a year; pages preload their modules and fonts so they download in parallel, and the workspace asks for everything its first screen needs at once. OR-Tools is imported only when a search is large enough to need it, which saves over a second at server start.

## Evaluation and deployment limits

1. All results so far come from a simulated workshop. Real numbers will come from the physical trial.
2. The chatbot-only and human-expert comparisons have not been run yet.
3. The workshop server is loopback-only. The role switcher filters the local view and records locally asserted assent. Shared deployments require account authentication and authorization.
4. Explanation scores rank candidates within the search model. Interpreting them as probabilities would require calibration against observed faults.
5. Two errors that cancel out (one weight too high, another too low by the same amount) cannot be seen by design.
6. Some help text is in English only, and the Hindi and Punjabi need review by native speakers.
7. The offline browser build uses the mobile engine. Physical Android device timing and behavior require device testing.

## What comes next

```mermaid
timeline
    title Roadmap
    Built now : Exact engine with 9 explanations : The Bench workspace and walkthrough : 3 languages, works offline : Simulated benchmark
    Phase 1, prove : Trial with real scales and silver : 60 clean and 60 blind fault runs : Chatbot and jeweller comparisons : Native-speaker review
    Phase 2, scale the shop : Logins and permissions : Sync across workshops, backups : Bluetooth scale input
    Phase 3, partners : Assay lab results in the app : Association dispute desk : More regional languages
```

In the trial, a third person inserts the faults so that the analyst does not know which fault is in which run. The weighed dataset will then be released. As far as we know, it would be the first public dataset of karigar disputes.
