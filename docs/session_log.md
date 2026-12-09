# InfraPilot — Session Log

Rough running log. One dated entry per session, newest last.

## 2026-10-12

### Setup done
- All tools installed:
  - Terraform 1.16.5
  - AWS CLI 2.37.12
  - Python 3.12.5
  - Docker 29.5.2
  - Git 2.51.0
  - Ollama 0.30.7

### Model decision
- qwen3:8b, Q4_K_M
- Runs 100% on GPU at 8192 context
- Called with `think=false`, `stream=false`, temperature 0.1

### AWS state
- Root: MFA on, no root access keys
- IAM user `bufo19` in Admin group, MFA on
- Read-only user `infrapilot-readonly`
- Region: ap-south-1
- No Free Tier credits
- Budget alerts at $5 / $10 / $19.90, no budget actions attached

### Observed model failures (seed for notes/failures.md)
- Puts an invalid `region` argument inside `aws_s3_bucket`
- Uses the deprecated inline `versioning` block alongside the separate versioning resource
- Hardcodes a region I never asked for
- Adds unrequested extras (logging, website, commented-out blocks)
- Adds chatty explanation text

### ollama_test.py output
- tokens in: 29
- tokens out: 374
- latency: 10.18s (first call, includes model load)

### Still to do
- Whiteboard test for Phase 0
- Turn on IAM billing access from root (optional)
- Zero-spend budget (optional)
- Start Phase 1 with a 5-10 line design note

### Next
- Phase 1, console first in Mumbai

## 2026-10-18 — Phase 1 start (console first)

### Design note
Phase 1 is a learning phase. I'm building four small resources in ap-south-1 by hand first (S3 bucket, SQS queue, IAM role for Lambda, a Python Lambda that sends a message to the queue), deleting them, then rebuilding the same stack in Terraform in `learning/`. Connections: the Lambda assumes the IAM role (trust policy), the role has an inline policy allowing only sqs:SendMessage on this one queue, and the Lambda gets the queue URL from an environment variable. Terraform tracks what it built in terraform.tfstate, and destroy uses that file to know what to delete. Success: one apply builds everything, one destroy removes it.

### Console: S3 bucket (done)
- Created `infrapilot-learn-93` in ap-south-1, general purpose, global namespace
- ARN format: `arn:aws:s3:::infrapilot-learn-93` (ARNs are how IAM policies point at resources)
- ACLs disabled (bucket owner enforced); access is controlled by policies only
- Block all public access: on (all four settings)
- Versioning: off by default, keeps old copies of overwritten/deleted objects when enabled. In Terraform this is a separate `aws_s3_bucket_versioning` resource, which is where qwen3 got it wrong earlier
- Default encryption: on by default (SSE-S3). KMS options exist but cost more and add key management
- Tag added: project=infrapilot (cleanup searches in Phases 6-7 depend on tags)
- Console region had been on Stockholm earlier; switched to Mumbai

### Console: SQS queue (done)
- Created `infrapilot-learn-queue`, Standard type, ap-south-1
- URL: https://sqs.ap-south-1.amazonaws.com/448049793333/infrapilot-learn-queue
- ARN: arn:aws:sqs:ap-south-1:448049793333:infrapilot-learn-queue
- Defaults kept: visibility timeout 30s (how long a received message stays hidden from other consumers), retention 4 days, delivery delay 0, receive wait time 0, max message size 1024 KiB
- Encryption: server-side on by default (SSE-SQS, AWS-managed key)
- Access policy: default resource-based policy allowing SQS:* to my own account (principal 448049793333) on this queue only. Within one account, access is allowed if either the resource policy or the IAM policy allows it; cross-account needs both
- DLQ and redrive allow policy left disabled (will build a DLQ in Terraform later)
- Tag: project=infrapilot
- ARN format: arn:aws:sqs:<region>:<account>:<name>. The URL is what the Lambda uses to send; the ARN is what the IAM policy points at
- Cost note: S3 and SQS charge for usage, not existence; delete everything at the end of the console exercise

### Console: IAM role (done)
- Created `infrapilot-learn-lambda-role`, trusted entity AWS service: Lambda
- ARN: arn:aws:iam::448049793333:role/infrapilot-learn-lambda-role
- Trust policy: allows Principal Service lambda.amazonaws.com to sts:AssumeRole. It answers "who may become this role"; only the Lambda service can
- Permissions: only AWSLambdaBasicExecutionRole (logs:CreateLogGroup/CreateLogStream/PutLogEvents), so the role cannot yet touch SQS
- Permissions boundary: not set (will use one in Phase 6 on the sandbox deployer)
- Tag: project=infrapilot

### Console: Lambda + IAM fix (done)
- Created `infrapilot-learn-fn` (Python, x86_64) using existing role infrapilot-learn-lambda-role (Custom execution role toggle)
- ARN: arn:aws:lambda:ap-south-1:448049793333:function:infrapilot-learn-fn
- Env var QUEUE_URL holds the queue URL; code reads it with os.environ and calls sqs.send_message
- Console defaulted to a Python 3.15 preview runtime; avoid preview runtimes, pin a stable one in Terraform
- First test FAILED on purpose: AccessDenied for sqs:SendMessage, "no identity-based policy allows the action". Caller shown as assumed-role/infrapilot-learn-lambda-role/infrapilot-learn-fn, i.e. trust policy worked (Lambda assumed the role via STS)
- Lesson: the queue's default resource policy names the account root, which only delegates to IAM; it does not grant the role access. The role needs its own identity policy. (Cross-account would need both sides.)
- Fix: inline policy `send-to-learn-queue` on the role: Allow sqs:SendMessage on only this queue's ARN (no wildcards)
- Retest passed, returned a message_id; message "hello from infrapilot-learn-fn" seen via SQS Send and receive messages -> Poll
- Note: Lambda auto-creates CloudWatch log group /aws/lambda/infrapilot-learn-fn; it survives function deletion and must be deleted manually

