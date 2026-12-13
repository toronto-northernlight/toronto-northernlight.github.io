"""Weekly autopilot for the Northern Light "Recent papers" list (stage 1 + stage 2 + push).

Runs from launchd every Monday 07:30 Toronto time:
  1. Run stage 1 (`weekly_check.py --no-email`) to find new candidates and audit items.
  2. If there are actionable items (new candidates, carried-over items, or actionable audit findings),
     invoke headless Antigravity CLI (`agy`, default `gemini-4-neon-high`) to verify primary sources,
     run adversarial verification, draft/apply cards and figures, and record exclusions.
  3. Mechanically validate `git status`, `news.json`, figures, and `npx astro build`.
  4. Commit on `nli-site`, push `nli nli-site:main`, poll GitHub Actions deploy status, record
     `judge <id> include` in `state.json`, and e-mail a post-action report to Seiji.

Rollback:
  Set `AURORA_NEWS_LLM_BACKEND=claude` to use `claude --print` instead of `agy`.
"""

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import weekly_check as wc  # noqa: E402

HOME = Path.home()
DEFAULT_REPO = HOME / "Library/CloudStorage/Dropbox/_claude_code/aurora_institute_website"
DEFAULT_STATE = HOME / ".local/share/aurora_news/state.json"
SKILL_PATH = HOME / ".agents/skills/aurora-news/SKILL.md"
GH_REPO = "toronto-northernlight/toronto-northernlight.github.io"
EXPECTED_BRANCH = "nli-site"
PUSH_REMOTE = "nli"
PUSH_REFSPEC = "nli-site:main"
ALLOWED_PREFIXES = ("site/src/data/news.json", "site/src/data/team.json", "site/public/news/")


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] [autopilot] {msg}", flush=True)


def _backend() -> str:
    b = os.environ.get("AURORA_NEWS_LLM_BACKEND", "agy").strip().lower()
    return b if b in ("agy", "claude") else "agy"


def _locate_bin(name: str, extra: list[str]) -> str:
    for p in extra:
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    found = shutil.which(name)
    if found:
        return found
    raise FileNotFoundError(f"{name} binary not found")


