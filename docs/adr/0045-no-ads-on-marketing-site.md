# 0045. No ads on the marketing website either; free money tools at /tools/

- Status: Proposed (owner request, 2026-12-01). Supersedes ADR 0043.
- Date: 2026-12-01
- Deciders: the owner. Keel merges.
- Read first: ADR 0043 (what this reverses), hard rule 9 (external services), ADR 0009 (two brands).

## Context
ADR 0043 put Google AdSense on `holdfastfinance.app` to earn toward development. The site is a one-page
coming-soon page; AdSense still listed it as "Getting ready" and it earned nothing. Two things changed on
2026-12-01:

- The owner decided that the owner's product domains (holdfastfinance.app, freemyid.org) carry no ads, and
  get free tools instead, on each product's topic, that send search visitors to the product. Holdfast's are
  money calculators at `holdfastfinance.app/tools/<tool>/`, built and served by the owner's software
  factory (a Cloudflare Worker route on `/tools*`; the GitHub Pages site stays as it is).
- Cloudflare now proxies holdfastfinance.app (orange cloud, SSL Full strict), so response headers can be set.

Ads on a finance brochure send visitors away from the product and sit badly with Holdfast's ownership and
privacy pitch, for no measurable income.

## Decision
1. **No ads anywhere under holdfastfinance.app.** The marketing site, the `/tools/` pages, the self-hosted
   app, its docs and Holdfast Cloud. No code in this repo loads, calls or links an ad network. Reversing
   this needs a new ADR.
2. The site repo (`holdfast-finance.github.io`) drops the AdSense loader, ownership meta, `ads-config.js` and
   the disclosure note. `ads.txt` carries the IAB "no authorised sellers" placeholder so nobody can claim to
   sell ads on the domain (holdfast-finance/holdfast-finance.github.io PR #2).
3. The home page labels each feature **In development** or **Planned**, matching `docs/STATUS.md`, so a
   visitor from a tool page finds a page that matches the README.
4. Owner, in AdSense: remove holdfastfinance.app from Sites and from the Privacy & messaging messages (the
   publisher line is shared with another site, which stays).

## Consequences
- ADR 0043's revenue path is closed; it was earning nothing.
- A future CSP on the site no longer needs to allow any AdSense host.
- The `/tools/` pages are governed by the factory's rules (strict headers, no ads, data stays in the
  browser, "not financial advice", formulas and sources shown).
