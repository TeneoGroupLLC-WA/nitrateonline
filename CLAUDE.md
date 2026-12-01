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

**`main` is the single source of truth. The deploy branches `ppe` (staging) and `prod`
(production) only ever move *forward to match* `main` — never the reverse.**

1. **All work lands on `main` first** (open a PR into `main`).
2. **Never commit to `ppe` or `prod`. Never push a feature/work branch to them.** They are
   updated **only** by pulling from `main`.
3. **Release path is `main` → `ppe` → `prod`, each a fast-forward** from `main`:
   ```sh
   git switch main && git pull --ff-only
   git switch ppe  && git merge --ff-only main && git push   # staging
   git switch prod && git merge --ff-only main && git push   # production (Cloudflare Pages)
   ```
   Both `ppe` and `prod` fast-forward from **`main`** (not from each other).
4. **If `git merge --ff-only main` fails,** that deploy branch has diverged (something was
   committed to it directly). Do **NOT** `--force` blindly — reconcile by merging the deploy
   branch **into** `main` first (recover the stray work), verify, push `main`, then fast-forward.

`main` is PR-protected on GitHub. Releases to `ppe`/`prod` never open a PR — they only fast-forward.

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