def _child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    env.setdefault("LANG", "en_US.UTF-8")
    env.setdefault("LC_ALL", "en_US.UTF-8")
    env.setdefault("TZ", "America/Toronto")
    extra_bins = [
        str(HOME / ".local/bin"),
        str(HOME / ".nvm/versions/node/v24.14.1/bin"),
        "/opt/miniconda3/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    cur = [p for p in (env.get("PATH") or "").split(":") if p]
    merged: list[str] = []
    for p in extra_bins + cur:
        if p and p not in merged:
            merged.append(p)
    env["PATH"] = ":".join(merged)
    return env


def _clean_agy_conversation(agy_bin: str, conv_id: str | None, cwd: Path, env: dict[str, str]) -> None:
    if not conv_id:
        return
    try:
        subprocess.run(
            [agy_bin, "conversations", "clean", "--yes", str(conv_id)],
            capture_output=True,
            text=True,
            timeout=20,
            cwd=str(cwd),
            env=env,
        )
    except Exception:
        pass


def has_actionable_items(cand: dict) -> tuple[bool, dict]:
    """Return (should_run_stage2, counts_dict)."""
    new_m = cand.get("new_member_papers") or []
    surv = cand.get("survey_papers") or []
    carr = cand.get("carried_over") or []
    audit = cand.get("audit") or []
    actionable_audit = [
        f for f in audit
        if f.get("kind") != "not_member" or f.get("new")
    ]
    counts = {
        "new": len(new_m),
        "survey": len(surv),
        "carried": len(carr),
        "audit_total": len(audit),
        "audit_actionable": len(actionable_audit),
        "errors": len(cand.get("errors") or []),
    }
    return bool(new_m or surv or carr or actionable_audit), counts


def build_prompt(
    *,
    repo: Path,
    state_path: Path,
    cand_path: Path,
    work_dir: Path,
    result_path: Path,
    today_str: str,
) -> str:
    apply_script = HERE / "apply_cards.py"
    state_tool = HERE / "state_tool.py"
    return f"""You are running the scheduled Aurora / Northern Light Initiative "Recent papers" update for {today_str}.

Read and follow the skill instructions at:
  {SKILL_PATH}

Key paths for this run:
- Repository root: {repo} (current branch MUST remain `{EXPECTED_BRANCH}`)
- Candidates JSON: {cand_path}
- State JSON: {state_path}
- Work directory for PDFs, crops, and proposed_cards.json: {work_dir}
- Required output summary JSON (MUST write at the end): {result_path}
- Helpers:
  - `/opt/miniconda3/bin/python3 {apply_script} <proposed_cards.json> --repo {repo}`
  - `/opt/miniconda3/bin/python3 {state_tool} --state {state_path} ...`

CRITICAL EXECUTION RULES FOR THIS AUTOPILOT RUN:
1. Verify EVERY candidate in `new_member_papers`, `survey_papers`, and `carried_over` from primary sources (arXiv abs page for exact author order and v1 date, arXiv PDF page 1 for affiliation / ORCID / email verification, Crossref for published venue).
   - Never judge identity by name alone; check affiliation/ORCID/email carefully (especially common surnames and initial-only matches).
   - Remember the graduate student / visitor rule: first author ONLY AND at least one supervisor from `site/src/data/team.json` must appear on the author list.
   - Remember survey rule: title starts with `VENUS:` / `MINERVA:` or main JWST dataset is that survey (author position unrestricted, `person` = survey lead `Seiji Fujimoto` or `Adam Muzzin`, set `"survey": "VENUS"` or `"MINERVA"`). If a paper uses VENUS/MINERVA only as one of many auxiliary datasets, treat it as borderline -> put it in `deferred` (do NOT include or exclude).
   - Best-practices / community / non-science-result papers (e.g., review/editorial/community guidelines without new research results) are excluded even if authorship matches.
   - Respect arXiv rate limits: wait 4-5 seconds between arXiv API/page requests, and download PDFs into per-paper subdirectories `{work_dir}/<arxiv_id>/` so parallel work never overwrites shared files.
   - If you use subagents (`invoke_subagent`) to parallelize verification or adversarial review, keep batches modest (3-5 at a time) so arXiv does not return HTTP 429.
2. For every candidate you decide to INCLUDE, perform an independent adversarial double-check of author position, member identity, survey status, venue, and v1 date before finalizing.
3. For every included card:
   - Title: sentence case matching the arXiv title (keep proper nouns, acronyms, `VENUS:`, `MINERVA:`, convert LaTeX to Unicode).
   - Blurb: 1 sentence, 20-40 words, strictly grounded in abstract facts/numbers, preserve hedges (`suggests`, `candidate`, `interpreted as`). NO em-dash (`—`), NO colon (`:`), NO semicolon (`;`), NO `~` (use `about` or `≈`), do NOT start with `"This paper"` or `"We"`, avoid AI-tell words (`showcase`, `pivotal`, `crucial`, `leverage`, `unveil`, `shed light`, `landscape`, `groundbreaking`, `first-ever`, `novel`, `delve`, `highlight`, `underscore`).
   - Figure: download PDF with `curl -sL`, extract a clean representative figure (typically Fig 1, or another from Figs 1-4 if Fig 1 is a table/flowchart) at 200 dpi via PyMuPDF (`fitz`), crop tightly WITHOUT caption/body text/headers while keeping axes/colorbars (if tall vertical figure, crop upper representative panel for the 370x148 landscape card strip), save as RGB JPEG (width <= 1000 px, quality 88) named `<surname>-<shortword>.jpg` inside `{work_dir}`, and ALWAYS inspect the saved JPEG with `read_file` to verify there is no text/caption bleed or cut-off labels.
4. Handle `audit` items in `{cand_path}`:
   - `[venue]`: verify against Crossref/arXiv and include in `proposed_cards.json` `"fixes"` (use standard abbreviations: `ApJ`, `ApJL`, `ApJS`, `AJ`, `A&A`, `MNRAS`, `Nature`, `Nat. Astron.`, `JCAP`, `OJAp`, `PASP`, `Proc. SPIE`).
   - `[title]`: fix if card title mismatches arXiv.
   - `[orcid]`: verify via ORCID/Crossref and fix via `"orcid_fixes"` if wrong.
   - `2603.11171` (`[not_member]`): Seiji has not decided on this legacy exception. Do NOT delete or modify it and do NOT `ack` it; list it in `deferred`.
   - For other audit findings that are verified non-issues, `ack` them via `state_tool.py --state {state_path} ack ...`.
5. Apply changes:
   - Write `{work_dir}/proposed_cards.json` and run `/opt/miniconda3/bin/python3 {apply_script} {work_dir}/proposed_cards.json --repo {repo}` (only if `new`, `fixes`, or `orcid_fixes` is non-empty).
   - For every definitively excluded paper, run `/opt/miniconda3/bin/python3 {state_tool} --state {state_path} judge <arxiv_id> exclude "<concise English/Japanese reason>"`.
   - Do NOT run `judge <id> include` yourself — the parent script records `include` only after `git push` succeeds.
   - Run `cd {repo}/site && npx astro build` to verify your changes build cleanly before finishing.
6. STRICT PROHIBITIONS:
   - Do NOT run `git add`, `git commit`, or `git push`.
   - Do NOT send any e-mail.
   - Do NOT edit files outside `site/src/data/news.json`, `site/src/data/team.json`, `site/public/news/`, `{work_dir}`, and `{state_path}`.
7. Finally, write `{result_path}` as valid JSON with this exact schema:
{{
  "added": [
    {{
      "arxiv": "2612.02562",
      "title": "...",
      "person": "Seiji Fujimoto",
      "date": "2026-12",
      "venue": "",
      "survey": "VENUS",
      "figure": "/news/...",
      "blurb": "...",
      "reason": "verification summary (author pos, affiliation/ORCID)"
    }}
  ],
  "fixed": [
    {{
      "arxiv": "2606.14671",
      "changes": {{"venue": "MNRAS"}},
      "reason": "Crossref 10.1093/mnras/stag2176"
    }}
  ],
  "orcid_fixes": [
    {{"member": "...", "orcid": "...", "reason": "..."}}
  ],
  "excluded": [
    {{
      "arxiv": "2611.09826",
      "title": "...",
      "reason": "different researcher (math PDE, not NL member)"
    }}
  ],
  "deferred": [
    {{
      "arxiv": "2603.11171",
      "title": "...",
      "reason": "pending Seiji decision"
    }}
  ],
  "notes": ["any important observations or edge cases"]
}}
"""


def run_agent(prompt: str, *, repo: Path, model: str, timeout: int, log_path: Path) -> str:
    env = _child_env()
    backend = _backend()
    if backend == "claude":
        claude_bin = _locate_bin(
            "claude",
            [str(HOME / ".local/bin/claude"), "/usr/local/bin/claude", "/opt/homebrew/bin/claude"],
        )
        cmd = [
            claude_bin,
            "--print",
            "--dangerously-skip-permissions",
            "--permission-mode", "bypassPermissions",
            "--model", os.environ.get("AURORA_NEWS_CLAUDE_MODEL", "opus"),
            "-p", prompt,
        ]
        log(f"invoking claude fallback (timeout={timeout}s)")
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 30, cwd=str(repo), env=env)
        log_path.write_text((proc.stdout or "") + "\n--- STDERR ---\n" + (proc.stderr or ""))
        if proc.returncode != 0:
            raise RuntimeError(f"claude exited {proc.returncode}: {(proc.stderr or proc.stdout or '')[-400:]}")
        return proc.stdout or ""

    agy_bin = _locate_bin(
        "agy",
        [os.environ.get("AURORA_NEWS_AGY_BIN", ""), str(HOME / ".local/bin/agy"), "/usr/local/bin/agy", "/opt/homebrew/bin/agy"],
    )
    settings = json.dumps({"useG1Credits": False, "allowNonWorkspaceAccess": True}, separators=(",", ":"))
    cmd = [
        agy_bin,
        "--model", model,
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--output-format", "stream-json",
        "--print-timeout", f"{max(60, int(timeout))}s",
        "--settings", settings,
        "-p", prompt,
    ]
    log(f"invoking agy model={model} timeout={timeout}s cwd={repo}")
    conv_id: str | None = None
    chunks: list[str] = []
    status = ""
    res_err = ""
    res_text = ""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 60, cwd=str(repo), env=env)
        log_path.write_text((proc.stdout or "") + "\n--- STDERR ---\n" + (proc.stderr or ""))
        for ln in (proc.stdout or "").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                ev = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not conv_id:
                conv_id = (
                    ev.get("conversation_id")
                    or (ev.get("step_update") or {}).get("conversation_id")
                    or (ev.get("result") or {}).get("conversation_id")
                )
            if ev.get("event") == "step_update":
                su = ev.get("step_update") or {}
                if su.get("step_type") == "agent_response" and su.get("text_delta"):
                    chunks.append(su["text_delta"])
            elif ev.get("event") == "result":
                r = ev.get("result") or {}
                status = str(r.get("status") or "")
                res_err = str(r.get("error") or "")
                res_text = str(r.get("response") or "")
        out = (res_text or "".join(chunks)).strip()
        if proc.returncode != 0 or status != "SUCCESS":
            err = res_err or (proc.stderr or "").strip()[-400:] or (proc.stdout or "").strip()[-400:]
            raise RuntimeError(f"agy failed (rc={proc.returncode}, status={status or '?'}): {err}")
        log(f"agy finished successfully (conv={conv_id or '-'})")
        return out
    finally:
        _clean_agy_conversation(agy_bin, conv_id, repo, env)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
        env=_child_env(),
    )


