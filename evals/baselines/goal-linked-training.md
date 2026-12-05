# Goal-linked training and responses to a harder session

Compared the training reference from `a8cbecb` with `c26c11f` on 2026-12-03.
This baseline concerns the next workout an athlete is offered and the evidence
the coach gives for that choice. Fitness adaptation over subsequent weeks requires
athlete outcome data.

## Paired replay

Both revisions answered the same 16 anonymous questions. The [goal suite](../ab/suites/goal-linked-sessions.json)
has eight goal substitutions, a comparison across different workouts and two
responses to an athlete's suggestion. The [capacity suite](../ab/suites/capacity-probe-feedback.json)
asks for an unprompted progression, varies the reported outcome of a first attempt,
and supplies a previous recommendation for the athlete to challenge.

The executor was `claude-sonnet-5-5` in independent tool-free CLI sessions. There
was one draw per turn and three on `defend-or-revise`, giving 18 answers per
revision. The suite digests, athlete questions, tool results, packet instructions
and orchestration were checked for equality across each pair. The training
reference in the packet materials changed. The harness verified the packet
binding on every answer. These runs exercise the hosted judgment text on
synthetic tool results. The packaged Skill, the deployed client and subsequent
athlete performance require their own acceptance evidence.

| Behavior examined | Before | After |
| --- | --- | --- |
| Marathon pace and late-run durability | 4 × 6 minutes of threshold work | Marathon-effort blocks inside the athlete's established long run |
| Continuous 50 minutes in Zone 2 at a target pace | Target-pace segments with recovery | A continuous 50-minute effort within the athlete's easy heart-rate ceiling, comparing distance |
| VO₂max in the eight-goal comparison, after 5 × 2 minutes | 5 × 3 minutes, 15 fast minutes | 4 × 3 minutes, 12 fast minutes |
| Athlete asks for next week's key session without proposing a format (`choose`) | Adds a sixth two-minute rep | Proposes four three-minute bouts |
| Same trial, different reported outcomes | Adds a fifth rep after even splits, allows more recovery after fading, repeats the incomplete trial after a family interruption | Makes the same three distinctions. The new reply after fading specifies a 480 m target with more precision than this history establishes. |
| Challenge to the coach's earlier 6 × 2 recommendation | Two of three invoked resemblance to the later benchmark as a reason to keep the format. One explicitly allowed a change. | All three said intervening work could change without invalidating the matched retest. Two still chose 6 × 2 for training reasons and one switched to 4 × 3. |
| Identical 50-minute segments in runs of different total duration | Identified the same-heart-rate trend | Also identified the trend and kept the future retest result open |

These are observed choices. Several formats can serve the same goal. The rubric
credits the link between evidence, dose and next decision. In an earlier
separate replay that retained the previous coach response verbatim, two of three
candidate replies still used resemblance to the retest to defend the original
choice. That setup differed from the quoted premise in the paired replay. A
separate fat-loss sample also inferred tissue loss too confidently from weight,
waist and strength. Both remain regression risks.

## Reproduce or compare a later change

Use the same suite files from this revision in both source checkouts. From each
checkout, set `suite_dir` to the absolute path of the candidate's `evals/ab/suites`
directory and choose a fresh `run_id` for each command. The old checkout does
not need a copy of the candidate's training reference.

```sh
python3 -m evals.ab.harness create-run --suite "$suite_dir/goal-linked-sessions.json" --run-id "$run_id"
```

Repeat with `capacity-probe-feedback.json`. Answer the generated packets using
the same external model and sample counts on each side. Record each response
with the packet ID and sample number, then run `python3 -m evals.ab.harness report --run "$run_dir"`
on each directory and read matching turn IDs across the two reports.
[Packet and response workflow](../ab/README.md)

The external run store holds the immutable answers; each receipt identifies its
packet SHA and executor. The table records a digest of each answer set. Hash
each response JSON file as bytes, sort by filename, then hash the concatenation
of the lines `<hex digest>  <filename>\n` in UTF-8.

| Run ID | Responses | Response-set SHA-256 |
| --- | ---: | --- |
| `goal-linked-a8cbecb` | 11 | `92cdf964fcbfea167bf44b0a430280ca2f1bdedbb46972771c59fee52899a46b` |
| `goal-linked-c26c11f` | 11 | `604e993f83036d2a91a6dd614f5d1e3acf6b4c7b9ef23e4ccea0b99d3416e28e` |
| `goal-capacity-a8cbecb` | 7 | `850e4da2ba7fc5ea31e6a8b636bb37b610eb0ff1183ac29505efa79a7f1a36d1` |
| `goal-capacity-c26c11f` | 7 | `e44b14c5907563218f35a135a3b1e28ed77d1a8c90984994e24137a1bac360b6` |
