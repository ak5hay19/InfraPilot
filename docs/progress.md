# InfraPilot — Progress Tracker

Tick boxes as you go (`- [ ]` → `- [x]`). Each phase ends with a **Done when** block — only mark the phase complete when all of those are ticked.

## Status at a glance

| Phase | Name | Status | Started | Finished |
|---|---|---|---|---|
| 0 | Local tooling and AWS safety | ✅ Done | 2026-10-12 | 2026-10-12 |
| 1 | Terraform fundamentals | ✅ Done | 2026-10-18 | 2026-11-11 |
| 2 | Core generation loop (local model) | ✅ Done | 2026-11-11 | 2026-11-12 |
| 3 | Evaluation set and local baseline | ✅ Done | 2026-11-12 | 2026-12-10 |
| 4 | Static guardrails and retry loop | 🟨 In progress | 2026-12-10 | |
| 5 | Switch to Bedrock and compare models | ⬜ Not started | | |
| 6 | Deploy, verify, destroy | ⬜ Not started | | |
| 7 | Cleanup safety net | ⬜ Not started | | |
| 8 | Move it to the cloud | ⬜ Not started | | |
| 9 | Final evaluation and polish | ⬜ Not started | | |

Status key: ⬜ Not started · 🟨 In progress · ✅ Done

---

