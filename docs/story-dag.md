# Story → plan flow

What `jobs run` does for one profile and one target week `W`, from the season
arc down to each platform's weekly plan. Diamonds are the conditions that
decide what is reused, generated, regenerated or blocked. The code is the
source of truth (`jobs/tasks.py:run_story`/`run_plan`,
`planning/story_manager.py`, `planning/planning_manager.py`); keep this
diagram in sync when those conditions change.

```mermaid
flowchart TD
  RUN(["jobs run --weeks N"]) --> W["W = target Monday<br/>--start-week if given,<br/>else today if Monday, else next Monday"]
  W --> A1

  subgraph STORY["story · profile, W"]
    A1{"arc covering W<br/>on disk?"}
    A1 -- no --> A2["generate arc<br/>starts after the previous arc<br/>(asks for approval)"]
    A1 -- yes --> AR{"its approval<br/>rejected?"}
    AR -- yes --> A3["generate it again, same start<br/>(asks for approval)"]
    AR -- no --> AP
    A2 -- ok --> AP
    A3 -- ok --> AP
    AP{"approved, or<br/>nobody asked?"}
    AP -- yes --> C1
    C1{"days of W<br/>on disk?"}
    C1 -- no --> B1{"its brief on disk?"}
    B1 -- no --> B2["generate the brief<br/>(asks for approval)"]
    B1 -- yes --> BR{"brief rejected?"}
    BR -- yes --> B3["generate it again, same start<br/>(asks for approval)"]
    BR -- no --> BA
    B2 -- ok --> BA
    B3 -- ok --> BA
    BA{"brief approved, or<br/>nobody asked?"}
    BA -- yes --> M["M = first unwritten week<br/>of the chapter"]
    M --> WB{"M's week brief on disk<br/>and not rejected?"}
    WB -- no --> WG["generate it<br/>(asks for approval)"]
    WB -- yes --> WA
    WG -- ok --> WA
    WA{"week brief approved,<br/>or nobody asked?"}
    WA -- yes --> C2["write M's 7 days<br/>from its week brief<br/>(AI review, see the plan)"]
    C2 -- ok --> DA{"M's days flagged by the AI reviewer<br/>and not approved yet?<br/>(rejected: written again, asked again)"}
    DA -- "no, M before W" --> M
    C1 -- yes --> E1{"a day's situation edited<br/>but not its angles?<br/>(week not started)"}
    E1 -- yes --> E2["regenerate those days' angles"]
  end

  AP -- no --> HOLD["waiting: story job back to pending<br/>no plan for W, no story W+1<br/>next run tries again"]
  BA -- no --> HOLD
  WA -- no --> HOLD
  DA -- yes --> HOLD
  WG -- fails --> SF
  B2 -- fails --> SF
  B3 -- fails --> SF
  A2 -- fails --> SF["story_failed<br/>no plan for W, no story W+1"]
  A3 -- fails --> SF
  C2 -- fails --> SF
  E2 -- fails --> SF
  E1 -- no --> OK["arc + chapter ready"]
  E2 -- ok --> OK
  DA -- "no, M = W" --> OK

  OK --> NX{"weeks left?"}
  NX -- yes --> NEXT(["story · W+1"])
  OK --> LA{"an arc, chapter brief or week brief<br/>of the next STORY_APPROVAL_LEAD_WEEKS weeks<br/>missing or rejected?"}
  LA -- yes --> LG["generate it<br/>and ask for its approval"]
  OK --> H

  subgraph PLAN["plan · profile, P, W   (once per P = meta, fanvue)"]
    H["fingerprint = prompts + persona + P notes<br/>+ week W of the chapter: situation + P angle"]
    H --> D{"plan done and<br/>not rejected?"}
    D -- yes --> HC{"fingerprint changed?"}
    HC -- no --> R["reuse"]
    HC -- yes --> FZ{"W already started, and not<br/>(days replaced, nothing published)?"}
    FZ -- yes --> KD{"a day of W can still change?<br/>Meta: not published yet<br/>Fanvue: not out, nor due within 60 min"}
    KD -- no --> FR["frozen: left as is"]
    KD -- yes --> G
    FZ -- no --> G
    D -- no --> G["ask the model for the plan<br/>(W started: only the days that can change,<br/>the others given as fixed)"]
    G --> V{"valid?<br/>JSON, days 1-7, ≥1 post/day"}
    V -- "no, attempt < 5" --> X["exclude that model<br/>(5th attempt: DeepSeek only)"] --> G
    V -- "no, attempt 5" --> PF["plan_failed"]
    V -- yes --> RV{"AI reviewer"}
    RV -- "fail, attempt < 5" --> FB["ask again with its feedback"] --> G
    RV -- "pass" --> VT["send it open to a veto<br/>until W's deadline"] --> SV["save plan<br/>previous week → history<br/>remove stale images<br/>(kept days untouched)"]
    RV -- "doubt, or fail on attempt 5" --> ASK["ask a human for approval"] --> SV
  end

  R --> PA
  FR --> PA
  SV --> PA{"flagged by the AI reviewer<br/>and not approved yet?"}
  PA -- no --> IMG(["images → schedule"])
  PA -- yes --> PH["held: no images, nothing published<br/>(rejected or vetoed: planned again, asked again)"]
```