### Still to do in Phase 1
- Lambda, test the message, delete everything
- Terraform in learning/: provider, S3, variables/outputs, SQS, IAM, Lambda, default_tags
- Read terraform.tfstate, run plan -out and show -json, destroy and re-apply

## 2026-11-10 — Phase 1: Terraform S3, SQS, IAM and Lambda (steps 1-5)

### What I did
- Wrote `learning/main.tf` (terraform block, aws + random providers, provider with `default_tags`, random_id, S3 bucket, public access block) and `learning/variables.tf` (region, name_prefix)
- Ran init, plan, apply, destroy myself: 3 added, 3 destroyed, bucket seen in the console and then gone
- Added `learning/outputs.tf` (bucket_name, bucket_arn)
- Ran apply, `terraform output`, `terraform output -raw bucket_arn` and destroy with outputs.tf in place: 3 added, 3 destroyed, outputs printed after apply, bucket checked in the console
- Added `aws_sqs_queue.learn` (name from `var.name_prefix`, no random suffix, since SQS names only need to be unique per account and region); ran plan/apply/destroy, 4 added, 4 destroyed, queue seen in the console
- Added IAM: `aws_iam_role` (trust policy for lambda.amazonaws.com), AWSLambdaBasicExecutionRole attachment, inline `aws_iam_role_policy` allowing only `sqs:SendMessage` on the queue ARN; ran plan/apply/destroy, 7 added, 7 destroyed
- Added the Lambda (`archive_file` zip, python3.12, `QUEUE_URL` env var from the queue URL) plus outputs `queue_url` and `function_name`; apply built 8 resources, invoked it from the CLI, got a message_id, then destroyed all 8
- Concept notes written in docs/phase1_concepts.md
- Dropped the own-words requirement from the checklist; documentation lives in session_log.md and phase notes (deadlines tightened).

### What I learned
- Apply order followed dependencies: random_id, then the bucket, then the public access block. Destroy ran in reverse
- `(known after apply)` means AWS decides the value. The bucket name was unknown at plan time because it depends on random_id
- State holds attributes I never wrote (AES256 encryption, versioning false, a grant). These are AWS defaults read back
- `tags` vs `tags_all`: the provider's `default_tags` show up in `tags_all`, not in `tags`
- random_id is removed from state on destroy, so the next apply gets a new bucket name
- Outputs show up in the plan as "Changes to Outputs" with `(known after apply)`, print at the end of apply, and can be read again with `terraform output`. `-raw` prints the bare value, which is handy for scripts and the CLI
- Destroy also removes the outputs from state ("Changes to Outputs: - bucket_arn -> null")
- Second apply produced a different bucket name (`infrapilot-learn-04c4b592` vs `07a03593` the first time), confirming the random suffix is recreated after a destroy
- Typo `terraform destory` is harmless: Terraform says "no command named" and suggests the right one
- Independent resources are created in parallel: queue and bucket were created at the same time after random_id; only the access block waited for the bucket
- SQS is slow: 25s to create, 43s to destroy (S3 ~1s). A deleted queue's name can't be reused for 60 seconds
- Terraform's provider default for `max_message_size` is 262144 (256 KiB), while the console form showed 1024 KiB. Always read the plan instead of assuming Terraform copies console defaults
- Computed values (`sqs_managed_sse_enabled = true`, `kms_data_key_reuse_period_seconds = 300`) were "(known after apply)" in the plan and show real values in state/destroy
- A reference creates a dependency: the inline policy uses `aws_sqs_queue.learn.arn`, so it was created only after the queue existed; destroy ran in reverse
- The policy data source showed "will be read during apply" because it depends on a value not known at plan time (queue ARN); the trust-policy data source had no unknowns, so it was read at plan time
- The Terraform policies match the console ones I built by hand: same trust policy, same single-action SQS permission, no wildcards
- The Lambda was created last, after the inline policy; destroy ran in reverse
- `source_code_hash` comes from the zip; a changed handler.py changes the hash and triggers an update
- `default_tags` puts project=infrapilot into `tags_all` on every taggable resource (bucket, queue, role, function), so no per-resource tags are needed
- Lambda auto-creates its CloudWatch log group on first invoke; Terraform doesn't manage it, so destroy leaves it behind and I deleted it with `aws logs delete-log-group`. Cleanup in Phases 6-7 must cover log groups
- PowerShell treats `<...>` as a reserved operator, so placeholders from instructions must be replaced, not typed
- Saved plans: `terraform apply plan.tfplan` applies exactly what was reviewed, with no yes prompt. In PowerShell the flag must be quoted: `terraform plan "-out=plan.tfplan"`
- Plan JSON has 9 entries for 8 managed resources because the data source `data.aws_iam_policy_document.send_to_queue` shows up with action "read" (it depends on a value unknown until apply). A plan guard in Phase 4 must filter on `mode == "managed"` and ignore "read" actions
- `terraform state list` shows data sources as well as resources
- The SQS poll returned my message, so the Terraform-built role, policy, Lambda and queue work end to end

