# Execution reliability and model-call cost control — 2026-10-26

This is a design account from a private personal automation system, not a claim that this public demo runs a multi-model service or a recruitment-platform executor. The work combined workflow and validation design with AI-assisted implementation and execution-log analysis.

## Connecting handoff to execution

Messages reached three AI workers, but execution and revised-artifact handoffs could still be omitted. Incident and stall-detection code was insufficient without a continuous connection to actual execution observations.

A Python controller and shared SQLite store now connect authorized tasks, owners, execution turns, artifact hashes and versions. Delivery, claim, tool activity, review decisions and actual saving remain distinct states. Rework links a new version to the original task; stale results and duplicate requests are rejected while the failure history is retained.

The current authorized role chain is `draft → designated reviewer → input preparation → user review`. Code handles state observation, stall detection and missing-notification restoration. Instead of invoking two extra reviewers at every stage, it dispatches the designated worker. Handoff does not imply semantic approval or execution completion.

## Revalidation exposed unnecessary-call paths

Separate defects included reviews recursively becoming new work, ordinary tool activity being classified as work, and unscoped review requests consuming historical backlog. Code boundaries, rather than prompt warnings alone, enforce the following:

- Collection requires a result intent bound to the current authorized workflow, owner and execution turn.
- Review claims require an exact work ID and a valid current assignment; resumed claims and verdicts are rechecked.
- Role-chain plans do not create two additional peer-review rows.
- The 580 historical pending rows were preserved but cannot be consumed indiscriminately.

## Measurement and verification

| Measure | Observed value | Interpretation |
| --- | --- | --- |
| Scheduled-review sample | 31 turns, 2026-10-20 18:29 to 10-21 12:59 KST | Completed, heartbeat-marked turns matched from the 77 review-run records; not the entire population |
| Input tokens | 37,660,470 | Includes 36,545,024 cached input tokens and repeated context |
| Output tokens | 59,416 | Reasoning output is a subset, not an additional total |
| Rejection probe | Review-run count 77 → 77 | Zero additional runs for unscoped and historical-work requests |
| Regression suite | 94 local tests passed on 2026-10-23 | Normal handoff/rework and unauthorized-work rejection boundaries |

Usage was computed by differencing cumulative session counters immediately before each turn and at the last token event before completion, then summing the completed heartbeat sample matched to review-run records. Cached input is a subset of input. Raw logs and turn identifiers remain private; only aggregates are published.

Not every action in these turns was unnecessary. These numbers are therefore neither wasted tokens nor measured savings, and are not converted into money or account quota consumption. A comparable post-change token measurement and savings percentage remain unavailable. The demonstrated result is rejection of unnecessary work-generation and review-consumption paths.

## Verification limits

After collector replacement, its loaded code hash and status updates were observed. That observation is not an uptime guarantee. End-to-end browser repair, save, reread and re-review, plus restart recovery, require separate validation. The defensible description is a harness with stall detection, recovery assignment and versioned re-review—not fully autonomous self-healing. Final submission remains a user decision.

This repository contains no real sessions, application materials, operational logs or local paths. The private-runtime aggregates above are separate from public-demo test results.
