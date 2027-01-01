# Data Sources — what each one can and cannot answer

Two sources back this product, and they are not substitutes. Choosing between
them is a per-field question, not a per-provider one. This file records which
fields each source can carry at all, so a future decision does not have to
rediscover it by inspecting live accounts.

Verified against the live account on 2026-08-12.

## The distinction that matters: structural gap vs. accumulation

A field missing from intervals.icu today is one of two very different things.

**Accumulation.** Activities, HRV, resting heart rate, and sleep arrive through
the normal Garmin sync. A short history means the account is young, not that the
field is unavailable. Waiting fixes it.

**Structural.** Garmin's Firstbeat-derived metrics are not released through the
official sync path intervals.icu uses. Waiting never fixes these — they will
read empty indefinitely.

Reaching for a second source to solve an accumulation problem is wasted work.
Reaching for one to solve a structural gap is the only option there is.

## intervals.icu — the product path

Read through the direct read-only REST adapter (`--source intervals`).

Carries, and is the only source that carries:

- **Subjective feel** on an activity. `health.db` has no column for it. It is the
  watch's own how-did-you-feel question, saved in the FIT file as `workout_feel`
  (0–100 in steps of 25, weakest to strongest). intervals.icu stores it as `feel`
  1–5 the other way round, 1 the strongest; the product turns it back into the
  watch's order, 1 the weakest, which is also the scale an athlete reports in.
- **Trustworthy elevation gain.** The same 2026-08-10 activity reads 145 m here
  and 8 m in `health.db` — an order of magnitude apart, so the local value is not
  read at all.