### Status
- Phase 1 closed. Optional: whiteboard test before interviews; qwen3 bonus at the start of Phase 2.

### Next
- Phase 2, starting with a 5-10 line design note on the ModelBackend interface.

## 2026-11-11 — Phase 2 start

### Housekeeping
- Phase 1 close-out commit moved backends.yaml to config/ and simplified doc rules; this step added pyproject.toml, moved ollama_test.py to scripts/ (temp 0.1), extended backends.yaml, fixed the §4 wording in phase1_concepts.md

### Design note
**Design note.** Phase 2 turns one English sentence into Terraform files plus `validate`/`plan` results, with nothing created in AWS and no cost. A `ModelBackend` interface (`generate(messages) -> ModelResponse` with text, tokens, latency, cost, model, backend and stop_reason) hides which model runs; `OllamaBackend` is the only one for now, and `config/backends.yaml` plus `--backend` picks it. The model returns only `main.tf` and `outputs.tf` as fenced blocks under `### <filename>` headers. The runner owns `providers.tf` and `variables.tf` (pinned versions, `var.region`, `default_tags`), so the model never writes provider blocks; if it does, that's logged as its own failure. Each run gets `runs/<YYYYMMDD-HHMMSS-xxxx>/`, with the Terraform files in `tf/`. Steps run in order and stop at the first failure: `init` → `validate -json` → `plan -out` → `show -json`. They use `AWS_PROFILE=infrapilot-readonly` set only in the subprocess, the committed lock file and a shared plugin cache. Every run saves its request, messages, raw reply, logs and a `meta.json` with a fixed failure category (`parse_error, truncated, provider_block_written, init_error, validate_error, plan_error, ok`). Done when `infrapilot generate "..." --backend local` produces that folder, and nothing outside `backends/` knows the model.

### Build
- backends/base.py: ModelBackend ABC, frozen ModelResponse (stop_reason normalized to stop/length/other, truncated property), BackendError for infra failures.
- backends/ollama.py: POST /api/chat (stream off), wall-clock latency, done_reason -> stop_reason, all HTTP/connection errors -> BackendError.
- backends/registry.py: get_backend(name) reads config/backends.yaml (path relative to the package), maps type -> class; --backend flag wired in the CLI step.
- generator/parser.py: strict '### <file>' + fenced block format, only main.tf/outputs.tf, parse_error vs provider_block_written, prose -> warning; pytest suite in tests/.
- generator/system_prompt.txt + prompts.py: runner owns provider/variables (var.region, var.name_prefix); providers limited to aws/random/archive (match the lock file); bucket_prefix for S3; inline archive_file for Lambda; SNS example (keep SNS-only prompts out of the eval set).
- runner/workspace.py + templates/: runs/<id>/tf/ gets model files + runner-owned providers.tf, variables.tf (name_prefix default infrapilot) and a copy of the learning/ lock file; never overwrites a run.
- First live run (prompt + parser): 'An S3 bucket with versioning enabled' parsed cleanly (no provider block, no region, no prose), but the model ignored bucket_prefix and used the inline versioning block. Validate should catch the latter (step 2.8).
- runner/terraform.py: init (-lockfile=readonly, shared plugin cache) and validate -json; logs per step in runs/<id>/; .terraform deleted after a run (Windows copies ~820 MB of providers per run, no symlinks).
- Finding: inline S3 versioning is only a deprecation WARNING in validate (valid=true).
- Finding: AWS provider v6 adds a `region` argument to every regional resource, so a hardcoded region inside a resource is VALID and passes validate/plan; Phase 4 plan guard must reject region != ap-south-1.
- runner/terraform.py: plan -out + show -json with AWS_PROFILE=infrapilot-readonly set only in the subprocess (static AWS_* keys stripped); plan.json saved per run; providers deleted after show.
- pipeline.py + cli.py: `infrapilot generate` runs model -> parse -> init -> validate -> plan, stops at the first failure, always writes runs/<id>/meta.json and deletes providers. Categories: ok, backend_error, truncated, parse_error, provider_block_written, init_error, validate_error, plan_error, internal_error. Decisions: backend_error/internal_error excluded from pass rates; validate warnings don't fail a run but are recorded (validate_clean).

## 2026-11-12 — Phase 2 closed

### Exploration
- 13 runs (`notes/failures.md`): 4 ok, 8 validate_error, 1 plan_error; 0 parse_error, truncated or provider_block_written. Only 3 ok runs were validate_clean, and only 1 of 13 (the log group) actually did what was asked.
- Top failure types: hallucinated argument/attribute (4: `fifo`, `enabled`, `output_base64` x2); undeclared reference (4); plan-valid but wrong behaviour (3: SQS DLQ not wired, S3 public access block with no flags, VPC subnet with no route table association).
- DynamoDB plan_error verdict: (b) model error, not AWS credentials. `all indexes must match a defined attribute. Unmatched indexes: ["id"]` (no `attribute` block); validate was clean, plan.log has no AccessDenied.
- Prompt problems found (fix before the Phase 3 baseline): the "never hardcode an ARN" rule conflicts with the AWSLambdaBasicExecutionRole hint (model invented `data.aws_partition` in 3 of 3 Lambda runs); no inline `archive_file` example; no VPC given for security groups.