def _parse_porcelain_paths(status_out: str) -> list[str]:
    paths: list[str] = []
    for raw in status_out.splitlines():
        if not raw.strip():
            continue
        p = raw[3:].strip()
        if " -> " in p:
            p = p.split(" -> ", 1)[1].strip()
        if p.startswith('"') and p.endswith('"'):
            p = p[1:-1]
        paths.append(p)
    return paths


def validate_repo_changes(repo: Path, result: dict) -> list[str]:
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != EXPECTED_BRANCH:
        raise RuntimeError(f"unexpected branch {branch!r} (expected {EXPECTED_BRANCH!r})")

    changed = _parse_porcelain_paths(_git(repo, "status", "--porcelain").stdout)
    disallowed = [p for p in changed if not any(p == pref or (pref.endswith("/") and p.startswith(pref)) for pref in ALLOWED_PREFIXES)]
    if disallowed:
        raise RuntimeError(f"disallowed modified paths: {disallowed}")

    news_path = repo / "site/src/data/news.json"
    news = json.loads(news_path.read_text(encoding="utf-8"))
    items = news.get("items") or []
    listed_ids = set()
    missing_figs = []
    for it in items:
        m = re.search(r"arXiv:([0-9]{4}\.[0-9]{4,5})", it.get("url", ""))
        if m:
            listed_ids.add(m.group(1))
        fig = it.get("figure")
        if fig:
            fig_path = repo / "site/public" / fig.lstrip("/")
            if not fig_path.is_file():
                missing_figs.append(str(fig))
    if missing_figs:
        raise RuntimeError(f"missing figure files referenced in news.json: {missing_figs[:10]}")

    added_ids = [str(a.get("arxiv", "")).strip() for a in (result.get("added") or [])]
    missing_in_news = [aid for aid in added_ids if aid and aid not in listed_ids]
    if missing_in_news:
        raise RuntimeError(f"added papers missing from news.json: {missing_in_news}")

    # Validate team.json parses cleanly
    json.loads((repo / "site/src/data/team.json").read_text(encoding="utf-8"))

    if changed:
        log("running npx astro build ...")
        b = subprocess.run(
            ["npx", "astro", "build"],
            cwd=str(repo / "site"),
            capture_output=True,
            text=True,
            timeout=300,
            env=_child_env(),
        )
        if b.returncode != 0:
            raise RuntimeError(f"npx astro build failed (rc={b.returncode}):\n{(b.stderr or b.stdout)[-1200:]}")
        log("npx astro build succeeded")
    return changed


