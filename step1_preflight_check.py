"""
Step 1 preflight check for tg-notion-clipper rollout (pre-launch joint test, step 1 of 6).

Does three things, per TG-clipper-refactor-progress-and-next-steps.md:
1. git fetch + diff stat between origin/main and the candidate commit
   (0d2df8cd88366af9a4fd8a34c1c8d4bf5ea1b3a7, branch feat/evidence-video-archive)
2. Create a PR via gh cli from the candidate branch into main (if not already open)
3. Record the CURRENT production Cloud Run revision + Telegram webhook info,
   as a rollback reference, before anything is changed.

Secrets (.env) are read locally only to pass to gcloud/the bot's own getWebhookInfo
call; no secret value is ever printed.

Run with:  python step1_preflight_check.py
"""
import json
import subprocess
import sys
import shutil
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CANDIDATE_COMMIT = "0d2df8cd88366af9a4fd8a34c1c8d4bf5ea1b3a7"
CANDIDATE_BRANCH = "feat/evidence-video-archive"
SERVICE = "tg-notion-clipper"

results = {}


def run(cmd):
    """Run a command. On Windows, resolve .cmd/.bat shims (e.g. gcloud, gh)
    via shell=True so WinError 2 (file not found) doesn't occur even when
    the exe is on PATH but only as a .cmd wrapper."""
    try:
        use_shell = sys.platform == "win32"
        if use_shell:
            # Build a safely quoted command string for cmd.exe
            def q(arg):
                if " " in arg or "&" in arg:
                    return '"%s"' % arg
                return arg
            cmd_str = " ".join(q(a) for a in cmd)
            p = subprocess.run(cmd_str, cwd=BASE_DIR, capture_output=True, text=True,
                                timeout=120, shell=True)
        else:
            p = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, timeout=120)
        return p.returncode, p.stdout.strip(), p.stderr.strip()
    except Exception as e:
        return -1, "", str(e)


# ---- A. git fetch + diff ----
print("=== STEP A: git fetch & diff main vs candidate ===")
rc, out, err = run(["git", "fetch", "origin", "main", CANDIDATE_BRANCH])
print("git fetch:", "OK" if rc == 0 else f"FAILED ({err})")

rc, out, err = run(["git", "rev-parse", "origin/main"])
main_sha = out if rc == 0 else "UNKNOWN"
print("origin/main HEAD:", main_sha)

rc, out, err = run(["git", "diff", "--stat", f"origin/main...{CANDIDATE_COMMIT}"])
diff_stat = out if rc == 0 else f"ERROR: {err}"
print("diff --stat origin/main...candidate:")
print(diff_stat if diff_stat else "(no output)")
results["main_sha"] = main_sha
results["diff_stat"] = diff_stat

rc, out, err = run(["git", "diff", f"origin/main...{CANDIDATE_COMMIT}"])
if rc == 0:
    (BASE_DIR / "step1_candidate_vs_main.diff").write_text(out, encoding="utf-8")
    print("Full diff saved to step1_candidate_vs_main.diff (%d bytes)" % len(out))
else:
    print("Full diff failed:", err)

# ---- B. Create PR via gh cli ----
print("\n=== STEP B: create PR via gh cli ===")
rc, out, err = run(["gh", "--version"])
if rc != 0:
    print("gh CLI not available, skipping PR creation. Error:", err)
    results["pr_url"] = None
else:
    rc, out, err = run(["gh", "pr", "list", "--head", CANDIDATE_BRANCH, "--json", "url,number,state"])
    existing = []
    try:
        existing = json.loads(out) if out else []
    except Exception:
        pass
    if existing:
        print("PR already exists:", existing)
        results["pr_url"] = existing[0].get("url")
    else:
        rc, out, err = run([
            "gh", "pr", "create",
            "--base", "main",
            "--head", CANDIDATE_BRANCH,
            "--title", "feat: evidence video archive (candidate for pre-launch joint test)",
            "--body",
            "Candidate commit: " + CANDIDATE_COMMIT +
            "\n\nSee docs/VIDEO_ARCHIVE.md, docs/OPEN_SOURCE_CHOICES.md, "
            "docs/TELEGRAM_DELIVERY.md for scope.\n\n"
            "Opened for diff review ahead of pre-launch joint testing. "
            "Do not merge until the joint-test checklist passes.",
        ])
        if rc == 0:
            print("PR created:", out)
            results["pr_url"] = out.strip()
        else:
            print("PR creation failed:", err)
            results["pr_url"] = None

# ---- C. Record current production config (rollback reference) ----
print("\n=== STEP C: record current production config (for rollback) ===")
env_path = BASE_DIR / ".env"
cfg = {}
if env_path.exists():
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        cfg[k.strip()] = v.strip().strip('"').strip("'")

project = cfg.get("GCP_PROJECT_ID", "")
region = cfg.get("GCP_REGION", "us-central1")
print("GCP project:", project or "(not set in .env)")
print("GCP region:", region)

if project:
    rc, out, err = run([
        "gcloud", "run", "services", "describe", SERVICE,
        "--project", project, "--region", region,
        "--format=value(status.latestReadyRevisionName,status.url)",
    ])
    if rc == 0:
        print("Current production revision + URL:", out)
        results["prod_revision_info"] = out
    else:
        print("gcloud describe failed:", err)
        results["prod_revision_info"] = f"ERROR: {err}"
else:
    print("Skipping gcloud check: GCP_PROJECT_ID missing in .env")
    results["prod_revision_info"] = None

rc, out, err = run([sys.executable, "set_webhook.py", "--info"])
if rc == 0:
    print("Current webhook info (production bot, no secrets):")
    print(out)
    results["webhook_info"] = out
else:
    print("set_webhook.py --info failed:", err)
    results["webhook_info"] = f"ERROR: {err}"

# ---- Write summary file ----
summary_path = BASE_DIR / "step1_preflight_result.md"
summary = """# Step 1 Preflight Result

## A. Diff vs main
- origin/main HEAD: `{main_sha}`
- Candidate commit: `{commit}` (branch `{branch}`)
- diff --stat:
```
{diff_stat}
```
Full diff file: step1_candidate_vs_main.diff

## B. Pull Request
- PR URL: {pr_url}

## C. Production rollback reference (recorded BEFORE any change)
- GCP project: {project}
- GCP region: {region}
- Current Cloud Run revision + URL: {prod_revision_info}
- Current Telegram webhook info:
```
{webhook_info}
```
""".format(
    main_sha=results.get("main_sha"),
    commit=CANDIDATE_COMMIT,
    branch=CANDIDATE_BRANCH,
    diff_stat=results.get("diff_stat"),
    pr_url=results.get("pr_url") or "(not created - see console output for reason)",
    project=project or "(unknown)",
    region=region,
    prod_revision_info=results.get("prod_revision_info"),
    webhook_info=results.get("webhook_info"),
)
summary_path.write_text(summary, encoding="utf-8")
print("\nSummary written to:", summary_path)