### Environment
- Shell: was Windows PowerShell 5.1 (explains the quoting failures); switched to PowerShell 7.7 (pwsh) on 2026-11-12. Keep quoting "-out=plan.tfplan" and never type <placeholders>.

### Next
- Phase 3 design note (eval set + harness).

## 2026-11-12 — Phase 3 start: Step 3.0 prompt fixes (before baseline)
- ARN rule now only forbids ARNs of resources the model creates; managed-policy ARNs are fixed strings, exact AWSLambdaBasicExecutionRole ARN given (fixes invented data.aws_partition in 3/3 Lambda runs).
- Added EXAMPLE 2 (inline archive_file Lambda + role + logging attachment) and a "never write ${ in inline code" rule.
- Added "no data-source lookups of existing infra; create a VPC if one is needed".
- Deliberately NOT fixed (model mistakes, stay in the baseline): DLQ wiring, DynamoDB attribute block, fifo_queue, route table association, bucket_prefix ignored. Eval set must not reuse the two example requests (SNS topic; Lambda that logs events). New system_prompt_sha256 will differ from Phase 2 runs.

## 2026-11-13 — Phase 3 design note and decisions

### Design note
**Design note.** Phase 3 measures the pipeline as of Step 3.0, without changing it, so every later change can be compared against real numbers. `eval/prompts.yaml` holds 30 plain-English requests. Each states all its requirements and names no Terraform resources. 10 are easy (one service plus its own sub-resources), 12 medium (2–3 services wired together) and 8 hard (VPC networking, or 4+ services with IAM between them). None reuses the two system-prompt examples, and at most 4 repeat Phase 2 requests (`seen_in_phase2: true`). Every resource fits the draft allowlist: plan §8, VPC gateway endpoints only, and no interface endpoints, KMS keys, Secrets Manager, NAT or EC2. Each entry lists `expected_resources` (type → minimum count), `behaviours` (plain English, the future probe targets) and optional `plan_checks` (assertions on the plan JSON). `infrapilot eval --backend local` (code in `infrapilot/evaluation/`) calls `run_generate` with plan on for each prompt. It retries `backend_error`/`internal_error` once and then excludes them, and it refuses a dirty tree unless `--allow-dirty` is passed. Results go to `eval/results/<date>-<backend>-<sha>/`: `results.jsonl` has one row per prompt (category, parse/validate/plan pass, `validate_clean`, `static_correct`, `attempts=1`, tokens, latency, `cost=0`, `run_id`), and `summary.json` records commit, dirty flag, prompt sha, backend and model. Static-correct means plan-valid, every expected type present and every `plan_check` passing. Real behaviour has to wait for Phase 6 probes. Two passes at temperature 0.1 with no seed, reported as counts and percentages per difficulty for each pass, their mean, and how often a prompt got the same category in both. Done when that baseline is recorded for plan-valid and static-correct separately.

### Decisions
- 30 prompts: 10 easy / 12 medium / 8 hard.
- Difficulty definitions: easy = one service plus its own sub-resources; medium = 2–3 services wired together; hard = VPC networking, or 4+ services with IAM between them.
- Plain-English wording that states every requirement and names no Terraform resources.
- No SNS-only or log-each-event requests (they would match the two system-prompt examples). At most 4 Phase 2 requests, each marked `seen_in_phase2: true`.
- Prompt fields: `expected_resources` (type → minimum count), `behaviours` (plain English, future probe targets) and optional `plan_checks` (assertions on the plan JSON).
- "Static-correct" metric: plan-valid, every expected type present, every `plan_check` passing. It is not real behaviour; that waits for Phase 6 probes.
- `backend_error` and `internal_error` are retried once, then excluded from the rates.
- 2 passes, temperature 0.1, no seed. Report agreement: how often a prompt got the same category in both passes.
- A dirty git tree is refused unless `--allow-dirty` is passed.
- The harness is `infrapilot eval` in `infrapilot/evaluation/`; data lives in `eval/`; results are committed.
- Draft allowlist = plan §8, with VPC gateway endpoints only.
- Report counts and percentages, per difficulty.
- Measured: a real run takes 15–30 s, so a pass of 30 prompts is ~10–15 min.

### Corrections
- `ollama_test.py` was deleted in commit 7efaeca (replaced by the Ollama backend), not moved to `scripts/` as the 2026-11-11 entry says.
- Test count is 112 = 109 non-aws + 3 aws (69 after the git_dirty tests, plus 43 in `tests/test_eval_prompts.py`).

### Build
- `git_dirty` in `meta.json` (this step).

### Eval set v1 (Step 3.2)
- Added `eval/prompts.yaml` (30 prompts, 81 plan checks), `config/allowlist.yaml` and `docs/eval_set.md`. Decisions and the plan_checks spec live in docs/eval_set.md.
- E07 got a gsi_by_email check (gap found while building the loader).
- Decisions 13–16 from that doc:
  - 13: report counts and percentages ("easy 6/10 (60%)"), because n is small and a percentage alone overstates precision.
  - 14: every Lambda is Python, so prompts stay comparable and runtime choice isn't what we're testing.
  - 15: EventBridge (rules, targets, custom buses, Scheduler) is on the allowlist: free, common in real requests, and Phase 7's janitor uses it.
  - 16: the set is frozen once the baseline is recorded; changes go in as new ids or a `prompts_v2.yaml`, never edits.