def commit_and_push(repo: Path, changed: list[str], result: dict, today_str: str) -> tuple[str, str]:
    add_targets = [p for p in ("site/src/data/news.json", "site/src/data/team.json", "site/public/news") if any(c == p or c.startswith(p + "/") for c in changed)]
    if not add_targets:
        return "", "no_changes"
    _git(repo, "add", "--", *add_targets)
    n_add = len(result.get("added") or [])
    n_fix = len(result.get("fixed") or []) + len(result.get("orcid_fixes") or [])
    msg = f"Auto-update Recent papers ({today_str}): +{n_add} added, {n_fix} fixed"
    _git(repo, "commit", "-m", msg)
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    log(f"committed {sha[:7]}: {msg}")
    _git(repo, "push", PUSH_REMOTE, PUSH_REFSPEC)
    log(f"pushed {PUSH_REMOTE} {PUSH_REFSPEC}")

    # Poll GitHub Actions deployment up to 180s
    deploy_note = "push 済み（GitHub Actions 進行中）"
    env = _child_env()
    deadline = time.time() + 180
    time.sleep(5)
    while time.time() < deadline:
        r = subprocess.run(
            ["gh", "run", "list", "--repo", GH_REPO, "-L", "5", "--json", "databaseId,headSha,status,conclusion,url"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        if r.returncode == 0:
            try:
                runs = json.loads(r.stdout)
                match = next((x for x in runs if x.get("headSha") == sha), None)
                if match:
                    if match.get("status") == "completed":
                        conc = match.get("conclusion")
                        url = match.get("url", "")
                        deploy_note = f"{conc} ({url})"
                        break
                    deploy_note = f"in_progress ({match.get('url', '')})"
            except Exception:
                pass
        time.sleep(15)
    return sha, deploy_note


def record_included(state_path: Path, added: list[dict]) -> None:
    if not added:
        return
    state_tool = HERE / "state_tool.py"
    for item in added:
        aid = item.get("arxiv")
        if not aid:
            continue
        reason = item.get("reason") or f"auto-published ({item.get('person', '')})"
        subprocess.run(
            ["/opt/miniconda3/bin/python3", str(state_tool), "--state", str(state_path), "judge", str(aid), "include", str(reason)[:240]],
            check=True,
            capture_output=True,
            text=True,
            env=_child_env(),
        )


def format_report_email(
    *,
    today_str: str,
    result: dict,
    sha: str,
    deploy_note: str,
    pushed: bool,
    no_push: bool,
) -> tuple[str, str]:
    added = result.get("added") or []
    fixed = result.get("fixed") or []
    orcid_fixes = result.get("orcid_fixes") or []
    excluded = result.get("excluded") or []
    deferred = result.get("deferred") or []
    notes = result.get("notes") or []

    if pushed:
        subj = f"[Aurora news] 自動更新・公開完了（追加 {len(added)} 件 / 修正 {len(fixed) + len(orcid_fixes)} 件 / 除外 {len(excluded)} 件）（{today_str}）"
    elif added or fixed or orcid_fixes:
        subj = f"[Aurora news] 自動更新・ローカル反映（未push: 追加 {len(added)} 件 / 修正 {len(fixed) + len(orcid_fixes)} 件）（{today_str}）"
    else:
        subj = f"[Aurora news] 自動処理完了（新規掲載なし / 除外 {len(excluded)} 件）（{today_str}）"

    L = [
        f"Aurora / Northern Light Initiative「Recent papers」自動処理報告（{today_str}）",
        "",
        f"公開サイト: https://toronto-northernlight.github.io/news",
        f"状態: {'push 完了' if pushed else ('--no-push のためローカル変更のみ' if no_push else 'サイト変更なし')}",
    ]
    if sha:
        L.append(f"Commit: {sha[:7]} ({PUSH_REMOTE} {PUSH_REFSPEC})")
        L.append(f"GitHub Actions: {deploy_note}")
    L.append("")

    L.append(f"【公開した新規カード】 {len(added)} 件")
    if added:
        for a in added:
            meta_parts = [p for p in [a.get("date"), a.get("person"), a.get("venue"), a.get("survey")] if p]
            L.append(f"  - arXiv:{a.get('arxiv')}  ({' / '.join(meta_parts)})")
            L.append(f"    Title: {a.get('title')}")
            L.append(f"    Figure: {a.get('figure')}")
            L.append(f"    Blurb: {a.get('blurb')}")
            if a.get("reason"):
                L.append(f"    判定根拠: {a.get('reason')}")
    else:
        L.append("  （なし）")
    L.append("")

    L.append(f"【既存カードの修正】 {len(fixed) + len(orcid_fixes)} 件")
    if fixed or orcid_fixes:
        for fx in fixed:
            L.append(f"  - arXiv:{fx.get('arxiv')}  変更={fx.get('changes')}  ({fx.get('reason', '')})")
        for ox in orcid_fixes:
            L.append(f"  - ORCID修正: {ox.get('member')} -> {ox.get('orcid')}  ({ox.get('reason', '')})")
    else:
        L.append("  （なし）")
    L.append("")

    L.append(f"【不掲載（除外）とした候補】 {len(excluded)} 件")
    if excluded:
        for ex in excluded:
            L.append(f"  - arXiv:{ex.get('arxiv')}  {ex.get('title', '')[:90]}")
            L.append(f"    理由: {ex.get('reason', '')}")
    else:
        L.append("  （なし）")
    L.append("")

    if deferred:
        L.append(f"【保留・要確認】 {len(deferred)} 件")
        for df in deferred:
            L.append(f"  - arXiv:{df.get('arxiv')}  {df.get('title', '')[:90]}")
            L.append(f"    理由: {df.get('reason', '')}")
        L.append("")

    if notes:
        L.append("【補足メモ】")
        for n in notes:
            L.append(f"  - {n}")
        L.append("")

    L.append("誤りや差し替え（タイトル・blurb・図・除外漏れ・誤掲載など）があれば、Antigravity で「arXiv:XXXX を修正/削除して」と指示してください。")
    return subj, "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-stage1", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    ap.add_argument("--repo", default=str(DEFAULT_REPO))
    ap.add_argument("--model", default=os.environ.get("AURORA_NEWS_AGY_MODEL", "gemini-4-neon-high"))
    ap.add_argument("--timeout", type=int, default=3600)
    args = ap.parse_args()

    state_path = Path(args.state).expanduser().resolve()
    out_dir = state_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    repo = Path(args.repo).expanduser().resolve()
    today_str = dt.date.today().isoformat()

    lock = out_dir / "autopilot.lock"
    if not wc.take_lock(lock):
        log(f"another autopilot run holds {lock}; exiting")
        return 0

    try:
        # Stage 1
        if not args.skip_stage1:
            cmd1 = ["/opt/miniconda3/bin/python3", str(HERE / "weekly_check.py"), "--no-email", "--state", str(state_path)]
            if args.dry_run:
                cmd1.append("--dry-run")
            log(f"running stage 1: {' '.join(cmd1)}")
            r1 = subprocess.run(cmd1, env=_child_env())
            if r1.returncode != 0:
                msg = f"Stage 1 (weekly_check.py) exited with code {r1.returncode} on {today_str}."
                log(msg)
                if not args.no_email:
                    wc.send_self_email(f"[Aurora news] 週次チェック（段1）が失敗（{today_str}）", msg, out_dir)
                return r1.returncode

        cand_path = out_dir / "candidates_latest.json"
        if not cand_path.exists():
            raise RuntimeError(f"candidates file missing: {cand_path}")
        cand = json.loads(cand_path.read_text(encoding="utf-8"))
        should_run, counts = has_actionable_items(cand)
        log(f"stage 1 counts: {counts}")

        if not should_run:
            if cand.get("errors") and not args.no_email:
                report_txt = (out_dir / "report.txt").read_text(encoding="utf-8") if (out_dir / "report.txt").exists() else json.dumps(cand["errors"], ensure_ascii=False)
                wc.send_self_email(f"[Aurora news] 検索・点検で一部失敗（{today_str}）", report_txt, out_dir)
            else:
                log("no actionable candidates or audit items; exiting without email")
            return 0

        if args.dry_run:
            log("dry-run requested; skipping Stage 2 (agent execution) and push")
            return 0

        work_dir = out_dir / "work" / today_str
        work_dir.mkdir(parents=True, exist_ok=True)
        result_path = work_dir / "autopilot_result.json"
        if result_path.exists():
            result_path.unlink()
        agent_log = work_dir / "autopilot_agent.log"

        prompt = build_prompt(
            repo=repo,
            state_path=state_path,
            cand_path=cand_path,
            work_dir=work_dir,
            result_path=result_path,
            today_str=today_str,
        )
        run_agent(prompt, repo=repo, model=args.model, timeout=args.timeout, log_path=agent_log)

        if not result_path.exists():
            raise RuntimeError(f"agent finished without writing {result_path}; see {agent_log}")
        result = json.loads(result_path.read_text(encoding="utf-8"))

        changed = validate_repo_changes(repo, result)
        sha = ""
        deploy_note = ""
        pushed = False
        if changed and not args.no_push:
            sha, deploy_note = commit_and_push(repo, changed, result, today_str)
            pushed = bool(sha)
            if pushed:
                record_included(state_path, result.get("added") or [])
                if "failure" in deploy_note or "cancelled" in deploy_note:
                    raise RuntimeError(f"GitHub Actions deploy failed for {sha}: {deploy_note}")

        if not args.no_email:
            subj, body = format_report_email(
                today_str=today_str,
                result=result,
                sha=sha,
                deploy_note=deploy_note,
                pushed=pushed,
                no_push=args.no_push,
            )
            wc.send_self_email(subj, body, out_dir)

        return 0
    except Exception:
        tb = traceback.format_exc()
        log(tb)
        (out_dir / "last_crash.txt").write_text(f"{dt.datetime.now().isoformat(timespec='seconds')}\n{tb}")
        if not args.no_email:
            wc.send_self_email(
                f"[Aurora news] 自動更新が失敗（{today_str}）",
                "Aurora Recent papers の自動更新処理でエラーが発生しました。途中変更がローカルに残っている可能性があります。\n\n" + tb[-3500:],
                out_dir,
            )
        return 1
    finally:
        if lock.exists() and lock.read_text().strip() == str(os.getpid()):
            lock.unlink()


if __name__ == "__main__":
    sys.exit(main())