- **`training_load` / TRIMP** per activity, including strength activities.
- **Per-segment execution** for a run — each segment's distance, moving time,
  pace, and average/max/min heart rate, read per activity and carried as
  `segment_execution`. `health.db` stores one row per activity and no breakdown
  at all, so this source is the only one that has it. The provider's grouping
  does not correspond to the prescribed steps, and nothing derives a completion
  verdict from it. It is read for the 14-day window *and* only for runs with
  repetitions in them — either the plan prescribed more than one step that day
  (issue #233), or the provider's own grouping of the activity holds a repeated
  effort its whole-activity average does not represent (issue #438). An easy run
  done as one continuous effort is reported completely by its average pace and
  average heart rate in `recent_actuals`, and reading its auto-laps costs one
  provider request per activity for nothing further.
- **Every step of the most recent structured runs**, carried as `step_execution`
  (issues #562, #575): at most three, newest first, inside the provider's six-week
  activity window and across the cycle boundary. Structured is a property of the plan,
  never a kind of session: any repeat block, or more than one step with one whose
  target is not open, so intervals, hill repeats prescribed by effort, a tempo
  block held to a pace or heart rate between a warm-up and a cool-down are read alike.
  A one-step run, and a run of open steps with no repeat, are not: their execution is
  the whole-run average `recent_actuals` holds. A run is the one reconciliation attaches to the session — the provider's
  pairing, the product's ownership rule or the athlete's confirmation, never the
  calendar date alone. For a session of an earlier cycle it is the activity that
  cycle's own decision recorded (the reconciliation or confirmation event in the commit
  chain); a recorded activity that is not in this read stays recorded and unread
  rather than being replaced, and only a session the chain records nothing for is
  matched now, for display. Each session says which in `activity_source`.
  Each run is read from its original upload: the watch writes every lap under the workout
  step it was in (FIT lap field `wkt_step_index`), and the product's own step list for
  that session says which step each index was. The laps are walked against the plan's
  sequence of step occurrences, so an extra pass, a return to a repeat after the
  cool-down, or a repeat of a single step (whose passes share one index) is reported
  as unreadable rather than guessed at. Every step gets one row per pass the watch
  recorded under it — timer seconds, metres, the pace the watch's average speed gives,
  average and max heart rate — with laps recorded back to back under one step summed;
  a cell is null when one of those laps did not record it. Laps recorded after the
  last lap that carries a workout step are summed into the session's one
  `after_workout` row, whether the watch marked them as after the workout or gave them
  no step, so running on after the cool-down is not lost when the run leaves
  `segment_execution`. Only the original upload
  carries the index: the FIT file intervals.icu generates on download leaves it empty.
  The file holds GPS; only lap messages are parsed, and the bytes are dropped. The
  hosted gateway keeps the aligned rows (never the file) in its own memory for a day,
  keyed by the owner's store, the activity and the session's steps, so a conversation's
  later builds do not download them again; a file that read as no steps is not kept, so
  a truncated download is tried again on the next build. Nothing is written to disk or
  to the owner store, and the CLI, which keeps nothing between builds, downloads every
  time. A run read by step is not repeated in `segment_execution`, which keeps the
  runs that could not be read by step. The `week`, `cycle` and `session_detail` reads
  carry every session; a read of `today` alone carries the newest and names the others
  in `omitted`. A run that was attached and could not be read is in `unreadable` with
  what was observed — a dry provider request budget included, which costs this read
  and not the build — and with both lists empty no structured run was attached in the
  window. Verified on Garmin watches only.
- **Planned versus actual across the cycle boundary** (issue #575). `cycle_sessions`
  reaches back four weeks from today rather than stopping at the current cycle's first
  day, and every row names the cycle that prescribed it (`cycle_start`). A row of the
  current cycle is the only kind a reconciliation or `confirmSessionNotTrained` acts on;
  an earlier cycle's row is a record, and its activity is the one that cycle recorded,
  or one matched now for display (`activity_source`). The commit chain is read by cycle
  start and session id, so a later cycle reusing a session id does not hide the earlier
  one; reconciliation's own pool stays the current cycle; an athlete's confirmed
  pairing applies only in the cycle it was made in; and a not-trained statement applies
  to the session on the date it names. What is not yet enforced: a statement is stored
  by session id, so a new statement about a reused id replaces the earlier cycle's.

An activity whose `type` the product does not plan — a generic `Workout`, a
`Walk`, a ski day — never enters `recent_actuals`: nothing matches it to a planned
session or counts it toward a sport's volume, and its type is named once in
`unknowns`. It still reaches the coach as `other_activities`, one row per activity
with its date, the provider's type, its name, minutes and average heart rate, from
the same horizon `recent_actuals` reports from — so a week that held a long session
of an unplanned type does not read as a week without activity (issue #558). The field
is null when intervals.icu holds none, and absent from a context built from
`health.db`, which skips these types without recording them: a source that never
looked does not say there were none.

`best_efforts` is the provider's own pace curve, read once per build over exactly the
activity window (`GET /athlete/{id}/pace-curves?type=Run&curves=r.<start>.<end>`,
verified 2026-11-29): the fastest continuous 1 km, 5 km and 10 km it recorded, each as
a positional row with its pace, the date, the run it came from and that run's indoor
flag (issue #563). It exists because the plan's threshold-pace claim was only ever set
beside whole-run averages in `baseline_evidence`, and a whole-run average of a quality
session spans its warm-up and every recovery jog. Three things about a row are the
coach's to weigh and are why the provenance is carried:

- A best effort is the fastest the athlete happened to run, so it reads slower than
  their ability when nothing in the window was run hard. It is not a race result.
- Over a distance longer than one repetition, the fastest stretch can sit inside an
  interval session and include its recoveries. On a real account on 2026-11-29 the
  42-day 1 km and 3 km bests both came from one interval session.
- An indoor run rests on the treadmill's distance.

No threshold is derived from the rows and nothing compares them to the claim. A failed
read is null with its reason in `unknowns`; a read whose curve reaches none of the
distances is an empty list; a context built from `health.db` leaves the field out.

The complete wellness record for one day (2026-08-11) is: sleep duration,
quality and score; `hrv_rmssd`; `resting_hr`; `weight`; `steps`; `ctl` and
`atl`. Note `temp_weight: true` on that record — the weight is an estimate
carried forward, not a measurement.

One more read can ride alongside activities and wellness on this path: the Run
sport settings' own `max_hr`, from the same credential, same GET-only adapter.
It exists for exactly one purpose — a build compares it against
`athlete_baseline.max_hr` (PlanState, the coach's own written figure) and, when
both are present and disagree, states the disagreement as an `unknowns` entry
naming both values and both sources. Neither figure is preferred, averaged, or
written back; a single source present is an ordinary known fact, not a
disagreement, and produces no note. That single purpose is also the condition on
the read: a plan carrying no measured `max_hr` of its own leaves nothing for this
value to disagree with, so the request is not made and the field stays `null` —
the same value it already holds whenever the endpoint has no Run entry or cannot
be reached. `--source personal-os` never reaches this endpoint at all, so that
path's `athlete_baseline.max_hr` is always read as the single source it is.

CTL and ATL are computed here, but a 42-day weighted average is only meaningful
once roughly six weeks of activity exist. Reading them from a young account
produces a confident number describing nothing.

### What a WeightTraining activity actually carries

The bullets above were verified against activities generally, never specifically
against a strength session. Probed live against the real account on 2026-08-15,
across all 5 of its WeightTraining activities:

Reliably present: `name` (the athlete's own session label, e.g. 胸日/背日/腿日),
`type` (always `"WeightTraining"`), `start_date_local`, `moving_time` /
`elapsed_time`, `average_heartrate`, `max_heartrate`, `icu_training_load`, `trimp`,
`icu_intensity`, `calories`, `icu_warmup_time`, `icu_cooldown_time`, `device_name`,
and `source` (always `"GARMIN_CONNECT"`; the device behind it is a Garmin
Forerunner 570).

Structurally absent, on every one of the five:

| Field | What that means |
| --- | --- |
| `kg_lifted` | Exists in the Intervals schema; null on all five activities. |
| `icu_lap_count` | 0 on all five. The intervals endpoint returns a single synthetic RECOVERY lap — there are no per-set laps to read. |
| `stream_types` | `["time","heartrate"]` only. |

So no exercise name, no set count, no reps and no load ever arrive from Garmin
through Intervals for a strength session — only that it happened, when, for how
long, and at what heart rate and load. Per-set truth can only come from the local
strength log or from what the athlete says (see the athlete-reported evidence
section below); the session's own `name` is what the product now carries through
as `session_label` instead of asking the athlete for a category. It travels on
the `recent_actuals` row -- a reduced row keeps it too (issue #240 §1) -- and on
an attached `cycle_sessions[].activity`.

A consequence worth stating plainly: when nothing at all reaches Intervals for a
session, the athlete's own account is the only record it has. That account is
believed. A day they say they trained is taken as fact, and a
scheduled session on that day reads as `activity_evidence: athlete_reported`
rather than `none_found` — a watch that was off, flat, or failed to sync is the
ordinary reason a session is missing, and reading it as "never trained" feeds the
coach a false signal it acts on by easing the load of somebody who is training.
Believing the athlete is not the same as inventing a provider record for them: no
`activity_id` appears, nothing enters `recent_actuals`, and automatic
reconciliation still sees only what the provider holds.

### Which device recorded an activity (Garmin attribution)

Intervals supplies two provenance fields on each activity, and they are different facts:
`source` is the channel the activity reached Intervals through (`GARMIN_CONNECT`,
`UPLOAD`, ...), and `device_name` is the device name Intervals reports. An original
Garmin file uploaded by hand arrives with source `UPLOAD` and a Garmin device name, so
the channel alone misses it. The device name is editable in Intervals, so it is what
Intervals reports, never a verified device. Both travel verbatim, each only when
supplied, as `recorded_by: {source, device}` on the `recent_actuals` row (reduced or
full), the attached `cycle_sessions[].activity`, each `other_activities` row and each
`historical_interval_runs` session. Neither supplied means the field is absent and the
origin is unknown -- never a guessed Garmin. A weekly total names no activity, so
`weekly_training.garmin_rows` lists the weekly rows whose total includes one Intervals
reports as Garmin's (device naming Garmin, or source `GARMIN_CONNECT`) and how many. The
pre-plan view reads the same rows, and the training profile shows these fields as it
shows every other activity fact; they are not wellness data.

The attribution rule it serves is the [Garmin API brand
guidelines](https://developer.garmin.com/downloads/brand/Garmin-Developer-API-Brand-Guidelines.pdf)
(v6.30.2025) and the Intervals API terms §11.2, effective 2026-12-31: an activity summary
shows "Garmin [device model]" next to its data, or "Garmin" when no model is supplied, and
an insight derived from Garmin and other sources names Garmin as a contributor without
implying it endorses the others. A coaching answer is a multi-entry display, which the
guidelines let carry the attribution globally, and their combined-data examples name no
device model, so the `getCoachState` description asks for one closing line in the
answer's language, such as "Source: Garmin device data, Intervals.icu", whenever the
answer used data Intervals reports as Garmin's, and none otherwise. Best efforts and step execution
name an activity by `activity_id` and resolve through its `recent_actuals` row
(issue #627).

## personal_os `health.db` — the local second source

A locally owned database (`personal_os/health/data/health.db`), populated by
`personal_os/health/sync_garmin.py` through `garminconnect`, an unofficial
library that calls Garmin Connect's internal endpoints
(`get_training_readiness`, `get_hrv_data`, …). That access path is why the
fields below exist here and nowhere else.

Structurally unavailable from intervals.icu:

| Field | Table |
| --- | --- |
| `readiness_score`, `readiness_level`, `readiness_factors_json` | `recovery_daily` |
| `hrv_status`, `hrv_7d_avg_ms`, `hrv_baseline_json` (intervals carries raw rmssd only) | `recovery_daily` |
| `acute_load`, `recovery_time_sec`, `training_status` | `recovery_daily` |
| Body Battery high/low, `avg_stress` | `daily_metrics` (garmin) |
| Sleep stages (deep/rem/light/awake), respiration, SpO2 | `daily_metrics`, `recovery_daily` |
| Measured weight, `body_fat_pct`, `lean_mass_kg` (Apple body composition) | `daily_metrics` (apple) |
| Per-set `weight_kg`, `reps`, `notes` for strength work | `strength_log` |
| HR zone 1–5 seconds per activity | `workouts` |

`strength_log` is not a Garmin field at all — it is written by the
`/log-strength` skill. Garmin records sets and reps for strength work but not
load: `strength_auto.max_weight_kg` is zero throughout. No provider will ever
supply it. Its per-set execution is reachable from the product path as the
optional `strength_execution` CoachContext group (`--health-db`, or the same
env vars as `--source personal-os`), added 2026-08-12.

The `readiness_score`/`readiness_level`, `hrv_status`, `acute_load`/
`recovery_time_sec`, and Body Battery/`avg_stress` rows in the table above are
reachable the same way, as the optional `recovery_signals` CoachContext group
(same `--health-db` flag and env vars), added 2026-08-12.

Two caveats belong with the table above. `acute_load` and `readiness` only begin
on 2026-08-07, far shorter than the Body Battery and stress series that run from
2025-10-21. And `health.db` remains a private patch on the activity side, for the
feel and elevation reasons above — that limitation is about activity records, not
about the recovery, load, body-composition, and strength-execution fields listed
here.

## Athlete-reported evidence — the third source

A local JSON file, `athlete-evidence.json`, beside the owner's `store.json`.
Written by the athlete's own statements rather than by any sync: the hosted
routes `recordAthleteProfile`, `recordAthleteAvailability`,
`recordLongTermGoal`, `recordAthleteNote`, `recordStrengthExecution`,
`confirmPrescribedStrength`, `recordBodyMeasurement`, `recordActivitySummary`,
`confirmSessionNotTrained` and `importAthleteHistory`, the CLI
`record-profile` and `record-availability`,
and the days named in an initialization request. Every record carries the instant
it was recorded and one of three provenances.

Everything in it is something neither provider above can ever answer:

| Field | Why no provider has it |
| --- | --- |
| The athlete's own IANA timezone | Intervals holds dates, not the zone the athlete reads them in. It was a deployment constant, so a second athlete lived in the deployment's day. |
| The language their prescriptions are written in | Nothing measures it, and the sentence reaches their watch, so a wrong guess is a plan they cannot read. |
| Which weekdays the athlete can train, as a recurring default plus per-week overrides | Both providers are records of what happened. Neither knows what next Tuesday looks like. |
| The athlete's habits beside those days: about how much time a week (`weekly_hours`), which sports (`sports`), each slot with its `basis` and when it was recorded, stored in their own `training_habits` container | Only what the schedule cannot tell. A slot is the athlete's word (`athlete_stated`) or what the coach read from recent weeks and said so (`observed_from_training`). How often each sport is trained and which day carries what are the schedule, read from `weekly_training`, not stored here (issue #575). |
| Athlete-reported per-set `weight_kg`, `assist_kg`, `reps`, `rpe`, `notes` | Same structural gap as `strength_log` — no provider supplies load — but reachable without a local database. |
| Athlete-stated `weight_kg` and `body_fat_pct`, one record per day | The Apple body-composition rows above are one machine's `health.db`, so a hosted athlete has no path to them at all. A number read off a scale needs none. |
| A session the athlete trained that no device recorded: sport, duration, optional distance, 1-5 feel, note | Intervals holds what a watch uploaded. A pool without one, a hotel treadmill or a hike is training that no provider will ever have. It stays beside `recent_actuals` and never enters it — see below. |
| That one already-elapsed planned session was not trained (issue #468) | An absence of provider evidence cannot answer this: a watch that was off, flat or never synced looks exactly like a session nobody did, which is what issue #30 Part B is about. The athlete is the only source that separates the two, and nothing in the product infers it or asks them for it session by session. It reads back on the cycle record as `missed` with `activity_evidence: "athlete_confirmed_not_trained"`, and `retractAthleteRecord` takes it back. |
| Training that predates the Intervals connection, out of a file the athlete uploads | Intervals holds one account's history from the day it was connected. Everything before that lives in a Garmin, Strava or Apple export the athlete still has, and no provider read will ever reach it (issue #101). |
| What the athlete is training for beyond this cycle: `metric`, `target`, optional `target_date` | An aim is not an observation, so no provider records one. It also outlives the 28-day cycle, which is why it is not in PlanState: the cycle's own `goal` is a milestone toward it, and would take the target with it when the cycle closed. |
| How the athlete says they felt on a day: the sentence and its date, last two weeks | A wearable reports a readiness figure; nothing measures "我覺得很累". It used to live only inside the conversation it was said in, so three consecutive weeks of it read exactly like a first (issue #188). Stored as the words rather than a score — a subjective feeling translated into a number is what `recovery_signals` refuses, and this is the sentence that ban was protecting. Symptoms are not here: those are a note for a period with its `symptom`, which limits the day it is stated deterministically. |
| A note for a period: `topic`, `statement`, `starts_on`, `review_on`, optional `symptom` | Something the athlete plans around: a break, travel, a busy stretch, a stretch of doing less, a standing instruction about how they train or record, or their body -- a knee that hurts, a surgery. No provider holds it or the day it ends. A note recorded before notes had dates reads as one that started the day it was recorded, with no review day; a note with no review day stands until restated or removed and is read whenever a cycle is planned (issue #575). A note naming a `symptom` the athlete has now limits the day it is stated on, read from the store on every read of that day; on later days it is context. Account data export and deletion cover it with every other note. |
| What this week is, beyond which days: the `note` on an availability week statement | Travel, a hotel gym, a work week that will run late. Scoped to one week and gone with it, which is what keeps a temporary constraint from silently becoming a standing habit. |

### An upload is a fourth reader, not a fourth store

`importAthleteHistory` takes a CSV export (Strava, Intervals.icu and Garmin
Connect are recognised by their own headers; anything else through a caller-supplied
`column_mapping`), an Apple Health export or fragment of one, a base64 `.fit` file,
or rows the caller read out of something no parser here can open. All four land in
the two groups above — `reported_activities` and `body_measurements` — under the same
identity rules, in the same file, read by the same context build, carried by the same
export and removed by the same deletion. There is no import store and no per-format
path below `garmin_coach_loop/evidence_import.py`, which is a reader and nothing else.

An export's recovery readings land in `reported_recovery` on the same terms, and this is
the only route to a reading from before the provider connection: the provider holds one
account's history from the day it was connected, and nothing else reaches back past it.
Resting heart rate crosses; HRV does not, and the refusal is stated to the athlete rather
than silent, because Apple records SDNN while the provider reports RMSSD and one series
under one name would be two different measurements of a night. Sleep does not cross either
— Apple records per-stage intervals rather than a night's total or a score, and assembling
one is not reading one.

Everything else the file holds is counted by kind in `not_kept` rather than passed over
without a word. An export carries hundreds of thousands of step, dietary and per-beat
heart-rate samples, so naming each would bury the sessions the athlete asked about
(AGENTS.md 3); saying "your file also held these and none were kept" is the part they
cannot otherwise tell from a complete read.

The original file is not retained. What survives is the supported activity, body
measurement and recovery summaries plus provenance; no GPS track or stream
(AGENTS.md 2). Units are never
guessed — a recognised export declares its own, an unrecognised one declares them in
the mapping, and Garmin Connect's unit-less `Distance` column is dropped with a named
reason rather than read as kilometres. Sports are mapped from a table of spellings,
never inferred: a name the table does not hold comes back unmapped with what the file
actually said.

Dedup is deterministic wherever code can answer it. The upload's own digest
recognises the same file sent twice; a per-session key recognises the same session in
a different export; and two records are one session when they share a day and a sport
and agree on duration within three minutes (and, when both state one, distance within
a kilometre). That one predicate is asked from both directions — an uploaded row asks
it of what is stored, and a spoken summary asks it of a day an upload already covers —
so a session cannot be held twice by arriving two ways. Only a genuine ambiguity, a
same-day same-sport record that does *not* agree, is handed back as a question; nothing
is written for that row until the athlete answers, and answering is re-sending the same
payload with a `resolutions` entry.

An upload can leave two sessions of one sport on one day, which a conversation never
could. That is the one place retraction changes: `sport` plus `date` may name more than
one record, and then nothing is removed until a `started_at` from the returned
`candidates` says which.

### Three provenances, because they are three different claims

`source: "athlete_reported"` is the athlete describing what they lifted. `source:
"prescribed_confirmed"` is the athlete confirming they did what the plan said,
with only the parts that differed named (issue #76) — the plan already holds every
set, and asking them to read it back is the friction that let strength evidence
lapse for two and a half weeks and produced a phantom 62.5 kg baseline.

`source: "athlete_imported"` is the third: a session read out of a file the athlete
uploaded. Still their own evidence and still not a provider actual — this product
observed none of it — but a coach weighing a progression needs to know whether the
numbers came from a device's export or from somebody's memory of the session. The
row also carries `imported_from`, the athlete's own name for the upload.

The distinction is not bookkeeping. A confirmed prescription tells a coach reading
a progression nothing the plan did not already say, while a described set does. So
each record names which it is, and so does the group above them: a build carrying
both reads `athlete_reported+prescribed_confirmed`.

Neither is a measurement, and neither displaces one. Where `strength_log` holds the
same `(date, exercise)`, the local row stands alone and the statement is dropped —
never merged, never averaged. That rule is unchanged by there being two kinds of
statement; the cheaper one to produce is exactly the one that must not be able to
overwrite a measured record.

Availability was not previously stored at all. It arrived inside one request
(`constraints.available_days`) and died with the conversation that carried it, so
every conversation asked again. Stored, it reaches `constraints` on every later
build, and `constraints.availability_source` names which of the two authors spoke:
`request` for this turn's statement, `athlete_evidence` for a standing one, `null`
when neither. `unavailable_days` is a separate statement rather than the
complement of `available_days` — naming a lost day confirms nothing about the
others, so `available_days_not_confirmed` survives a week that only names what is
gone.

Two precedence rules, and they point in opposite directions on purpose:

- **Availability:** the request wins. It is what the athlete is saying now; the
  stored value is what they said earlier.
- **Strength:** `health.db` wins, absolutely. Reported sets fill
  `strength_execution` only where no local strength log resolved at all — which
  is every hosted build. A measured per-set record is never displaced by a
  recollection, and the two never merge.

### A reported session is beside the provider's, never inside it

`body_measurements` and `reported_activities` reach the coach as their own
CoachContext groups, each row labelled `athlete_reported`. A reported session in
particular has no precedence rule at all, because it never meets a provider
activity: it carries no activity id, no match confidence and no completion, so
nothing can attach it to a planned session, it never enters `recent_actuals`, it
moves no coverage or freshness row, and reconciliation does not read it. A session
counted as both the athlete's word and the provider's record would be one week of
training read as two, and the loop's claim about what came back would stop being
about what Intervals actually holds.

One reader outside `recent_actuals` does look at it: a cycle session's own
`activity_evidence` (issue #30), the same review field a reported lift already
turns from `none_found` into `athlete_reported`. A same-day, same-sport reported
session does that and nothing else — attachment, completion, coverage and
freshness stay exactly as untouched as the paragraph above says.

The one thing said across that boundary is an observation on the reported row
itself: `provider_actual_same_day` is true when `recent_actuals` also holds an
activity of the same sport on the same date — the late-sync case, where the
athlete reported because the watch failed and the watch then synced after all.
Whether the two are one session is the coach's reading; nothing is merged,
suppressed, or scored.

Both are keyed one record per day (per sport, for a session), and restating
corrects rather than appends — the same rule reported lifts follow. A *spoken*
summary therefore holds one record per sport per day, and a write that displaces an
earlier one says so in its response, so two genuinely distinct same-day sessions of
one sport are combined rather than lost quietly. An upload is the exception, and the
reason is that it can be one: it carries start times, so a morning run and an evening
run arrive as two rows that are provably not one row restated.

Correcting is not the only way to unwind a statement. One route,
`retractAthleteRecord`, removes a record outright instead of replacing it: `kind`
picks the family (`strength_execution`, `body_measurement`, `activity_summary`) and,
where the record needs a second name, that name — the exercise, or the sport, with
just the date for a measurement, plus `started_at` when an upload has left two
sessions of that sport on that day. For strength, this holds regardless of whether the
record was `athlete_reported` or `prescribed_confirmed`. A retraction that finds
nothing on record is a no-op, not an error. The two keyed kinds — strength and
activity — also name what is on record for that day, so the athlete can retry
with the right name; a measurement is keyed by date alone, with no name to get
wrong.

Missing and unreadable stay distinct here as everywhere else. No file means
nothing was reported, which is an ordinary state and never blocks a build. A file
that exists and cannot be parsed raises, because reading it as "nothing reported"
would silently drop statements the athlete believes are still on record.

## Consequence for the coach

The two sources are selected on separate axes, and they compose. `--source`
picks the one provider supplying activities and recovery, and no substitution is
ever made for either. A failed *activity* read blocks the build: matching, the
cycle record and baseline evidence all run on it, so a context without it has
nothing to reconcile against.

The *recovery* read, on the intervals path where it is its own request, is graded
by how it ended, because the repairs are different and only one of them is
waiting:

| how the wellness read ended | the build | what the recovery half says |
| --- | --- | --- |
| answered, values in the window | continues | `fresh` or `stale` |
| answered, no value anywhere in it | continues | `failed` — looked, nothing there |
| network error or 5xx after the retry | continues | `unknown`, `intervals_wellness_read_failed` |
| 403, `WELLNESS:READ` not granted | continues | `unknown`, `intervals_wellness_permission_denied` |
| 401, the credential itself refused | blocks | — the connection is forgotten |
| a body the product cannot parse | blocks | — provider-contract drift |

None of the first four is evidence of recovery, and the two that block are the two
that do not clear on their own: a refused credential needs authorizing again, and a
response whose JSON or root shape is undocumented means this code no longer
understands the provider. `--health-db` is unrelated
to it: it opts the same build into the two standalone optional evidence groups,
`strength_execution` and `recovery_signals`, whichever provider `--source`
named. So the product path (`--source intervals`) does reach the structural
fields, and gets intervals' subjective feel, trustworthy elevation, and
`training_load` in the same context.

`reported_recovery` is the stored counterpart, and it is the one group here whose
absence was a gap rather than a design: a weight, a session, a sentence about how the
athlete felt each had somewhere to live, while a recovery reading they typed lived only
inside the context built from it and was gone by the next conversation. It is written
from `startCoachSession.recovery_signals` — sleep score, sleep duration, last night's
HRV and resting heart rate, four readings of the fourteen a group may carry — one
record per day, newest statement winning, and it is read back over the last 28 days.
That is a read window, not a retention limit: older rows remain in the athlete-evidence
store, are included in account export and are removed by confirmed account-data
deletion. It sits beside `recovery_signals` and never inside it, the boundary a reported
session already keeps from `recent_actuals`.
Days the device group already answers are left out of the read: that is the storage rule
itself — keep and read what no provider can answer — and it is also what makes the group
affordable, since the context has a hard character ceiling and two full groups of the same
days do not fit inside it. The cost is stated rather than hidden: an athlete who reads 62
off their watch on a morning the provider later syncs as 58 has their figure left out of
that day.

Within the upload's seven-day window, restating a day's reading corrects that value
without removing the other readings held for the day. `retractAthleteRecord` with
`kind: "recovery_reading"` and the date removes that day's entire stored recovery
record; a repeat finds nothing left, and provider readings remain unchanged.
Confirmed account-data deletion removes all retained days with the account; see
[account lifecycle](account-lifecycle.md#deletion).

`recovery_signals` holds both origins at once, day by day. The intervals wellness read is
made over the whole request and its daily rows for one cycle fill the same per-day
container — `sleep_score`, `sleep_duration_sec`,
`hrv_last_night_ms` (intervals' raw RMSSD) and `resting_hr_bpm`, the four of that shape
the provider can answer. Before this, that container was null for anyone without a local
database or an upload, and the only recovery evidence in the context was `recovery_trends`
— a label computed from values the coach never saw, over a week that could end before the
nights worth reading (issue #358). The trend and the three coverage entries are unchanged
and still computed over the 7-day window; what widened is the read and what the coach is
handed.

**A client upload wins the days it names, and only those.** Replacing the group outright
cost the athlete evidence for speaking: one morning read off a watch face displaced a
cycle of provider rows, so stating a figure left the coach with less than stating nothing
(issue #364). Neither does the reverse hold — an upload carries readings the provider has
no column for, so dropping it whenever the provider answered anything would take those
away instead. Both describe the same morning where they overlap, and the athlete looking
at their own watch in this conversation is the later reading. The group's `source` is read
off the rows that survived rather than decided in advance, the same rule
`_strength_execution_source` follows. A local health database is untouched by any of this
and still fills the group on its own.

That composition assumes one machine, and most athletes do not have one. `--health-db`
names a file on the machine running the build, populated through `garminconnect`
with the athlete's own Garmin username and password. A hosted product cannot ask
for those credentials or open that file, and assumes nobody has such a database at
all. Recovery evidence the athlete states arrives as values instead: `{source, days}` in
`startCoachSession.recovery_signals`, however the client came by them — numbers the
athlete read off their watch face, an export they pasted, or a local source the
client read for itself. The route in is not asked about; the values and a short
`source` label are, and the coach weighs that provenance itself. Only `date` is
required per day, so a client sends the readings it has. The gateway derives the
window, fills the unsent readings with `null`, rejects duplicates,
out-of-window/all-null rows and impossible numeric values, prefixes provenance with
`client-uploaded:`, and puts the group in that response's CoachContext. It never
receives a path, credential or raw provider payload, and never accepts a figure the
model invented rather than observed. The four dated readings described above are
saved separately as `reported_recovery`; the other uploaded recovery figures are
not saved as recovery records. The CoachContext itself is held temporarily in the
gateway's process memory so the client can name it by `context_id` on the two
decision calls instead of resending it (issue #355). That cached context is not
written to the store or included in an export; a confirmed decision may retain its
hash and the model's evidence summary. A later session reads provider evidence and
the stored recovery records available for its window; it does not recover the
other uploaded figures unless the client supplies them again.

`strength_execution` follows a different boundary: the athlete can report the
sets themselves, which is a thinner record than the measured one and a far better
one than nothing.

`movement_history` is not a fourth source. It is `strength_execution` — from
whichever of the two paths supplied it, measured file or athlete report — grouped
by movement instead of by date, with the prescription for the same date beside
each occurrence. It inherits that group's availability exactly: `null` wherever
`strength_execution` is `null`, and no wider window than the one it came from.

`baseline_evidence` is not a fifth source either. It reads groups already in the
context — `recent_actuals` for the running fields, `movement_history` for the
strength ones — and states, per `athlete_baseline` field, what the baseline
claims beside what was observed and how many observations back it. Nothing in it
is a verdict, and a field the window holds nothing for says so rather than being
altered.

Its weekly running rows are the one claim read from *both* kinds of evidence: the
provider's actuals and the athlete's own dated records, merged into one list of
sessions and counted once each. A stored row whose day and sport the provider also
holds is dropped, the same same-day-same-sport reading `reported_activities`'
`provider_actual_same_day` flag already states, so a session the device recorded
late is never counted twice. Every week names the sources that cover it, and that
is what separates the two answers a blank week can have: the provider covers every
week inside the span it was read on, so a week with nothing in it there is a
zero; a stored record covers only the days it holds, so it can add a week and can
never empty one; and a week no source covers is left out rather than reported as
zero kilometres. `km` sums the runs that stated a distance and
`runs_missing_distance` says how many did not, which is `training_history`'s own
partial-sum rule — the two are the same evidence at two grains and must not sum it
two different ways.

Volume is the only claim read this way, and deliberately: the other rows are about
how a session was *executed* — what pace, what heart rate, how long — and a stored
row carries the athlete's word for a session rather than a measurement of it. A
week's kilometres are a count of sessions and their distances, which the athlete's
own record states as well as a device does.

`training_history` is not a sixth source either, and it is not windowed at all —
the other five groups above all read a 42-day-or-shorter span, and this is the
one place in the context that deliberately does not (issue #101). It is also
where the evidence the per-session groups stop at now goes: `recent_actuals` and
`reported_activities` report rows from `review_frame.detail_horizon_start` — the
earliest of the previous Monday, the cycle start, and the plan's own week start —
and everything before that is here, by month (issue #233). The provider read
itself is unchanged at 42 days: matching, the cycle record and
`baseline_evidence` all still run against the full span, and `baseline_evidence`
states it per claim. It rolls up
the athlete's complete `reported_activities` and strength-report history — every
row either has ever held, not the recent slice `strength_execution` and
`reported_activities` read — into one bucket per calendar month per sport:
session count, total minutes and total km among the rows that actually stated
one, and how many of the bucket's rows carry each provenance. Strength counts
distinct training days across its two containers (a coarse activity summary and
a per-exercise report can describe the same gym visit) rather than rows, so one
workout is never counted twice. Only months holding at least one row appear, at
most the most recent 24 — `truncated` and `earliest_observed_month` say plainly
when older evidence exists beyond what is shown, rather than letting a dropped
month read as a month with nothing in it. A separate `movement_longevity` list
carries each movement's earliest and heaviest observation across the same
unwindowed history, reusing `movement_history`'s own top-load reading so the two
never disagree about what counts as heavier within one day.

This exists because a 42-day window cannot answer "how has my volume changed
this year" — reading the account's oldest evidence as the athlete's oldest
training is exactly the mistake issue #101 opened on. `null`, with its own
unknowns note, means the athlete has reported nothing long-range yet; it must
never be read as "never trained", the same rule every other evidence gap in this
file already follows. What this group does not reach: a Garmin-connected
provider's own pre-connection activity history is a different, still-open half
of issue #101, structurally unavailable to a hosted build with no local
database to read it from.

`training_breaks` is not a seventh source, and it is the second thing derived from
that merged list (issue #222). A calendar month cannot show a stop that begins
inside one month and ends inside another: an athlete who stopped on 9 March and
came back on 26 April leaves a March holding eight days of training and an April
holding four, so the buckets read as two light months and the seven weeks off are
in neither. Each row is a sport, the blank's start, end and length in days, the
last observation before it and the first one back, and the nearest monthly volume
either side that the break did not cut through. Dates and observations only:
injury, travel, illness and a change of mind all leave exactly these rows, so
nothing here says why, nothing concludes anything about what the athlete came back
able to do, and nothing is scored. `null` means no blank of at least 28 days runs
inside the record — which `training_history.earliest_observed_month` says the reach
of, so it is never a claim that no stop ever happened.
A blank that runs from a stored row before the provider's read window to the first
row inside it is skipped, because the provider's rows for that span have aged out of
the read: that span is unknown, not a stop (issue #532).

`evidence_expectations` is not an eighth source either. It reads evidence the
groups above already carry and reports one dated row per *stream* that has ever
produced an observation: when it first arrived, when it last did, how many
observations there were, and how many days of silence have run since (issue
#28). It exists because a stream that supplied evidence for months and then
stopped currently looks exactly like one that was never there — both are a null
group beside an `unknowns` line that read the same on the first day the product
was ever run, so nothing separates a supply that broke from a supply nobody has.

**`freshness` is about the read; this is about the record.** They are separate
questions and nothing joins them: a wellness read that failed this morning is
this turn's news and the freshness table already grades it, while a strength log
that went quiet in June is a fact no single read can see. Nothing in this group
looks at `freshness`, `coverage` or any `unknowns` string, and nothing outside it
moves because of it — no validator branches on it, no `unknowns` entry comes from
it, and no `activity_evidence` value changes.

A stream that has never produced anything has **no row**, and that is the whole
false-positive control: never seen is not expected, and not expected is not
reported, so an athlete who never claimed a recovery device is never told one is
missing. There is no list anywhere of streams an athlete ought to have. Nor is
there any verdict on a row — no status, no expected flag, no severity, no score
— because how long a silence has to run before it means something depends on the
athlete and the season, and a threshold here would be that judgment made in the
wrong layer. Whether the record went quiet because the athlete stopped training
or because they stopped saying so is exactly the question the row does not
answer.

Four streams, and what is left out is left out for reasons rather than for now:

| stream | reads |
| --- | --- |
| `provider_activities` | the activity read's own rows, over the window it named — the one row whose `basis` is `read_window` rather than `stored_record`, because its first observation is bounded by the span this build asked for |
| `athlete_reported_activities` | spoken sessions only |
| `athlete_reported_strength` | described sets and confirmed prescriptions together — two different claims, but one supply |
| `athlete_body_measurements` | stated weigh-ins only, over the athlete's whole history rather than the 42-day slice `body_measurements` carries |

Both athlete-written streams take spoken records only, and the imported half of
each container is not a stream of its own either. An upload is one event, not a
supply: a file holding a year of sessions, or a year of weights out of an Apple
Health export, arrives on one day. Letting its rows set a stream's dates would
report a supply that ran for a year and then stopped, when nothing about what
the athlete does changed at all and one file simply arrived. An upload's own
rows are read by `training_history`, at the grain that question needs.

Provider wellness and reported recovery are not included in `evidence_expectations`.
The provider's daily wellness rows are read live for one cycle and are not kept as
a durable supply record; the trend and coverage summaries still use seven days.
The four `reported_recovery` readings do now have durable dates, but this view does
not yet report their supply history. Their absence from this table is not evidence
that the readings were never stored. `strength_execution` from a local `health.db`
also has no durable supply record here, and `segment_execution` is out for
a different one: its rows are the provider's own activities read a second way, so
a stream for it would count `provider_activities` twice.

Without a local `--health-db` or client upload, Intervals may still provide
`recovery_signals`, and stored readings may still provide `reported_recovery`.
Each group is `null` only when its own sources provide no usable evidence;
`strength_execution` can still carry sets the athlete reported in the window.
Missing optional evidence never blocks a build and says nothing about the athlete's
recovery. A *configured* local path that cannot be read does block, like any other
configured-but-broken source; absence of optional hosted upload does not.

Two gaps survive this and are worth stating, because reachable evidence is not
the same as corrected state:

- `athlete_baseline` is still written by judgment, deliberately: nothing derives
  it from the evidence, and no threshold promotes an observation into the
  written figure. What changed with issue #32 is that the drift is stated
  instead of discovered — `baseline_evidence` puts each written figure beside
  what was observed and its dated counts, and a baseline found wanting is
  updated as an ordinary recorded decision from whichever mode the coach is
  already in. The comparison no longer has to be recomputed to be seen; which
  side of it is right still does.
- A `recovery_signals` group is present, not complete. Over a window reaching
  back past the start dates in the caveat above, the earlier days are
  unobserved — which is a thinner reading, not a reassuring one.

## Optional local Hevy snapshot

For a read-only preview, append `--hevy-json /private/workouts.json` to
`python -m garmin_coach_loop.cli build-context` with your usual source and state
arguments. Supply one athlete's completed Hevy workouts as JSON. The ordinary
activity source is still required. The flag reads a file for this build only.
It does not fetch pages, store credentials, sync accounts or change the plan.
Keep both input and context output private.

A minimal synthetic input keeps the original workout values.

```json
{
  "workouts": [{
    "id": "sample",
    "start_time": "2026-01-08T08:00:00Z",
    "end_time": "2026-01-08T08:30:00Z",
    "exercises": [{
      "title": "Row",
      "exercise_template_id": "sample-row",
      "sets": [{"type": "normal", "weight_kg": 12.5, "reps": 9}]
    }]
  }]
}
```

[Hevy Trainer](https://help.hevyapp.com/hc/en-us/articles/43572343844247-How-Hevy-Trainer-Settings-Work)
takes individual dumbbell weights in equipment settings and shows the combined
load for a two-dumbbell prescription. Logged workouts do not identify which
convention an athlete followed. Preserve the recorded numbers and set boundaries.
Never infer per-hand weight, per-side reps or combined load from the title.
Missing values stay null.

### Athlete conventions

Optionally pass `--hevy-conventions /private/preferences.json` with the
snapshot. Use a separate file per athlete. An example for an athlete who
confirmed the combined load and total repetitions follows.

```json
{"conventions": [
  {"exercise_template_id": "sample-row", "from": "2026-01-01",
   "load_basis": "combined", "rep_basis": "total"}
]}
```

Append a new rule with the date the athlete changed their practice. Each
rule replaces the previous rule for that exercise from the specified local
workout date. An omitted field returns to its default. For a one-off correction,
put either field on the exercise in the local snapshot. That field takes
precedence over the preference file for this occurrence only. These fields are
Coach annotations. They do not update Hevy.

- Load accepts `as_logged`, `combined`, `per_hand` or `assistance`.
- Repetitions accept `as_logged`, `total` or `per_side`.

The default `as_logged` leaves the convention unspecified. Explicit units
label separate movement histories to avoid comparing incompatible numbers.
This can also prevent automatic matching to an unlabelled baseline.
Use `load_basis: "assistance"`
for assistance, including custom or localized titles. The assisted chest dip
template and titles containing `(Assisted)` default to assistance. This preview
covers lifts. It omits free text, media, distance and duration metrics.
Set types other than normal appear in notes and still enter movement history.

A Hevy workout contributes set evidence and a training day without creating a
second device event. Identical workout IDs collapse. Conflicting copies or
same-day overlap with another local set log require resolution before building.
Separate Hevy IDs remain separate even on the same local date.

To pair a watch activity, copy its exact `recent_actuals` ID into the workout's
optional `activity_id`. Optionally list confirmed false starts in the same
workout's `test_activity_ids` array. Each ID must identify a distinct strength
event on the same local date. Linked device set summaries are suppressed.
Only confirmed false starts leave the recent activity list. Provider aggregates
already calculated upstream remain unchanged. Without IDs, device events and
their summaries stay visible because the date alone cannot establish a match.

## Single-record handoff

With health data enabled, a connected assistant can pass **one completed record** from an athlete-authorized service or file. The service stays connected to the assistant. Coach receives only the selected record. It never requests an API key or syncs that account. The normalized copy lives in the owner's athlete evidence and follows its export and deletion lifecycle.

For example, save this synthetic input outside the repository as `record.json`.

```json
{
  "source": "My Log",
  "kind": "strength",
  "start_time": "2026-06-14T07:10:00+08:00",
  "end_time": "2026-06-14T07:50:00+08:00",
  "title": "Upper body",
  "exercises": [
    {
      "title": "Bench press",
      "sets": [
        {"type": "warmup", "weight_kg": 20, "reps": 10},
        {"type": "normal", "weight_kg": 35, "reps": 8}
      ]
    }
  ]
}
```

- Keep offsets on both timestamps. Use a short service label beginning with a letter. The remaining characters may be ASCII letters, digits, spaces, dots, underscores or hyphens. Limit the label to 40 characters.
- For strength, use up to 100 exercises and 500 sets in total. Keep order and use `normal`, `warmup`, `dropset` or `failure`. Preserve unknown weights or reps as JSON null.
- For `activity`, replace title and exercises with `sport` (running, cycling, swimming, walking or other) and `distance_m` (number or null). For `sleep`, replace them with integer `asleep_minutes` within the stated interval.
- Leave out IDs, credentials, links, notes, location and raw exports. A truncated timestamp or unknown field can silently change identity or expose private data. The importer rejects that record without affecting planning. A provider with extra fields can still supply the selected values.

**Hosted MCP.** Send the object alone as `getCoachState.preview_record` for a read-only preview. When explicitly asked to save it, call `importAthleteHistory` with `format="external_record"`, the same object under `record` and `confirmed=true`. A duplicate returns the same `external_receipt.record_id`. Different contents at the same service, kind and instant are refused. To withdraw, pass `kind="external_record"` and the exact `record_id` to `retractAthleteRecord`. Check `removed` to distinguish removal from a no-op. To correct a conflict, withdraw the old record before saving its replacement.

**Local CLI.** These commands address a local store. Use the same `--state-dir` throughout.

```sh
python3 -m garmin_coach_loop.cli import-record --record "$HOME/record.json"
python3 -m garmin_coach_loop.cli import-record --record "$HOME/record.json" --confirm
python3 -m garmin_coach_loop.cli list-records
python3 -m garmin_coach_loop.cli retract-record --record-id "$RECORD_ID"
```

**Read-back.** `getCoachState`, `startCoachSession` and local context reports show up to eight records in `external_records`, separate from provider actuals and the validated plan context. Page backward with `getCoachState.external_before` or `list-records --before` using `more_before`. Dates use the athlete's timezone. Only same-source observations of the same kind and sport are compared. Overlapping records of the same kind carry `overlap_unresolved` and cannot serve as baselines. Strength counts compare each movement with its latest eligible occurrence, using identical ordered loads and complete normal working sets. No observation completes a planned session or writes to Intervals. Review the provenance before combining evidence that may describe the same workout.