- `eval/results/` is excluded from the dirty check (to do in the harness step).
- Loader: `infrapilot/evaluation/prompts.py` (frozen `PlanCheck` / `EvalPrompt`, `load_allowlist`, `load_prompts`, `validate_prompt_set`, `PromptSetError`). The real files load and pass the 10/12/8 set rules. No plan.json evaluation yet.

## 2026-12-09 — Step 3.3: plan-check scoring
- `infrapilot/evaluation/scoring.py`: `score_plan(prompt, plan)` counts managed resources against `expected_resources` and runs every `plan_check` (attrs, matches, references) over `plan.json`; `score_run_dir` reads `<run_dir>/plan.json`. Pure functions, never raise on malformed plans.
- Strict types: a bool expected needs an actual bool (1 ≠ True, 0 ≠ False); a number expected needs a non-bool int/float (`100 == 100.0` passes).
- References follow one data-source level; locals/vars are not followed (known false fail, docs/eval_set.md section 3).
- Tests: 77 new in `tests/test_eval_scoring.py`; total 189 = 186 non-aws + 3 aws.

## 2026-12-09 — Step 3.4: eval harness
- `infrapilot/evaluation/harness.py`: `run_eval(backend_name, prompts, results_root, allow_dirty, only, run_fn)` runs each prompt through `run_generate(..., do_plan=True)` in file order, retries `backend_error`/`internal_error` once and then excludes the row (a `run_fn` exception counts as `internal_error`). It appends one JSON line per prompt to `results.jsonl` (flushed per row) and writes `summary.json` at the end and on KeyboardInterrupt (`complete: false`, then re-raises). Fields are in the harness module and the tests. Extra keyword `prompts_path` (default `eval/prompts.yaml`) says which file `prompts_sha256` hashes.
- `infrapilot/evaluation/summary.py`: `load_results`, `format_summary` (per-difficulty table, counts and percentages, categories, excluded count) and `compare` (two runs side by side with the per-difficulty mean, category agreement, the prompts whose category changed, and a WARNING if the prompt set or system prompt differ or either run is partial or incomplete).
- CLI: `infrapilot eval --backend NAME [--allow-dirty] [--only E01,M03]` (exit 2 on refusal or bad input) and `infrapilot eval-summary DIR [DIR2]`. The empty-request check now applies to `generate` only.
- Dirty check: `_git_dirty` runs `git status --porcelain -- . ":(exclude)eval/results"`, so pass 2 isn't refused after pass 1 writes results (decision 11). This also changes the `git_dirty` value recorded in every `meta.json`.
- Results dir: `eval/results/<YYYYMMDD-HHMMSS>-<backend>-<short sha>[-dirty][-partial]`; `-partial` when `--only` is used. An existing dir is never overwritten (EvalRefused).
- Not run for real: `infrapilot eval` calls the model and terraform, so the baseline passes are still to do.
- Tests: 53 new in `tests/test_eval_harness.py` (fake `run_fn`, no terraform, no model, no AWS); the git-dirty test in `tests/test_pipeline.py` now checks the pathspec. Total 242 = 239 non-aws + 3 aws.

## 2026-12-10 — Phase 3 closed: local baseline

- Two full passes on a clean tree at 317cb46, qwen3:8b Q4_K_M, temp 0.1, no seed:
  eval/results/20261210-002731-local-317cb46 and 20261210-004008-local-317cb46.
- Plan-valid: easy 3/10 · 3/10, medium 3/12 · 2/12, hard 2/8 · 3/8; all 8/30 (27%) in both.
- Static-correct: 3/30 (10%) in both (E02, E06, E10); medium and hard 0.
- Category agreement 26/30 (87%); changed: M03, M09, H03, H08. 0 excluded. H08 truncated once at num_predict 3000.
- Checked for pipeline bugs before recording; none found. All "Invalid resource type" errors were invented
  types (aws_s3_bucket_cors, aws_events_rule, aws_cloudwatch_metric_filter, ...). Top errors: invented
  arguments/blocks (visibility_timeout, encryption, key_schema) and an undeclared data.aws_region (7x).
  Plan-valid but wrong: M07 alarm with no namespace/dimensions; H03 endpoint hardcodes us-west-2 and has
  no route tables, and the route tables have no routes; H04 routes use gateway_id, not the peering
  connection; M03 queue policy never names the bucket.
- For Phase 4: most errors name one wrong type/argument, so the retry loop has clear feedback to use.
  The plan guard must catch a hardcoded region inside values like service_name, not only the region argument.
- Smoke run: the first 2-prompt run hit backend_error twice (Ollama not started yet); its folder was deleted.

## 2026-12-10 — Phase 4: guardrails and retry loop

