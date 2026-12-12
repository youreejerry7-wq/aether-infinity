# AETHER read-only CDN preview

This directory is an isolated, static-only frontend experiment intended to measure whether the public research archive can be shown without waking the Flask web service.

## Safety and scope

- Loads the one-record `data/research-latest.json` feed from the canonical `main` branch and falls back to the public full `data/research.json` archive when the compact feed is not yet published or is invalid.
- Does not call `/api/run`, `/api/results`, `/health`, SQLite, Stripe, or any private/customer endpoint.
- Does not submit experiments, mutate the archive, or access secrets.
- Uses text-only DOM rendering for archive-supplied strings.
- Stores only the public archive in browser local storage and renders the last valid copy immediately on repeat visits; failed refreshes retain it with an explicit potentially-stale label.
- Treats local storage as optional: malformed data, disabled storage, and quota errors never block a fresh network response.
- Limits rendered experiment rows and bounds each fetch with a timeout.
- Caps manual cache-bypass refreshes to one request every 30 seconds, even when the five-minute automatic refresh window is active.
- Caches a missing or invalid optional compact snapshot for up to 15 minutes to avoid repeated 404 requests; manual refresh checks for publication immediately.
- Shows an explicit stale warning when the latest archive timestamp is more than 90 minutes old, matching the dashboard's freshness threshold.
- The interactive Flask app remains separate and unchanged.

## Staged static-site settings

After this pull request is reviewed, a separate free Render Static Site can be evaluated with:

- Repository: `youreejerry7-wq/aether-infinity`
- Branch: the reviewed branch for an isolated preview, or a later reviewed `main` after approval
- Build command: `echo "No build step required"`
- Publish directory: `cdn-preview`

Do not create, replace, or redirect the production web service as part of this PR. First deploy a separate preview site, verify its own URL and browser behavior, and compare its first-load and repeat-load latency against the existing Flask homepage. Only consider a production-domain change after explicit owner review.

The static page itself is served from Render's static-site CDN. Its compact snapshot URL points to the main-branch `data/research-latest.json` file, which the dashboard release workflow updates atomically with the full archive. This means new hourly records can appear without rebuilding or redeploying the static site. Until the dashboard PR publishes that file on `main`, the preview falls back to the full public GitHub Raw archive. A valid snapshot is displayed even when older than 90 minutes, with an explicit stale warning. The link to the interactive Flask lab is optional and may incur the free web service's wake-up delay.

## Local checks

Run the dependency-free regression suite with:

```sh
node --test tests/test_cdn_preview.cjs
```

The GitHub Actions workflow also performs a read-only HTTP/CORS check against the public archive. No new paid dependencies or services are introduced by this code.

## Current isolated Render staging preview

- URL: https://aether-cdn-preview.onrender.com
- Render service: `srv-dbrh49rtqb8s73ei5o4g` (separate from the production Flask service)
- Build command: `echo "No build step required"`
- Publish directory: `cdn-preview`
- Render environment: `SKIP_INSTALL_DEPS=true` so the static site does not install the repository's unrelated Python requirements.

Two GitHub-hosted runner observations on 2026-11-13 returned HTTP 200:
- Static HTML: **190–230 ms**, 3,042 bytes
- Static `app.js`: **148–279 ms**, 8,159 bytes
- Immediate repeat HTML: **49–65 ms**, 3,042 bytes

These are point observations, not a controlled cold-start or global CDN benchmark. The archive remains a public GitHub Raw dependency. The Flask service and production domain remain unchanged.

## Current archive fetch mode (isolated staging only)

The staging preview first requests the canonical main-branch `data/research-latest.json` feed. The scheduled research workflow on the reviewed dashboard branch writes that one-record snapshot atomically with `data/research.json`; once that release-policy change is merged, hourly updates will be visible without a static-site redeploy. Until the compact feed exists on `main`, or if it is invalid, the browser falls back to the full public archive. The client caches responses normally, checks for updates every five minutes, pauses while the tab is hidden, and labels data older than 90 minutes as stale. No local copy of the hourly snapshot is bundled, so the static site cannot silently pin an old archive version.

The preview remains a separate read-only staging site. No production domain, Flask route, database, payment flow, or Render production service is changed.


## Recommended response caching (staging site)

Render static sites support per-path response headers in **Settings → Headers** ([official documentation](https://render.com/docs/static-site-headers)). The current staging response already includes a positive shared-cache lifetime (`s-maxage=300`). Preserve that CDN behavior when customizing headers. The JavaScript URL in `index.html` includes the first 12 characters of the file's Git blob SHA; the CI suite verifies that token changes whenever `app.js` changes. After reviewing this PR, configure these rules on the separate `aether-cdn-preview` static site:

| Path | Header | Value |
| --- | --- | --- |
| `/app.js` | `Cache-Control` | `public, max-age=31536000, immutable, s-maxage=31536000` |
| `/` and `/index.html` | `Cache-Control` | `public, max-age=0, s-maxage=300` |

The HTML is revalidated by browsers on each navigation while Render's shared CDN may reuse it for five minutes. The content-versioned script can be cached for a year by browsers and shared caches; its URL changes when the Git blob changes, and Render invalidates the CDN on deploy. Do **not** apply the immutable rule to HTML or the hourly GitHub Raw archive. These are manual staging-site settings: this PR does not change Render settings, the production Flask service, or its domain. After applying them, verify with `curl -I https://aether-cdn-preview.onrender.com/` and `curl -I 'https://aether-cdn-preview.onrender.com/app.js?v=<current-version>'` that the returned `Cache-Control` values retain positive `s-maxage` and match the table.
