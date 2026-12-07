# Hardware control: reconcile the current period (#952)

- **Status:** proposed, design only. No implementation lands with this document.
- **Issue:** #952 (period retries replay stale commands).
- **Consumers:** #939 (Huawei forcible export, #925 part B) and #879 (force mode).
  Both rebase onto this once it is implemented.
- **Normative output:** the "Hardware control" section in
  `docs/agents/architecture.md`, added in the same PR as this spec.

## 1. Why

#939 took ten review rounds and did not converge. About 32 findings came out
of those rounds, and roughly 10 were inherent to Huawei. The rest were one problem:

- **Stale arguments.** A retry replays the period, intent, rate and grid
  charge it captured when the first write failed, minutes earlier.
- **Repeated applies.** Several callers re-apply the period with their own
  copies of the arguments.
- **Quarter-number keying.** The plan is looked up by quarter number, which
  changes meaning when tomorrow's plan replaces today's at 23:55.

The Huawei controller collected 12 guards, and 10 of them existed only to
second-guess its callers. Every new guard opened a new interleaving. The full
round-by-round assessment is in the PR that adds this document.

Process causes, confirmed against the evidence:

1. The retry design (#754, #786) **documents "capture and replay" as its
   intent**, and no document states the opposite. The opposite rule exists only
   in code comments (#551/#552 read-compare-write) and indirectly in rules.md's
   ban on substituting a stale value for an input.
2. #939 was split to "Huawei-only" with the shared fix deferred to #952, but it
   kept trying to become mergeable with local guards instead of waiting.
3. Nobody named the principle. The class was recognised early ("the stale
   replay affects every platform"), but each fix patched the replay or added
   a record.
4. A timed, stateful hardware command (start, timeout, stop, status lag) got no
   design step before it was implemented.
5. Fork PR: no bot review. Rounds 1–5 were plain comments, so the 3-round
   escalation cap first fired at round 9.

**The intent is to state the principle once, make the manager honour it, and
let controllers stay simple.**

## 2. How it works today (origin/main 22ab672b)

The current period's controls are written by four paths, each assembling its
own arguments:

| Path | Trigger | Arguments come from |
|---|---|---|
| `update_battery_schedule` → `_apply_period_schedule(period)` | quarterly cron (:00/:15/:30/:45), startup, re-plan | fresh: plan arrays indexed by quarter number, some gates by timestamp |
| `_schedule_period_retry` closure | +3 min, then +3+8 = +11 min after a failure | **captured** at the first failure: intent, rates, grid charge, authorization |
| `apply_discharge_inhibit` | every minute | **captured** `_desired_*` snapshot from the last `_apply_period_schedule` |
| `adjust_charging_power` | every minute | `get_period_settings(quarter number)`: plan array by quarter number |

Further facts the design must respect:

- **The writers run concurrently.** APScheduler uses a 20-thread pool. A
  quarterly cycle that is still optimizing, the minute jobs and a retry can
  all reach `apply_period` at the same time, and nothing serialises them.
- **The plan arrays change meaning at 23:55.** `prepare_next_day` calls
  `apply_intents` with tomorrow's schedule, so `strategic_intents[95]` reads
  tomorrow's 23:45 during today's last quarter. The timestamp lookup
  (`ScheduleStore.get_period_data_at`) is already DST-safe and skips a schedule
  that doesn't cover the moment. Some gates use it and others don't.
- **Two ways to compute period length.** `_apply_period_schedule` uses
  `24 / len(actions)`, and other code uses a fixed 0.25 h. On a 92- or
  100-quarter DST day the first gives 0.2609 h or 0.24 h, so today's
  `battery_action_kw` is wrong on those two days a year. This is a latent bug
  the design fixes.
- **For the current period, the store and the controller arrays hold the same
  plan.** `_create_updated_schedule` stores the cycle's `OptimizationResult`,
  then fills `strategic_intents[p]` from `period_data.decision.strategic_intent`
  and `actions[p]` from `decision.battery_action or 0.0`, for every
  `p >= optimization_period` (which is the current period). The apply and
  non-apply paths both install those arrays. The 23:55 next-day schedule has
  no entries for today, so a timestamp lookup falls through to today's newest
  schedule. Switching the source to the store therefore changes nothing for
  the current period except at the day boundary, which is the case being
  fixed.
- **"No plan" already means "no write".** If the arrays don't cover the
  period, `_apply_period_schedule` logs a warning and returns. The arrays are
  only installed after the store, so whenever the store lacks the current
  period, the arrays do too.
- **Controllers keep their own write history** (`_last_written_*` in the base
  controller and SolaX-Growatt) to avoid re-writing unchanged values. That is
  legitimate deduplication, but nothing states when such history may decide
  what the hardware does.
- **The TOU side already reconciles** against the hardware (#551/#554:
  `reconcile_hardware`, read-compare-write). The per-period side doesn't.
- Each `PeriodData` in the store carries `decision.strategic_intent`,
  `decision.battery_action`, `decision.intra_period_discharge_allowed` and its
  energy flows. That is everything the period write needs, keyed by timestamp.

## 3. Goals, non-goals, anti-goals

**Goals**
- One place works out what the battery should do *now*. Every hardware write
  of the per-period controls goes through it.
- A retry means "reconcile again now", never "replay what we tried".
- The plan is looked up by period start time, never by quarter number.
- Live inputs (inhibit, SoC, force mode) are read once per reconcile.
- Writes are serialised.
- A written contract for inverter controllers, so that #939 and #879 have a
  rule to rebase against and a reviewer has a rule to review against.

**Non-goals**
- No change to the optimizer, intents, rate mapping or the TOU/period-list
  sync (`apply_intents` / `sync_to_hardware` / `reconcile_hardware`).
- No change to the quarterly re-plan cadence or to `prepare_next_day`.
- Not a per-minute control loop (see §5).

**Anti-goals** (a failure even if the tests pass)
- More writes to the inverter than today in steady state. The Growatt cloud
  rejects bursts of writes (#741).
- A controller that re-derives plan or live-input facts the manager already
  decided ("one fact, one declaration").
- A failure that disappears: a dropped retry must still reach the
  `period_apply` banner (#875) unless a later write for that period succeeded.

## 4. Principles

These go into `docs/agents/architecture.md` → "Hardware control" verbatim, and
they are the review bar for #952, #939 and #879.

1. **Derive, never replay.** Every hardware apply works out the wanted state
   fresh, from the clock's current period, the current plan and live inputs.
   Nothing is computed from arguments captured at an earlier time.
2. **A retry is a reconcile.** A retry calls the same entry point with no
   arguments. A retry whose period has ended is dropped, and its failure is
   still reported unless a later write for that period succeeded.
3. **Plans are keyed by time.** Plan lookups use the period's start timestamp,
   never a quarter number into an array that is replaced at the day boundary.
4. **One read per input per apply.** The manager reads each live input once
   and passes the result down. Controllers do not read the plan or live inputs
   themselves.
5. **One entry point, serialised.** Timers, restarts, sensor changes and user
   overrides all call the same reconcile, which holds a lock. None builds
   arguments of its own.
6. **Controllers compare, then write.** A controller writes only what differs
   from the hardware's reported state. Where the hardware can't report it,
   the controller compares with its own last *confirmed* write. It keeps
   command history only for effects the hardware can't report, such as a
   command that timed out but may have landed.

## 5. Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| A | **One reconcile step, called by the existing triggers.** Pure `derive_period_target()` + locked `reconcile_current_period(trigger)`. Retries carry no arguments and are timed from the first attempt. | Same write cadence as today. Moderate diff, confined to the manager plus the `apply_period` signature. | **Chosen** |
| B | Periodic control loop: one job reconciles every minute, other triggers only nudge it, and the next tick is the retry | Simplest model, but changes write cadence on every platform: up to 14 attempts a quarter on a failing link (the #741 risk), which we can't validate ourselves | Rejected for now. A grows into B if wanted later. |
| C | Minimal patch: retries re-call `_apply_period_schedule(current period)`, add a lock | Smallest diff, but keeps the `_desired_*` snapshot, the quarter-number lookups and the unstated controller contract. That gap produced #939's guards. | Rejected |

## 6. Design

### 6.1 `PeriodTarget`: the wanted state for one period

A frozen dataclass (in `core/bess/`, beside the controller base) that holds
everything a controller needs to act on the current period:

| Field | Meaning |
|---|---|
| `period_start` | aware datetime, the identity of the period (replaces quarter number as key) |
| `period_index` | for logs and display only, never for lookup |
| `intent` | commanded intent: the plan's, or the forced one (§6.7) |
| `battery_action_kw` | the plan's (or forced) power for the period, using one period-length source |
| `grid_charge`, `discharge_rate`, `charge_rate`, `block_passive_charging` | as today's `apply_period` arguments, **after** the gates and the inhibit |
| `at_reserve_floor` | from the one SoC read |
| `discharge_authorized` | after the inhibit |
| `inhibit_active` | the one inhibit read, so controllers never read it again |
| `forced` | whether force mode supplied the intent |

Equality is value equality. That is what the minute tick and the dedupe in
§6.4 compare.

### 6.2 `derive_period_target(now, store, live, force_mode) -> PeriodTarget`

A pure function. It takes no controller handle, so it is unit-testable without
mocks:

1. `period_start` and the period length come from two new `time_utils`
   helpers. `time_utils` has no floor-to-period or period-length helper today,
   so the builder adds them. That gives one source for both, DST-correct: a
   quarter is 0.25 h on every day.
2. `period_data = store.get_period_data_at(period_start)`. If that is `None`,
   there is no plan for this moment, and the apply writes nothing, as today.
   It is reported as a runtime failure instead of today's bare warning,
   because a silent no-op is what rules.md forbids. (Call made during
   write-up.)
3. `intent` comes from `period_data.decision.strategic_intent`, and
   `battery_action_kw` is `(decision.battery_action or 0.0) / period_hours`,
   the same values the controller arrays carry today (§2). Then force mode is
   applied (§6.7).
4. Rates, the intra-period ceiling lift, IDLE hold release and export
   curtailment come from the same rules as today (`compute_rates_for_period`'s
   mapping, `discharge_ceiling_lifts`, `idle_hold_releasable`), fed from
   `period_data` and not from arrays.
5. The inhibit and reserve floor come from `live`, a `LiveInputs` value the
   caller read once.

The mapping methods move from "look up `strategic_intents[period]`" to
"take the intent as an argument". The DP and the mapping rules themselves are
unchanged.

### 6.3 `reconcile_current_period(trigger) -> ApplyResult`

The only caller of `InverterController.apply_period`:

```
with self._control_lock:
    live   = read_live_inputs()            # inhibit, SoC: once
    target = derive_period_target(now(), store, live, force_mode)
    if trigger is MINUTE_TICK and target == self._last_attempted:
        return NOOP                        # unchanged: timed retries own failures
    self._last_attempted = target
    result = inverter_controller.apply_period(controller, target)
    record(result, target)                 # last_applied / pending failure / banner
    apply export-limit curtailment as today, from the same target
    return result
```

The callers are the quarterly cycle (after the new plan is stored), startup,
the minute tick (which replaces `apply_discharge_inhibit`), retries, force-mode
set and clear, and a platform switch. The lock is a non-reentrant
`threading.Lock` held only around derive and apply, never around
optimization. A caller that finds it held waits. The design leaves the
timeout to the builder; a quarterly cycle waiting a few seconds behind a
minute tick is acceptable.

`_desired_*`, `_last_applied_discharge_rate` and
`_last_applied_discharge_authorized` are removed. They are replaced by:
- `self._last_attempted: PeriodTarget | None`, which deduplicates minute ticks;
- `self._last_applied: PeriodTarget | None`, the last success, which retries
  and the banner rule use.

The minute tick compares with the last *attempted* target, not the last
applied one. So a failed write is not re-sent every minute. Today's tick
does that whenever the discharge rate differs, which is the #741 write burst.
A failure is retried only by the timed jobs in §6.4. The tick still writes at
once when the target itself changes, for example when the inhibit flips.
(Call made during write-up.)

### 6.4 Retries

- On a failed apply, record `PendingFailure(period_start, first_attempt_at,
  attempts, error)`.
- Schedule retries at `first_attempt_at + 3 min` and `first_attempt_at + 8 min`.
  The delays are measured from the original write, which fixes today's +11 min.
  The log text states the real delay.
- A retry job calls `reconcile_current_period(RETRY)` with no arguments.
  - If `floor_to_period(now) != pending.period_start`, the period has ended.
    Drop the retry, and raise the `period_apply` banner for that period unless
    `_last_applied.period_start == pending.period_start`, meaning a later write
    for that period succeeded.
  - Otherwise reconcile normally. A re-plan, an inhibit change or force mode
    in between is therefore honoured automatically.
- **Any successful apply for the same `period_start` clears the pending failure
  and cancels its remaining jobs**, whatever triggered it and whether or not
  its target matches the failed one.
- `PendingFailure` holds the scheduled job ids and the attempt count. Only one
  is pending at a time. A failure in a new period replaces the previous one,
  which is first reported by the drop rule above.
  (Call made during write-up.)

### 6.5 Minute tick

`apply_discharge_inhibit` becomes `reconcile_current_period(MINUTE_TICK)`.
Because the target already includes the inhibit, "inhibit changed" shows up as
"target differs from last attempted", and nothing else needs to change. In
steady state the tick writes nothing, which meets the §3 anti-goal.
`adjust_charging_power` keeps its job and its power-monitor logic, but reads
`charge_rate` and `grid_charge` from the latest `PeriodTarget` (or a
timestamp-keyed derive), not `get_period_settings(quarter number)`.

### 6.6 Controller contract

`apply_period(controller, target: PeriodTarget) -> tuple[bool, str]` replaces
today's seven control arguments after `controller`. All overriding controllers
change with it. Their tests build targets through one test factory instead of
passing positional arguments. `compute_rates_for_period` and the gate helpers
take the intent and the power as arguments instead of indexing
`strategic_intents`. The display paths (`get_period_settings` for the UI,
`_mode_display_fields`) are not hardware writes. They stay out of scope and
keep their arrays. (Calls made during write-up.)

Every controller must:

1. **Act on the target only.** Do not read the plan store, the inhibit or
   SoC. Those are in the target.
2. **Be idempotent.** Applying the same target twice must not cause a second
   physical effect. Compare with the hardware's reported state when it can
   report it. When it can't, compare with the last *confirmed* write, keyed by
   `period_start` where the command is timed.
3. **Keep history only for effects the hardware can't report.** Example: a
   start that timed out but may have landed must still be stopped later.
4. **Report failure, never swallow it.** Return `(False, msg)`. The manager
   owns retries and banners.
5. **Implement `leave_control_mode`** for any effect that outlives BESS's
   control (timed commands, VPP remote control).

Existing `_last_written_*` dedupe in the base and SolaX-Growatt controllers is
contract-compliant (rule 2, the "can't report" case) and stays.

### 6.7 Force mode (#879) on this design

Force mode is an input to `derive_period_target`, not a schedule swap seen by
the period write:

- When active and supported by the platform, it supplies `intent` and
  `battery_action_kw`, and sets `forced=True`.
- `derive_period_target` bypasses the plan-derived gates for a forced period:
  the ceiling lift, export curtailment (a curtailment already left on is still
  released) and the IDLE hold release. These are the bypasses #879 now adds
  inside `_apply_period_schedule`. The inhibit still applies.
- Setting or clearing force mode calls `reconcile_current_period(FORCE_MODE)`,
  so the change takes effect immediately and not at the next tick.
- #879's substituted schedule for the TOU/period-list sync
  (`apply_intents` / `sync_to_hardware`) is out of scope here and keeps its
  design. History still records the commanded intent.

### 6.8 Huawei (#939) on this design

**Keep:**
- the 16-minute forcible discharge at the target power, re-sent for a new
  `period_start` or power
- the explicit stop when the target is not an export
- the power cap at the battery's maximum discharge power
- the status-sensor check, so an export a restart left running still gets
  stopped
- `_stop_owed` (a start that timed out may have landed)
- the device-ID precheck, `leave_control_mode`, the health check, and the
  fakes and tests

**Drop:**
- the `ScheduleStore` injection and `_plan_exports_now`
- the "apply ignored, plan exports" and "rate-0 ignored" branches
- the controller's own inhibit read
- the ordered start and stop records (`seq`)
- the "failed earlier this quarter" short-circuits

**Replace** the idempotency check with: "is an export at
`(period_start, power)` already confirmed?" Starts are recorded as
`(period_start, power_w)` only on success. The status sensor decides whether
a stop is needed.

The two open review nits resolve themselves:
- A mid-quarter power change produces a different target, so a new start is
  sent.
- A status-sensor outage matters only when a stop might be needed (an export
  was started or is owed, or startup).

`test_huawei_export_across_midnight.py` becomes a regression test for §6.2's
time keying.

## 7. Staging

1. **This PR:** the spec plus the `architecture.md` "Hardware control"
   section, with its guidance budget raised.
2. **#952 implementation PR:**
   - `PeriodTarget`, `derive_period_target`, `reconcile_current_period`, the
     retry rework, and the minute tick.
   - `apply_period(target)` adopted across all controllers, with mechanical
     signature changes only.
   - `adjust_charging_power` keyed by time.
   - Golden and R == P suites must stay bit-identical, since behaviour is
     unchanged outside the stale and concurrent cases. The one deliberate
     difference is the DST-day period length (§2). If any fixture is a 92- or
     100-quarter day, re-pin it and state the measured delta in the PR.
3. **#939 rebase**, by the contributor, per §6.8.
4. **#879 rebase**, per §6.7.
5. **Process guards** (§9), each in its own small PR.

## 8. Testing

Every test asserts outcomes (what the hardware received and when), using the
existing mock controller.

- A retry after its period ended writes nothing, and the banner is raised only
  if no later write for that period succeeded.
- A re-plan between the failure and the retry: the retry writes the new plan.
- The inhibit clears between the failure and the retry: the retry writes the
  planned rate, not 0. The reverse case writes 0.
- Retry timing: +3 and +8 from the first attempt.
- At 23:55 with tomorrow's plan applied, a reconcile at 23:57 writes today's
  23:45 target.
- DST: the period length used for `battery_action_kw` comes from one source
  and matches the store's on 23 h and 25 h days.
- Concurrency: two triggers fired together produce serialised applies, and
  the second is a no-op if the target is unchanged.
- Steady-state minute ticks produce zero writes. During a pending failure with
  an unchanged target, ticks also write nothing, and only the +3 and +8 jobs
  retry.
- A successful apply in the same period, whatever triggered it, cancels the
  pending retries.
- No plan for the current period: no write, and a runtime failure is
  recorded.
- **Structural:** `apply_period(` has exactly one call site in
  `battery_system_manager.py` (a test or a `quality-check.sh` grep). This
  enforces principle 5 mechanically.
- Existing selector goldens, VPP baseline and `run_scenario_realized` R == P
  suites stay unchanged.

## 9. Process guards (from the escape analysis)

In the order the implement-issue escape analysis prefers:

1. **Mechanical**
   - the single-call-site check (§8)
   - `backlog-rhythm.sh` counts every review round with findings toward the
     3-round cap, not only `CHANGES_REQUESTED`
2. **Skill step**
   - `/code-review` re-reviews and `advance-pr` read the earlier rounds
     first.
   - A finding that shares its mechanism with an earlier one is reported as a
     class, with a proposed structural owner, and escalated. It is not added
     as another instance.
3. **Prose rule**
   - the architecture.md "Hardware control" section
   - It qualifies because it is a generic principle with an earlier
     documented escape of the same class (#551: writes against a stale cached
     model; #898: a remembered write taken as the hardware's state).

## 10. Left to the builder

- The module location and names of `PeriodTarget`, `LiveInputs` and
  `ApplyResult`.
- The lock timeout, and whether a waiting minute tick is skipped rather than
  queued.
- Whether `adjust_charging_power` reads the cached last target or derives
  again by timestamp (both satisfy principle 3).
- Splitting the #952 implementation into two PRs (manager first, then the
  controller signature), if the diff is large.