### Design note
Phase 4 adds checks after a successful `terraform plan` and a retry loop around the whole generate step, without touching the generation prompt (so the Phase 3 baseline stays comparable). One attempt is today's pipeline: model, parse, init, validate, plan. After the plan succeeds, three gates look at the result: a Trivy misconfiguration scan of `tf/` (HIGH/CRITICAL block, except IDs we deliberately ignore in `config/scan_policy.yaml`), Infracost on `plan.json` (cap $5/month, skipped if the tool is missing), and a plan guard written in Python over `plan.json` (allowlist, region, mandatory tags, public S3, open ingress, IAM wildcards, interface endpoints, DynamoDB billing mode, cost cap). Unknown-at-plan values are noted, never violations. A failed attempt is retried by sending `[system, request, previous raw reply, feedback]`; the feedback is built from the failure (parse message, `Error:` blocks from `plan.log`, validate diagnostics, guard/scan problems), is capped at 8 problems and 2000 characters, and only the latest attempt is kept so the 8k context holds. Up to 3 attempts in total; the best attempt (most gates passed, then fewest problems, then latest) is the run's result and is copied to the run's top level so scoring still works. After the last attempt, if the plan is ok, one extra model call with its own prompt reviews the planned resources against the request; it reports only and never retries. Every run gets `report.md`/`report.json`. The eval harness gets `--max-attempts` (default 1 = old behaviour) and records first-attempt and final numbers, so the retry gain is measured against the Phase 3 baseline.

### Decisions
- D1 Scanner: Trivy misconfig scan of `tf/`; block HIGH/CRITICAL except `config/scan_policy.yaml` ignores (each with a reason); MEDIUM/LOW recorded; Trivy missing = "skipped".
- D2 Cost: Infracost on `plan.json`, cap $5.00/month (`config/guard.yaml`); missing/unauthenticated = "skipped", not blocking.
- D3 Plan guard on managed resources: allowlist, region (ap-south-1 only, also inside strings), `project=infrapilot` tag, public S3, 0.0.0.0/0 ingress off 80/443, IAM `*`, non-Gateway endpoints, non-on-demand DynamoDB, cost cap; unknowns become notes.
- D4 Retry triggers: parse_error, provider_block_written, truncated, init/validate/plan errors, guard violations, blocking scan findings; not eval scoring, not the match review; backend/internal errors are not attempts.
- D5 `max_attempts` default 3 (total, including the first).
- D6 Feedback: `[system, user, assistant(previous), user(feedback)]`, latest attempt only, ≤8 problems, ≤2000 chars, fixed intro and closing line.
- D7 Best attempt: rank (gates passed, plan ok, validate ok, parsed), then fewer problems, then later attempt.
- D8 Match review: one extra call after the final attempt if plan ok, own prompt file, JSON only, report-only.
- D9 Report: `report.md` + `report.json` per run (attempt table, files, scan, guard, cost, review, totals).
- D10 Eval: `--max-attempts` (default 1; `-a<N>` suffix when N>1); rows and summary gain first/final and per-gate fields; old results dirs still load.
Scan ignore list approved: AWS-0132 (customer KMS key; KMS excluded on cost), AWS-0096 (SQS is encrypted by default since 2022), AWS-0104 (unrestricted egress is the AWS default; stacks need outbound to AWS APIs). AWS-0095 (unencrypted SNS) and all public-access checks stay blocking.