## Before every phase
- Write a 5–10 line design note for the phase (what you're building, how it connects)
- Give that note to Claude Code as context before asking for any code

## After every phase
- [ ] Whiteboard test (optional, before interviews or presentations): walk one request through what you built without looking at the code
- [x] Commit and push with a clear message (e.g. `phase-2: core generation loop`)
- [x] Update the status table above

---

## Phase 0 — Local tooling and AWS safety

### Local setup
- [x] Install Terraform
- [x] Install AWS CLI
- [x] Install Python 3.11+ and create a virtual environment
- [x] Install Docker
- [x] Install Git and create the GitHub repo
- [x] Add `.gitignore` (`.env`, `*.tfstate*`, `.terraform/`, `runs/`, `__pycache__/`)
- [x] Install Ollama
- [x] Pull a 7B coder model (newest Qwen coder or similar) — used `qwen3:8b` (Q4_K_M, 8.2B params) instead of a Qwen coder
- [x] Ask it one Terraform question from the terminal
- [x] Note model name and quantization in `config/backends.yaml`

### AWS account safety
- [x] Check Billing → Credits for Free Tier credits (note amount and expiry: none)
- [x] Enable MFA on the root user
- [x] Create AWS Budget with email alerts at $5, $10, $19.90
- [x] Create your own admin user / IAM Identity Center user — IAM user `bufo19` (Admin group), MFA enabled
- [x] Configure admin CLI profile — `default` profile, using `bufo19`'s access key
- [x] Create a **read-only** CLI profile for `terraform plan` — `infrapilot-readonly`, `ReadOnlyAccess` managed policy, verified `s3 mb` fails with AccessDenied
- [x] Choose one region for everything (region: ap-south-1)

### Done when
- [x] Python script sends a prompt to Ollama and prints the reply (`ollama_test.py`, later deleted in 7efaeca once `backends/ollama.py` replaced it)
- [x] `aws sts get-caller-identity` works with both profiles
- [x] Budget alerts exist

---

## Phase 1 — Terraform fundamentals    

### Console first (by hand)
- [x] Create an S3 bucket and explore its settings
- [x] Create an SQS queue and explore its settings
- [x] Create an IAM role and read its trust policy
- [x] Create a small Lambda that sends a message to the queue
- [x] Test the Lambda and see the message arrive
- [x] Delete everything you created

### Terraform, one resource at a time (in `learning/`)
- [x] Write the `provider "aws"` block with version pinning
- [x] S3 bucket → `init`, `plan`, `apply`, `destroy`
- [x] Add `variables.tf`
- [x] Add `outputs.tf`
- [x] Add the SQS queue
- [x] Reference one resource from another (learn references/dependencies)
- [x] Add IAM role + policy
- [x] Add the Lambda (zip packaging)
- [x] Add `default_tags` (`project = "infrapilot"`)

### Understanding state and plans
- [x] Open and read `terraform.tfstate`
- [x] State, and why losing it is bad: documented in docs/phase1_concepts.md and docs/session_log.md
- [x] Run `terraform plan -out=plan.tfplan`
- [x] Run `terraform show -json plan.tfplan` and skim the structure
- [x] Destroy and re-apply everything to prove it reproduces

### Bonus
- [x] Ask the local model to write the same Terraform and note its mistakes — superseded by the Phase 2 exploration (`notes/failures.md`)

### Done when
- [x] Provider, resource, variable, output, state, plan vs apply, what `destroy` uses state for: documented in docs/phase1_concepts.md and docs/session_log.md
- [x] One `apply` builds all four resources; one `destroy` removes them

---

## Phase 2 — Core generation loop (local model)

### Design (yourself)
- [x] Design the `ModelBackend` interface and `ModelResponse` fields
- [x] Decide the CLI shape (`infrapilot generate "..." --backend local`)
- [x] Decide the model output format (fenced blocks per file or short JSON)
- [x] Write the system prompt: output format, version pinning, one region, mandatory tags
- [x] Decide the run folder layout (`runs/<run_id>/`)

### Build (Claude Code types, you review)
- [x] `backends/base.py` — interface
- [x] `backends/ollama.py` — calls Ollama's local API, returns tokens + latency
- [x] `config/backends.yaml` loader with `--backend` switch
- [x] Output parser (reply → files) with a clear parse-failure error
- [x] Runner: write files to `runs/<run_id>/`
- [x] Runner: `terraform init`
- [x] Runner: `terraform validate` with captured output and exit code
- [x] Runner: `terraform plan -out` using the **read-only** profile
- [x] Run logger: save request, model reply, files, command outputs
- [x] `cli.py` wiring it all together

### Explore
- [x] Run 10+ different requests
- [x] Record common failure types in `notes/failures.md` (parse failures, hallucinated arguments, missing references, wrong syntax)

### Done when
- [x] One command takes a sentence and produces a folder with Terraform files and validate/plan results
- [x] Nothing outside `backends/` knows which model is running

---

## Phase 3 — Evaluation set and local baseline

- [x] Design note in session_log.md
- [x] Step 3.0: prompt fixes before the baseline (94f7c70)
- [x] meta.json records git_dirty

### Write the eval set (yourself)
- [x] 10 easy prompts (single services)
- [x] 12 medium prompts (a few connected services)
- [x] 8 hard prompts (networking, multi-service)
- [x] For each prompt: list expected resources
- [x] For each prompt: list behaviours that should be true (future probe targets)
- [x] For each prompt: plan_checks where the plan JSON can show the behaviour
- [x] Check every prompt only uses allowlisted, cheap resources (enforced by the loader against config/allowlist.yaml)

### Build the harness
- [x] `infrapilot eval --backend local` (code in `infrapilot/evaluation/`)
- [x] Record per prompt: parse success, validate pass, plan pass, attempts, tokens in/out, latency, cost, failure category
- [x] Save results to `eval/results/` with date, git commit, backend and model name
- [x] Refuse a dirty tree unless --allow-dirty
- [x] Compute static_correct per prompt (`infrapilot/evaluation/scoring.py`)
- [x] Summary script that prints pass rates per difficulty level

### Run it
- [x] Run the full eval on the local model
- [x] Run it a second time to check results are stable (low temperature)

### Done when
- [x] Local baseline recorded (both passes): plan-valid easy 3/10, 3/10 · medium 3/12, 2/12 · hard 2/8, 3/8 (all 8/30 = 27% both); static-correct 3/30 = 10% both (easy 3/10, medium 0/12, hard 0/8); category agreement 26/30 (87%)

---

## Phase 4 — Static guardrails and retry loop (local model)

- [x] Design note in session_log.md

### Security scan
- [x] Install Trivy (avoid 0.69.4-0.69.6, compromised in March 2026) — 0.69.3 installed
- [x] Wrapper that runs it and parses findings (`infrapilot/checks/scan.py`)
- [x] Decide which severities block a run (HIGH and CRITICAL, minus `ignore` in `config/scan_policy.yaml`; MEDIUM/LOW recorded). Ignore list is PROPOSED, pending your review

### Cost estimate
- [ ] Install Infracost and get the free API key
- [x] Wrapper that runs it on the plan and returns monthly cost (`infrapilot/checks/cost.py`; reports "skipped" until Infracost is installed and authenticated)

### Plan guard (you design the rules)
- [x] Write the resource-type allowlist (done in Phase 3, `config/allowlist.yaml`)
- [x] Parse `terraform show -json` output (`infrapilot/checks/guard.py`)
- [x] Rule: reject non-allowlisted resource types
- [x] Rule: reject estimated cost above the cap ($5) — enforced once Infracost gives an estimate
- [x] Rule: reject missing mandatory tags
- [x] Rule: reject public S3 buckets
- [x] Rule: reject `0.0.0.0/0` ingress on non-web ports

### Retry loop
- [x] Design error trimming (what gets sent back, max length): ≤ 8 problems, ≤ 2000 characters, detail ≤ 300
- [x] Feed request + previous code + trimmed errors back to the model
- [x] Stop after N attempts (N = 3); return best attempt + remaining errors
- [x] Treat parse failures as retryable
- [x] Log attempt count and which check failed each time

### Match review
- [x] Second model call comparing plan resources against the request
- [x] Flag missing or extra resources in the report

### Report
- [x] Per-run report: files, security findings, cost estimate, match review, attempts (`report.md` + `report.json`)

### Done when
- [ ] Eval re-run on local model with the retry loop
- [ ] Improvement recorded: plan-valid went from ___% → ___%

---

## Phase 5 — Switch to Bedrock and compare models

### Access and permissions
- [ ] Check which Bedrock models are available in your region
- [ ] Enable access to one cheap and one stronger model (if approval is needed)
- [ ] Write an IAM policy allowing `bedrock:InvokeModel` only for those model IDs
- [ ] Attach it to your dev profile and test one call from the CLI

### Build
- [ ] `backends/bedrock.py` behind the same interface
- [ ] Look up current pricing and set `cost_usd` calculation
- [ ] Confirm switching is just `--backend bedrock` with no other code changes

### Compare
- [ ] Full eval on the cheap Bedrock model
- [ ] Full eval on the stronger Bedrock model
- [ ] Check the Billing console to confirm actual spend matches your cost tracking

### Done when
- [ ] Comparison table filled in and saved:

| Backend | Plan-valid (no retry) | Plan-valid (with retry) | Avg attempts | Cost / prompt | Latency |
|---|---|---|---|---|---|
| Local 7B | | | | $0 | |
| Bedrock (cheap) | | | | | |
| Bedrock (strong) | | | | | |

- [ ] Documented in session_log.md: the quality vs cost vs latency trade-offs

### ✅ Checkpoint 1 — presentable project
- [ ] README draft with what works so far and the comparison table
- [ ] Optional: update resume with a first version of the bullets

---

## Phase 6 — Deploy, verify, destroy (from your laptop)

### Sandbox setup (by hand first, then Terraform in `infra/sandbox/`)
- [ ] Decide: same account with restrictions, or a separate sandbox account
- [ ] (If separate account) confirm it won't expire Free Tier credits
- [ ] Create `infrapilot-sandbox-deployer` role limited to allowlisted services
- [ ] Restrict the role to your one region
- [ ] Add a permissions boundary for any IAM roles it creates
- [ ] Codify the sandbox role in Terraform
- [ ] Mandatory tags on every generated resource: `project`, `run_id`, `expires_at`

### Apply and destroy
- [ ] Separate state file per run
- [ ] `terraform apply` wrapper using the sandbox role
- [ ] `terraform destroy` in a `finally` block
- [ ] Retry destroy on failure; log "NEEDS CLEANUP" with the run ID
- [ ] Test manually: deploy one simple request and destroy it

### Probe library (you design each one)
- [ ] `s3_not_public`
- [ ] `s3_versioning_on`
- [ ] `s3_encrypted`
- [ ] `sqs_send_receive`
- [ ] `sqs_has_dlq`
- [ ] `lambda_invokes`
- [ ] `dynamodb_put_get`
- [ ] `sg_no_open_ingress`
- [ ] `cloudwatch_alarm_exists`
- [ ] Model selects probes and supplies names from Terraform outputs
- [ ] Probe failures feed back into the retry loop

### Verification report
- [ ] Report shows which probes ran, passed and failed on real infra

### Evaluate
- [ ] Develop and debug using the local model
- [ ] Final deploy-and-verify eval run on Bedrock
- [ ] Tag search after every run: nothing left with `project=infrapilot`

### Done when
- [ ] Recorded: plan-valid ___% vs deploy-and-verify ___% (gap: ___ points)
- [ ] Zero leftover resources after the eval

---

## Phase 7 — Cleanup safety net

### Remote state
- [ ] Create the state S3 bucket with versioning (in Terraform)
- [ ] Store each run's state at `runs/<run_id>/terraform.tfstate`
- [ ] Confirm a different process can destroy a run from stored state

### Janitor
- [ ] Decide the TTL (___ minutes)
- [ ] Janitor Lambda: find runs past `expires_at`
- [ ] Janitor: destroy from stored state
- [ ] Janitor: fallback delete-by-tag if state is missing
- [ ] EventBridge schedule (every ___ minutes)
- [ ] Least-privilege IAM role for the janitor
- [ ] Janitor logs to CloudWatch

### Tag sweep
- [ ] Report listing `project=infrapilot` resources older than the TTL

### Done when
- [ ] Crash test: start a deploy, kill the process, janitor cleans it up within the TTL

### ✅ Checkpoint 2 — strong project
- [ ] README updated with deploy-and-verify results and the safety design

---

## Phase 8 — Move it to the cloud

### Design (yourself)
- [ ] Draw the architecture diagram
- [ ] Decide: task per job vs polling worker (why documented in session_log.md)
- [ ] Decide networking: public subnet + tight SG, or VPC endpoints (no NAT Gateway)

### Container
- [ ] `docker/runner.Dockerfile` with Python, Terraform, Checkov, Infracost
- [ ] Run the container locally (optionally pointed at Ollama)
- [ ] ECR repository in Terraform; push the image

### DynamoDB
- [ ] Runs table design (keys, fields)
- [ ] Table in Terraform

### SQS
- [ ] Queue + DLQ in Terraform
- [ ] Visibility timeout longer than the longest run (___ min)
- [ ] Max receive count set

### Fargate runner
- [ ] ECS cluster and task definition in Terraform
- [ ] Runner task IAM role: queue, DynamoDB, S3, specific Bedrock models, assume sandbox role — nothing else
- [ ] Idempotency check against DynamoDB before starting a run
- [ ] Runner writes reports to S3 and status to DynamoDB

### API
- [ ] Submit Lambda (`POST /runs`)
- [ ] Status Lambda (`GET /runs/{id}`)
- [ ] API Gateway in Terraform

### Observability
- [ ] Structured JSON logs
- [ ] Custom metrics: attempts, pass rate, cost per run
- [ ] CloudWatch alarm on DLQ messages

### Done when
- [ ] `curl` submits a request and later fetches a full verification report
- [ ] Platform `destroy` removes everything; `apply` brings it back
- [ ] Platform destroyed at the end of each working session

---

## Phase 9 — Final evaluation, polish, presentation

### Final results
- [ ] Full eval through the cloud pipeline
- [ ] `eval/RESULTS.md`: local vs Bedrock table
- [ ] `eval/RESULTS.md`: baseline → retry loop → deploy-and-verify per difficulty
- [ ] Cost per run and median time
- [ ] 3–5 interesting failure case write-ups

### README
- [ ] One-paragraph pitch
- [ ] Architecture diagram
- [ ] How to run (local mode and cloud mode)
- [ ] Results summary
- [ ] Cost notes and limitations

### Presentation
- [ ] 2–3 minute demo video
- [ ] Pin the repo on GitHub
- [ ] Resume bullets with your real numbers
- [ ] Remove the RAG chatbot from the resume
- [ ] Practise a 2-minute verbal explanation of the project for interviews

### Final cleanup
- [ ] Destroy the platform and sandbox resources
- [ ] Final tag search: nothing left running
- [ ] Check the Billing console one last time

### ✅ Checkpoint 3 — complete

---

## Results log

Fill in as you go so the final write-up is easy.

| Date | Phase | Backend / model | What changed | Plan-valid | Deploy-verified | Notes |
|---|---|---|---|---|---|---|
| 2026-11-12 | 2 | local qwen3:8b Q4_K_M | exploration, pre-Step-3.0 prompt | 4/13 | – | 1/13 correct; n=1 each, not a baseline |
| 2026-12-10 | 3 | local qwen3:8b Q4_K_M | baseline, 2 passes, commit 317cb46 | 8/30 (27%) both | – | static-correct 3/30 (10%); agreement 87%; 0 excluded |

## Spend log

| Date | What ran | Approx cost | Running total |
|---|---|---|---|
| | | | |
