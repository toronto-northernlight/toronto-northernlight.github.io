# tools/news: weekly autopilot for the "Recent papers" page (Northern Light site)

Every Monday 07:30 (Toronto) launchd runs `run_weekly.py` (which chains stage 1 + stage 2 + automatic build & push):

1. **Stage 1 (`weekly_check.py --no-email`)**: Deterministic, no LLM. Searches arXiv for
   papers where a member listed in `site/src/data/team.json` is first or second author,
   plus possible VENUS/MINERVA survey papers. Graduate students (`students`) and visitors
   (`visitors`) count only as first author, and only when one of their supervisors (`supervisors`)
   is also an author. Other student/visitor first-author matches are recorded under `student_skipped`.
   It skips papers already in `site/src/data/news.json` or `state.json`, and audits existing cards.
2. **Stage 2 (`run_weekly.py` → headless `agy`)**: When there are new candidates, carried-over
   items, or actionable audit findings, `run_weekly.py` invokes Antigravity CLI (`agy`, default
   `gemini-4-neon-high`; set `AURORA_NEWS_LLM_BACKEND=claude` to roll back) to verify primary sources
   (arXiv abs/PDF page 1/Crossref), run an adversarial check, draft cards and crop figures
   via `apply_cards.py`, and record exclusions via `state_tool.py judge ... exclude`.
3. **Stage 3 (`run_weekly.py`)**: Mechanically checks `git status` (only `news.json`, `team.json`,
   `site/public/news/` allowed), verifies all figures exist, runs `npx astro build`, commits on
   `nli-site`, pushes `nli nli-site:main`, polls GitHub Actions deploy status, records `include` in
   `state.json`, and sends a post-action report e-mail to Seiji.

| file | role |
|---|---|
| `sweep.py` | arXiv search: export API by surname plus the arxiv.org web search by full name, names matched locally |
| `weekly_check.py` | stage 1: window, dedup against `state.json`, card audit (title, venue, person, ORCID), report, e-mail |
| `run_weekly.py` | full autopilot: stage 1 + headless `agy` verification/drafting + build/validation + commit/push + post-report e-mail |
| `apply_cards.py` | stage 2 helper: add verified cards, apply fixes, copy figures |
| `state_tool.py` | record decisions (`judge`, `ack`) so the same papers are not flagged again |
| `com.sfseiji.aurora-news-weekly.plist`, `deploy.sh` | launchd job; `bash tools/news/deploy.sh` copies the scripts to `~/.local/share/aurora_news/` and reloads the job |

When a new member's arXiv name differs from the website name (nickname, middle name),
add it to `NICKNAMES` in `sweep.py` and redeploy.

The e-mail address and the Microsoft Graph token-cache location live in
`~/.local/share/aurora_news/config.json` on the machine that runs the job, not in this
repository. The job e-mails when changes or exclusions were processed, or on errors/crash;
a failed send leaves `NOTIFY_FAILED` and `pending_email.txt` next to the state file.

Trial runs: give them their own state file, because the outputs and the lock are written
next to it (stage 1 takes about 8 minutes):

```
mkdir -p /tmp/aurora_trial && cp ~/.local/share/aurora_news/state.json /tmp/aurora_trial/
python3 ~/.local/share/aurora_news/weekly_check.py --no-email --dry-run --state /tmp/aurora_trial/state.json --start 2026-09-01 --end 2026-09-30
```