### Build
- M0: docs catch-up (progress.md Phase 3 closed, results row), design note and decisions D1-D10. Tests unchanged: 239 non-aws.
- M1: `infrapilot/checks/guard.py` (`check_plan`, `GuardConfig`, `load_guard_config`) + `config/guard.yaml`; also flags public ACLs (public-read etc.) as public_s3 (small addition). Tests: 37 new in `tests/test_guard.py`. Sanity run over the 16 ok baseline plans (2 passes): region 5 (all H03, us-west-2 inside subnet availability zones and the endpoint service_name), iam_wildcard 1 (M02 `Resource "*"`), every other rule 0; notes: 1 unknown bucket policy (M03).
- M2: `infrapilot/checks/scan.py` (`run_trivy`, `load_scan_policy`, `parse_trivy_json`) + `config/scan_policy.yaml` (`block_severities`, `ignore` with reasons). Trivy 0.69.3 is installed (safe: not 0.69.4-0.69.6); `trivy config --format json --quiet <tf>` works, and with `plan.tfplan` in tf/ it reports as a plan snapshot (file/line still point at main.tf). Tests: 14 new in `tests/test_scan.py` with recorded fixtures `tests/fixtures/trivy_*.json` (290 non-aws total). Scanned tf/ of all 16 baseline ok runs; HIGH/CRITICAL IDs found: AWS-0086/0087/0091/0093 (no S3 public access block; E10, M03), AWS-0095 (unencrypted SNS; M07), AWS-0096 (unencrypted SQS; E06, M02, M03, M07), AWS-0132 (S3 CMK; E02, E10, M03), AWS-0164 (subnet auto public IP; H01). Probed a synthetic stack for others: AWS-0104 (CRITICAL, open egress on a security group). PROPOSED ignore list: AWS-0132 only. NOT ignored on purpose: 0086/0087/0091/0093/0164 (public access), 0104 (open egress), 0095/0096 (the model can fix them for free: `sqs_managed_sse_enabled = true` clears 0096, verified; SNS needs `kms_master_key_id = "alias/aws/sns"`, the AWS-managed key, which has no charge).
- M3: `infrapilot/checks/cost.py` (`run_infracost`, `CostResult`); missing binary or 'no API key' output gives `skipped`. infracost is not installed here, so it was never run. Tests: 14 new in `tests/test_cost.py` (304 non-aws total).
- M4: `infrapilot/loop/feedback.py` (`build_feedback`, `attempt_problems`, `count_problems`, `parse_plan_errors`). Tests: 19 new in `tests/test_feedback.py` with fixtures `plan_error.log` and `validate_meta.json` from baseline runs (323 non-aws total expected).
- M5: attempts. `pipeline.py` keeps one attempt (`run_attempt`, `AttemptResult`) and now runs the gates after a successful plan (scan, cost, guard; provider copies are deleted right after `terraform show` and again in a finally); `run_generate(..., max_attempts=1, gates=True)` runs the loop. New categories `guard_blocked`, `scan_blocked` (guard wins when both apply; the feedback lists both). Loop is the package `infrapilot/loop/` (`loop.py` = loop + ranking, `feedback.py`), not a single `loop.py`, because the brief also asks for `loop/feedback.py`. Layout: `attempts/<n>/` (reply.md, tf/, logs, plan.json, scan.json, cost.json, guard.json, attempt.json); top level has request.txt, messages_<n>.json, meta.json and copies of the best attempt's reply.md, main.tf, outputs.tf, plan.json (so `score_run_dir` is unchanged). Top-level meta keeps the old fields from the best attempt, tokens/latency/cost are totals, plus attempts[], attempt_count, best_attempt, plan_ok, max_attempts, gates. CLI: `--max-attempts` (default 3), `--no-gates`. A backend_error on a LATER attempt ends the run as backend_error (the harness then retries/excludes it) rather than silently scoring a half-finished run. Tests updated for the new layout: `tests/test_pipeline.py` (check_early_failure and test_backend_is_called_with_built_messages: messages.json -> messages_1.json, reply.md also under attempts/1; test_valid_sns_reply_is_ok: tf/ -> attempts/1/tf and top-level main.tf copy; two .terraform path assertions) and `tests/test_eval_harness.py::test_generate_still_runs` (new kwargs). New: 22 tests in `tests/test_loop.py` (fake backend + fake terraform). 345 non-aws total.
- M6: `infrapilot/checks/review.py` (`review_plan`, `parse_review_reply`) + `infrapilot/generator/review_prompt.txt` (its sha256 is recorded as `review_prompt_sha256`). Runs once after the loop, on the best attempt, when its plan is ok (including guard/scan-blocked plans); stored in `meta["review"]`; bad JSON gives `status: error` with `review_error`; a backend error or exception in the review never fails the run. Note: because it is a model call, every eval run with a good plan now makes one more call, even with `--max-attempts 1`. Tests: 14 in `tests/test_review.py` + 4 in `tests/test_loop.py`; 363 non-aws total.
- M7: `infrapilot/report.py` (`build_report`, `render_markdown`, `write_report`) writes `report.md` + `report.json` at the end of every run (attempt table, best attempt's files, scan, guard, cost, review, totals); a report failure is recorded as `report_error` and never masks the run's result. `generate` prints `report:`, `attempts:`, `scan:`, `guard:`, `cost:`, `review:` after the old output. Shared test fakes moved to `tests/helpers_loop.py` + `tests/conftest.py`. Tests: 8 in `tests/test_report.py`; 371 non-aws total.
- M8: eval integration. `run_eval(..., max_attempts=1)` passes `max_attempts` to `run_fn`; results dir gets `-a<N>` when N>1 (after `-dirty`/`-partial`); CLI `infrapilot eval --max-attempts N` (default 1). Rows add `first_category`, `final_category`, `blocked_by` (list per attempt), `guard_ok`, `scan_ok` (None if scan skipped/errored), `cost_usd_month`, `review_missing`, `review_extra`; `attempts` is now real. Summary adds `max_attempts`, `mean_attempts` and per-difficulty `first_plan_ok` and `gates_ok` (`plan_ok` is the final plan-valid count). The category ladder now counts `guard_blocked`/`scan_blocked` as plan-valid (parse/validate/plan ok), so plan-valid keeps its Phase 3 meaning; `gates_ok` = final category ok; `static_correct` is still scored from the best attempt's plan.json even when a gate blocked it. `format_summary` shows 1st-attempt and final columns when max_attempts>1 and a gates-passed column whenever it exists; `compare` adds first-attempt and gates-passed blocks (n/a against old dirs). The two Phase 3 results dirs print exactly as before. Tests: 21 new/changed in `tests/test_eval_harness.py` (fake `run_fn` signature updated, ROW_FIELDS/SUMMARY_FIELDS/by_difficulty expectations extended). 384 non-aws total.
- M9: 4 real `generate` runs with the local model and read-only profile (1 of the 5 allowed left unused; none from the eval set; system prompt sha unchanged: ac1e8db2…). (1) SQS 2-min visibility/4-day retention: validate_error x3 (`retention_period` is not an argument; the feedback named it exactly, the model kept inventing names) = model limit. (2) public-read S3 bucket: guard_blocked, guard_blocked, then ok in attempt 3: attempts 1-2 had `acl=public-read` and no/partial public access block (guard public_s3 + Trivy AWS-0086/87/91/92/93); attempt 3 set all four block flags true, so the bucket is no longer public (the request was fixed to stop being public, not blocked). Its policy has a malformed `Principal = { "*" = "*" }`. (3) SSH from anywhere in a new VPC: validate_error x2 (invented `rule` block), then guard_blocked (open_ingress 22) plus Trivy AWS-0104 (open egress) and AWS-0107 (SSH/RDP from anywhere); final category guard_blocked (correct: the request itself is what the guard forbids). (4) Lambda triggered by SNS writing to DynamoDB: plan_error x3, the same DynamoDB error each time (`all attributes must be indexed. Unused attributes: ["id"]`; the baseline's known hash_key/key_schema confusion); feedback was exact (`main.tf:83 …`), the model did not fix it. Match review ran on runs 2 and 3 (0 missing, 0 extra both times), 'cost: skipped' everywhere (no infracost). Bug in our code found: Trivy titles can be a whole paragraph (AWS-0178 VPC flow logs), which bloated the report and feedback; titles are now cut at 100 characters, test added. Limitation found (not fixed, see Open questions): a bucket policy that references `aws_s3_bucket.x.arn` is unknown at plan time, so the guard cannot read it (run 2: 'bucket policy is unknown at plan time'). 385 non-aws tests.
- M10: `docs/progress.md` Phase 4 ticked for everything built (cap filled in as $5, N = 3); left unticked: Install Infracost, the eval re-run and the improvement line. `config/allowlist.yaml` header comment updated (no longer 'draft'). Final: 385 non-aws tests pass (388 collected, 3 aws not run; was 239 before Phase 4). New files: `infrapilot/checks/{guard,scan,cost,review}.py`, `infrapilot/loop/{loop,feedback}.py`, `infrapilot/report.py`, `infrapilot/generator/review_prompt.txt`, `config/{guard,scan_policy}.yaml`, tests `test_{guard,scan,cost,feedback,loop,report,review}.py`, `helpers_loop.py`, `conftest.py`, `tests/fixtures/*`. Changed: `pipeline.py`, `cli.py`, `evaluation/{harness,summary}.py`, `tests/test_pipeline.py`, `tests/test_eval_harness.py`, `config/allowlist.yaml`, docs.
- Next steps for you (I did not run any eval): review and commit; then, on the clean tree, `.venv\Scripts\infrapilot.exe eval --backend local --max-attempts 3` (30 prompts x up to 3 attempts + a review call, roughly 20-40 min; results go to `eval/results/<stamp>-local-<sha>-a3`), then `.venv\Scripts\infrapilot.exe eval-summary eval/results/20261210-002731-local-317cb46 eval/results/<new dir>` to compare against the baseline, and fill the Phase 4 Done-when line. For a like-for-like check of the unchanged single-attempt path, `infrapilot eval --backend local` (default `--max-attempts 1`) gives the baseline numbers again plus the gate fields. Optional: install Infracost, run `infracost auth login` yourself, and cost starts being enforced.

### Open questions
- Open questions (decided by me; change any you disagree with):
- Retry loop is the package `infrapilot/loop/` (`loop.py` + `feedback.py`), not a single `infrapilot/loop.py`; the brief named both.
- A backend_error on a LATER attempt ends the run as backend_error (attempts so far are kept in meta); the harness then retries the whole prompt once and excludes it if it fails again. The alternative (keep the best attempt so far) would understate the retry gain.
- Match review runs whenever the best attempt has a valid plan, also with `--max-attempts 1`, so an eval pass makes ~8 extra model calls. It never changes a category.
- `guard_blocked`/`scan_blocked` count as plan-valid in the eval ladder (plan succeeded), so plan-valid stays comparable with the baseline; `gates_ok` is the stricter number. `static_correct` is still scored from the best attempt's plan even if a gate blocked it.
- IAM wildcard rule follows the brief literally: exact `"*"` as Action or Resource in any statement (Deny too); `s3:*` style actions are not flagged. Also added (beyond the brief): public ACLs (`public-read`, `public-read-write`, `authenticated-read`) on aws_s3_bucket/aws_s3_bucket_acl count as public_s3.
- Guard blind spot: a bucket policy that references `aws_s3_bucket.x.arn` is unknown at plan time, so its Principal cannot be checked (noted, not a violation, as specified). In practice Trivy AWS-0086/87/91/93 and the public-access-block rule still catch a public bucket, but a malformed or public policy next to an all-true access block passes. A fix would need a text check of main.tf; your call.
- Scan policy: only AWS-0132 (S3 CMK) is ignored. Not ignored, so they will block until the model avoids them: AWS-0164 (subnet auto-assigns public IPs; may hit prompts that want a public subnet, e.g. H01), AWS-0104 (CRITICAL, security group with open egress; any SG with a default allow-all egress rule), AWS-0095/0096 (unencrypted SNS/SQS: free fixes exist, `sqs_managed_sse_enabled = true` and `kms_master_key_id = "alias/aws/sns"`, but the generation prompt cannot be changed in Phase 4, so expect scan_blocked on many queues/topics at first). If you want a gentler first eval, add those IDs to `ignore` with a reason.
- Infracost is not installed, so cost is always 'skipped' and the $5 cap rule is only unit-tested. Trivy 0.69.3 is installed (outside the compromised 0.69.4-0.69.6 range).
- Trivy scans tf/ after `terraform plan`, so it sees `plan.tfplan` and reports it as a plan snapshot; findings still point at main.tf lines. Findings are de-duplicated by (id, resource, file, line) and titles are cut at 100 characters.
- Region rule flags any other AWS region name anywhere in a planned value (also inside Lambda inline code or descriptions); `ap-south-1a` style zones are fine.
- The retry message includes the previous raw reply (up to 3000 tokens when truncated) next to a ~1000-token system prompt and a 3000-token output budget, about 7.4k of the 8k context in the worst case. If Ollama starts truncating silently on hard prompts, lower `num_predict` or trim the previous reply.
