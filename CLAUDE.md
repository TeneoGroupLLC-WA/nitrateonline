# Project instructions

Static archive site on **Cloudflare Pages**. The only build step is a copy:
`python3 tools/build_site.py` puts the deployable files in `dist/` (Pages build command; output
directory `dist`). Repo-only material — `tools/`, `data/`, docs, `.github/`, `.claude/` — is never
deployed. Every new top-level file or folder must be classified in `tools/build_site.py`
(`NOT_SITE` or the site lists); the `deploy` CI check fails otherwise. URL rewrites/legacy redirects
live in `_redirects`. Preview locally: `python3 tools/build_site.py && npx wrangler pages dev dist`.

**Never commit credentials.** API keys come from the environment (`.envrc`, gitignored) or
gitignored key files; the `secrets` CI check fails on anything that looks like a hard-coded key.

## Branch & release workflow — STRICT

**`main` is the single source of truth.** `prod` (production) only ever receives `main` through a
release PR. `ppe` (staging, https://ppe.nitrateonline.com) is a **test slot**: it can hold a work
branch for testing, and is reset to `main` for every release.

1. **All work lands on `main` first** (open a PR into `main`). Never commit directly to `ppe` or
   `prod`.
2. **Testing a branch on staging** (optional — every pushed branch also gets its own preview at
   `<branch>.nitrateonline.pages.dev`):
   ```sh
   git log -1 origin/ppe                                    # see what is on staging now
   git push --force-with-lease origin my-branch:ppe         # put your branch on staging
   ```
   Staging is shared: `--force-with-lease` refuses to overwrite a push someone else made
   since your last fetch. Reset it to `main` when you're done (step 3, first line).
3. **Release path is `main` → `ppe` → `prod`; production releases are PRs** (audit trail):
   ```sh
   git switch main && git pull --ff-only
   git push --force-with-lease origin main:ppe                          # staging = main; verify it
   git push origin origin/main:refs/heads/release/YYYY-MM-DD            # release branch = verified commit
   gh pr create --base prod --head release/YYYY-MM-DD                   # say what ships + how staging was verified
   ```
   The maintainer approves the release PR, and it is merged with **"Create a merge commit"**. Each
   release merge commit on `prod` records what was released, when, and who approved it. The merge
   commit changes no files, so `prod` always has exactly `main`'s files at the released commit.
   Release from a **release branch**, not straight from `main`, so the last push on the PR head is
   the releaser's own; that keeps "approval after the last push" satisfied. After the merge, check
   https://nitrateonline.com once Cloudflare's build finishes.
4. **Never commit to `prod` directly, and never merge `prod` back into `main`.** If a release PR shows
   a **conflict**, someone changed `prod` directly: investigate and recover that work into `main`
   through a normal PR. Don't force the release through.

GitHub rulesets: `main` and `prod` require a PR with one approval (given after the last push) and block
force pushes and deletion. `ppe` requires a PR and blocks deletion but allows force pushes; the
maintainer and the Claude Code bot bypass its PR rule, so they push to `ppe` directly as above.

## URLs & sitemap

- Cloudflare Pages serves `page.html` at `/page` and `dir/index.html` at `/dir/` (308 from the
  `.html` form). Canonicals, `og:url`, JSON-LD and internal links use the extensionless URL;
  after running any generator in `tools/`, run `python3 tools/strip_html_ext.py`.
- `sitemap.xml` is generated: `python3 tools/gen_sitemap.py`. Commit it with any change that
  adds/removes pages or flips `noindex`.

## CI checks

`python3 tools/check_site.py` (run it before pushing; CI runs it on every PR into `main` via
`.github/workflows/site-checks.yml`, one job per check):

- **links**: every internal link resolves and none uses `.html`; every image, script, stylesheet
  and CSS `url()` file exists. Names must match case exactly (Cloudflare is case-sensitive, macOS isn't).
- **redirects**: every `_redirects` destination exists; no chains, duplicates, rules that shadow
  real pages, or rules hidden behind an earlier wildcard; within Cloudflare's limits.
- **sitemap**: `sitemap.xml` lists exactly the indexable pages (`gen_sitemap.py` uses the same rule).
- **third-party**: no page or stylesheet loads anything from another host (privacy policy promise).
- **deploy**: every top-level entry is classified as site or repo-only in `tools/build_site.py`, and
  no junk (`__pycache__`, `*.pyc`, `*.tmp`, `.DS_Store`) is tracked.
- **secrets**: no hard-coded API keys, tokens, passwords or private keys in tracked files.

Tests for these tools (offline, stdlib `unittest`): `python3 -m unittest discover -s tools/tests -t tools/tests`.

**External links are not checked in CI** (network, rate limits). Run periodically by hand:
`python3 tools/check_external_links.py collect`, then `check` (single-threaded, 1 request/s,
resumable; ~1.5 h for everything), then `report [--wayback]` → `.linkcheck/report.md` / `.csv`
(gitignored) listing dead / moved / blocked links with the page and line to fix. IMDb (bot-challenged
over HTTP) is checked separately: `imdb-dataset` validates every IMDb ID offline against IMDb's
official dataset (auto-downloaded), and `uv run --with playwright python3 tools/check_external_links.py
imdb-browser --only-flagged` loads just the flagged IDs in a real Chrome (pauses for you to solve a
CAPTCHA). `tools/gen_imdb_harvest.py --exclude-flagged` rebuilds the IMDb review feed without them.
