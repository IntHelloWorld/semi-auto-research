# Remote Execution (opt-in)

Use only when the user explicitly asks to host the repository or run experiments on a remote machine.

- **Repo on the remote host**: run `init_repo.py` there (artifacts on its data disk); all scripts work unchanged.
  Sync only Git-tracked content back; keep `artifacts/` remote.
- **Local repo, remote runner**: mirror `src/`, needed `third_party/` code, and the active `plan.md` to a remote
  workspace with the same layout. Store datasets and run outputs remotely under `<remote_artifacts>/plan_vY/<run_id>/`;
  pull back only metrics, frozen configs, `summary.log`, and figures, then `register_run.py` locally (note the remote
  path in `--notes`). Each machine sets `SEMI_AUTO_RESEARCH_ARTIFACTS_ROOT` for its own storage.

Rules:
- Launch long jobs detached (`tmux`, `nohup`, or `sbatch`), logging into the run's artifact directory; record the job id.
- Pin the environment (lockfile, `Dockerfile`, CUDA/compiler versions).
- Circuit breakers still apply: fetch pilot metrics as soon as they finish, register them, and cancel queued jobs
  if a rule fires.
- Prune superseded plans' artifacts on shared storage; never commit credentials.