## Rules the diagram does not show

- **What is on disk wins.** An existing arc or chapter is never regenerated
  because the persona or notes changed: both are meant to be edited by hand.
  Only `arc plan --force` / `chapter plan --force` rebuild them.
- **Angles follow the situation.** Each chapter day stores a fingerprint of
  its situation and angles. Editing only a situation regenerates that day's
  angles; editing the angles too keeps yours. Days in a week that already
  started are never touched.
- **Retries.** The arc, the chapter brief, each week brief, each chapter
  week, each angle refresh and each plan get 5 attempts. After an invalid
  reply that model is excluded, and the last attempt goes to the paid
  fallback (DeepSeek). The story step saves each chapter week as soon as it
  is written; elsewhere a chapter saves nothing if any of its calls fails.
- **AI review.** With `TEXT_REVIEW_ENABLED` on (the default), each chapter
  week and each plan is checked by a second AI call. A rejection is asked
  again with the reviewer's feedback (that model is not excluded). What it
  doubts, or rejects on every attempt, waits for a human approval, even with
  `STORY_APPROVAL_REQUIRED` off; a rejection there writes it again and asks
  again. With `IMAGE_REVIEW_ENABLED` on, each generated Meta image is checked
  by a vision model the same way: a failed one is generated again, and one it
  doubts or fails every time holds its day's post until a human approves it.
  With `VETO_ENABLED` on, every other image (passed, or Fanvue), week of
  days and plan is sent to Telegram and goes ahead unless a human vetoes it
  before its week's deadline; a vetoed one is generated again, the new one
  waits for an approval, and nothing of a week whose days or plan were vetoed
  is published until then.
- **Isolation.** Platform P's plan only sees the chapter's situation and P's
  own angle, never the arc or the other platform's angle or notes.
- **What triggers a re-plan.** Only a change in that plan's fingerprint:
  prompts, persona, P's notes, or week W of the chapter. Editing another week
  does not touch W.
- **Started weeks.** Once W has started, a re-plan keeps the days already
  out and plans only the others: on Meta the days published (or being
  published), on Fanvue the days published whose time is past or less than
  an hour away. The kept days go to the model as fixed context and are saved
  as they are; their folders and images are never touched, and a day waits
  to be published until its new images exist. A Fanvue day already scheduled
  there that is planned again gets its post updated, not a second post.
  With nothing left that can change, W is frozen. A rejected plan, or a
  re-plan that failed, keeps the same days the next time.
- **Sizes.** `story/config.json` holds `arc_weeks` (default 12) and
  `chapter_weeks` (default 4). Chapters tile the arc from its start; the last
  one may be shorter.
- **Approval.** With `STORY_APPROVAL_REQUIRED` on (the default), an arc, a
  chapter brief or a week brief the story step generates waits for an answer
  on Telegram or `jobs approve` / `jobs reject`; one nobody was asked about
  counts as approved, and a week whose days already exist needs no brief.
  The chapter is written a week at a time, each week from its approved week
  brief. Generating the next ones ahead never blocks week W, and a failure
  there is retried on a later run. Without the gate, the chapter brief is
  generated together with the whole chapter and no week brief is made.
- **Outside `jobs run`.** `meta plan`, `fanvue plan` and `all run_all` also
  make sure the arc and chapter exist (and reconcile hand edits) before
  planning, without fingerprints or frozen weeks.
