# GEPA foundation for Mac control

Jarvis now records each unified Mac-control run as a local trajectory and can use a
carefully selected subset to optimize `prompts/control_agent.txt` with GEPA. The live
control agent remains deterministic around safety, FIDES approval, verification, and
recovery; GEPA only proposes a new system prompt for review.

## Safety and privacy contract

- Every trajectory stays in the local `memory/jarvis.db` by default.
- Typed text and likely credential fields are redacted before receipts are persisted.
- A run is invisible to GEPA until it is explicitly approved into `train` or `val`.
- Evaluation asks the model which tool it *would* choose; it never dispatches a tool.
- GEPA reflection also goes through Jarvis's GPT-first model facade, retaining Claude
  as the automatic fallback without adding model-provider packages to the GEPA venv.
- Generated candidates go under ignored `artifacts/gepa/` and never replace the live
  prompt automatically.
- Optimization requires separate training and validation sets (minimum 3/2) and a
  hard metric-call budget.

## Commands

```bash
./scripts/setup_gepa.sh
.venv-gepa/bin/python evals/gepa_control.py status
.venv-gepa/bin/python evals/gepa_control.py recent
.venv-gepa/bin/python evals/gepa_control.py approve RUN_ID --split train
.venv-gepa/bin/python evals/gepa_control.py approve RUN_ID --split val
.venv-gepa/bin/python evals/gepa_control.py optimize --max-metric-calls 40
```

Before promotion, compare a candidate against the existing stable golden-set gate:

```bash
.venv/bin/python evals/run_evals.py --no-judge --no-langfuse
```

## Why this shape

GEPA samples trajectories, uses rich textual feedback for reflection, and preserves a
Pareto frontier of candidates. Its official guidance also recommends a held-out
validation set to avoid overfitting and a bounded metric budget. This implementation
uses the flexible `optimize_anything` API, cached evaluation, resumable run directories,
and Pareto candidate selection.

Primary references: [GEPA paper](https://arxiv.org/abs/2507.19457),
[official repository](https://github.com/gepa-ai/gepa), and
[official optimize-anything documentation](https://gepa-ai.github.io/gepa/api/optimize_anything/optimize_anything/).
