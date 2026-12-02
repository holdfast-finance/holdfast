# 0043. Google AdSense on the marketing website only; the product never shows ads or contacts Google

- Status: Superseded by ADR 0045 (2026-12-01). Was: Accepted (Keel, 2026-11-30)
- Date: 2026-11-30
- Deciders: Keel. Owner request. The AdSense account and its dashboard settings are owner-queue items.
- Read first: hard rules 9 (new external service) and 13 (ships to strangers), ADR 0009 (two brands),
  `docs/ops/domain-email-pages.md` ("Website: GitHub Pages").

## Context
The owner wants holdfastfinance.app to earn ad revenue toward development, using the same Google
AdSense account (publisher `ca-pub-1256414073678403`) that already runs on another of the owner's sites.
AdSense is a new external service, so hard rule 9 needs this record.

The website is a static coming-soon page in the public repo `holdfast-finance/holdfast-finance.github.io`,
served by GitHub Pages. Cloudflare is DNS-only (grey cloud), so no Cloudflare response headers apply. The
page has no Content-Security-Policy, and its copy makes no "no cookies / no tracking / no ads" claim.

Holdfast's pitch is ownership and privacy. Ads on the product would break that. Ads on a brochure page that
already depends on third-party hosting don't, provided the scope is stated plainly and kept.

## Decision
1. **Scope: the marketing website only** (`holdfastfinance.app`, the GitHub Pages repo, and its Astro
   successor from PLAN 19.1). The self-hosted app, its installer, its docs served from an instance, and
   Holdfast Cloud (`cloud.holdfastfinance.app`, which promises no cookies and no analytics) get no ads. No
   code in this repo loads, calls or links an ad network. A change to that needs a new ADR.
2. **What ships on the site:** the `google-adsense-account` ownership meta and the `adsbygoogle.js` loader
   in `<head>` on every page, and an `ads.txt` at the root with the one Google line for the publisher ID.
3. **Least-intrusive settings in code:**
   - A self-hosted `ads-config.js`, loaded before the loader, sets `requestNonPersonalizedAds = 1`.
   - `data-google-vignette="false"` on every link (Google's per-link vignette opt-out).
   - `google-auto-ads-ignore` on the call-to-action blocks, so auto ads aren't placed against them.
   - Ads are never hidden with CSS. That breaks AdSense policy.
4. **Disclosure on the site:** a footer note on every page saying the website shows Google ads that help
   fund development, that Google and its partners may use cookies, with a link to
   https://policies.google.com/technologies/partner-sites, and that the Holdfast app itself has no ads and
   never shares household or financial data with advertisers. Any future page copy must stay consistent
   with it: don't claim the website is cookie-free or tracker-free.
5. **Settings in the AdSense dashboard (owner; no code can set them):** add and verify the site; auto ads
   on with the Anchor and Vignette overlays off; blocking controls for categories that would read as
   endorsements or scams on a finance brand (get-rich-quick, crypto or trading signals, payday and
   high-interest loans, debt relief, gambling), plus competitor or scam domains as they appear; Google's
   consent message on for EEA, UK and Switzerland visitors.
6. **If a CSP is added later** (for example by the Astro site), allow for scripts, frames and connections:
   `https://pagead2.googlesyndication.com https://*.googlesyndication.com https://*.doubleclick.net
   https://*.googleadservices.com https://*.google.com https://*.gstatic.com https://*.adtrafficquality.google`;
   `img-src 'self' https: data:`; `style-src 'self' 'unsafe-inline'` (ad slots use inline styles).

## Consequences
- Visitors to the marketing site load Google scripts and may receive Google cookies. The footer says so,
  and the consent message covers the regions that require it.
- A finance brand can't fully control ad creatives. Blocking controls cut the risk, but someone has to
  review them now and then. That review sits with the owner.
- The Astro rebuild (PLAN 19.1) must carry the loader, meta, `ads.txt`, the vignette opt-outs, the
  disclosure and (if it adds a CSP) the hosts above. Beacon owns that.
- Revenue is small while the site is a single page. The decision is cheap to reverse: remove the tags and
  `ads.txt` and close the AdSense site entry.

## Alternatives considered
- **No ads; sponsorships or donations only (GitHub Sponsors, Open Collective).** Fits the brand better and
  can sit alongside ads later. The owner asked for AdSense now.
- **Privacy-focused ad networks (for example EthicalAds, Carbon).** They target developer audiences and
  need traffic or approval the site doesn't have yet. Worth reconsidering once the docs site has readers.
- **Ads inside the app or Cloud.** Rejected: it contradicts the product's promise and hard rule 5's spirit
  (financial data never goes to third parties the household didn't choose).
