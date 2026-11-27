"""Lead enrichment: name and work email in, LinkedIn person and company records out.

    email domain -> Serper: site:linkedin.com/in "Name" "Company"     (1 query)
                 -> Apify: person scrape                               (1 call)
                 -> Apify: company scrape                              (1 call)
                 -> reconcile against the email domain and the mailbox

Search only proposes. The top hit for a name is often a different real person, and
their record would score well, not badly. So a record is accepted only if it
reconciles with the email, the one fact no search engine suggested.

Field names below were read off live actor responses; the actor READMEs differ.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlparse

from .config import env
from .cost import ActorRefused, Budget, BudgetExhausted, apify_call, serper_search

# Tried in order. The input key differs per actor, and a wrong key returns zero items with no error.
PERSON_ACTORS = [
    ("dev_fusion~linkedin-profile-scraper", "profileUrls"),   # needs one-time approval in the Apify console
    ("harvestapi~linkedin-profile-scraper", "queries"),      # capped at 20 runs on free plans
]
COMPANY_ACTOR = "harvestapi~linkedin-company"

FREE_MAIL = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com",
             "proton.me", "protonmail.com", "gmx.de", "web.de", "aol.com", "mail.com",
             "yandex.ru", "live.com", "msn.com"}
NEVER_GUESSED = ["revenue", "valuation", "funding_total"]


def domain_of(email: str) -> str:
    return email.split("@")[-1].strip().lower() if "@" in email else ""


def host_of(url: str) -> str:
    try:
        h = (urlparse(url if "//" in url else "//" + url).hostname or "").lower()
    except ValueError:
        return ""
    return h[4:] if h.startswith("www.") else h


def registrable(host: str) -> str:
    """Rough eTLD+1: careers.acme.co.uk -> acme.co.uk.

    shortcut: knows only two-part suffixes like co.uk; use a public-suffix list if a
    false mismatch shows up (the failure sends a lead to a human, never to the scorer).
    """
    parts = [p for p in host.split(".") if p]
    if len(parts) > 2 and parts[-2] in {"co", "com", "org", "net", "ac", "gov"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def company_guess(domain: str) -> str:
    """kestrel-freight.com -> 'kestrel freight'."""
    return re.sub(r"[-_]+", " ", registrable(domain).split(".")[0]).strip()


def find_profile(first: str, last: str, domain: str, budget: Budget) -> dict:
    name = f"{first} {last}".strip()
    guess = company_guess(domain)
    query = f'site:linkedin.com/in "{name}"' + (f' "{guess}"' if guess else "")
    hits = serper_search(query, budget, what=f"profile: {name}", count=5)
    profiles = [h for h in hits if "linkedin.com/in/" in h["url"]]
    return {"query": query, "url": profiles[0]["url"] if profiles else "",
            "candidates": [{"url": p["url"], "title": p["title"][:120]} for p in profiles[:5]]}


def find_company_page(name_hint: str, budget: Budget) -> str:
    """Used when the person record has no employer URL; a bare company name finds nothing."""
    hits = serper_search(f'site:linkedin.com/company "{name_hint}"', budget,
                         what=f"company page: {name_hint}", count=5)
    return next((h["url"].split("?")[0] for h in hits if "linkedin.com/company/" in h["url"]), "")


def _skills(raw) -> list[str]:
    names = [(s.get("name") or s.get("title")) if isinstance(s, dict) else s for s in (raw or [])]
    return [str(n) for n in names if n][:12]


def _norm_harvestapi(p: dict, url: str) -> dict:
    pos = (p.get("currentPosition") or p.get("experience") or [{}])[0] or {}
    loc = p.get("location") or {}
    return {
        "linkedin_url": p.get("linkedinUrl") or url,
        "first_name": p.get("firstName"), "last_name": p.get("lastName"),
        "title": pos.get("position") or p.get("headline"), "headline": p.get("headline"),
        "company_name": pos.get("companyName"), "company_linkedin": pos.get("companyLinkedinUrl"),
        "tenure": pos.get("duration"),
        "location": (loc.get("parsed") or {}).get("text") or loc.get("linkedinText"),
        "about": (p.get("about") or "")[:1200],
        "skills": _skills(p.get("topSkills") or p.get("skills")),
    }


def _norm_dev_fusion(p: dict, url: str) -> dict:
    # dev_fusion puts the employer at the top level, not in a positions array.
    return {
        "linkedin_url": p.get("linkedinUrl") or p.get("linkedinPublicUrl") or url,
        "first_name": p.get("firstName"), "last_name": p.get("lastName"),
        "title": p.get("jobTitle") or p.get("headline"), "headline": p.get("headline"),
        "company_name": p.get("companyName"), "company_linkedin": p.get("companyLinkedin"),
        "tenure": p.get("currentJobDuration"),
        "location": p.get("addressWithCountry") or p.get("jobLocation"),
        "about": (p.get("about") or "")[:1200],
        "skills": _skills(p.get("topSkillsByEndorsements") or p.get("skills")),
    }


_NORMALISERS = {"dev_fusion~linkedin-profile-scraper": _norm_dev_fusion,
                "harvestapi~linkedin-profile-scraper": _norm_harvestapi}


def scrape_person(url: str, budget: Budget) -> dict:
    """First actor that answers wins. If every actor refuses, ActorRefused propagates."""
    refusals = []
    for actor, key in PERSON_ACTORS:
        try:
            items = apify_call(actor, {key: [url]}, budget, what=f"person: {url[-34:]}")
        except BudgetExhausted:
            raise
        except ActorRefused as exc:
            refusals.append(f"{actor.split('~')[0]}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - a permission gate arrives as a generic API error
            refusals.append(f"{actor.split('~')[0]}: {type(exc).__name__}: {str(exc)[:90]}")
            continue
        if items:
            return {**_NORMALISERS[actor](items[0], url), "source_actor": actor.split("~")[0]}
    if refusals:
        raise ActorRefused(" | ".join(refusals))
    return {}


def _int_or_none(v) -> int | None:
    try:
        return int(str(v).replace(",", "").strip())   # employeeCount arrives as a string
    except (TypeError, ValueError):
        return None


def scrape_company(url_or_name: str, budget: Budget) -> dict:
    items = apify_call(COMPANY_ACTOR, {"companies": [url_or_name]}, budget,
                       what=f"company: {url_or_name[-40:]}")
    if not items:
        return {}
    c = items[0]
    ind = next((i for i in c.get("industries") or [] if isinstance(i, dict)), {})
    locs = c.get("locations") or []
    hq = next((x for x in locs if x.get("headquarter")), locs[0] if locs else {})
    return {
        "name": c.get("name"), "linkedin_url": c.get("linkedinUrl"), "website": c.get("website"),
        "headcount": _int_or_none(c.get("employeeCount")), "industry": ind.get("name"),
        "description": (c.get("description") or "")[:1500],
        "specialities": (c.get("specialities") or [])[:12],
        "hq": (hq.get("parsed") or {}).get("text"),
    }


_TRANSLIT = str.maketrans({"ø": "o", "æ": "ae", "œ": "oe", "ß": "ss", "ł": "l", "đ": "d", "ð": "d", "þ": "th"})


def _letters(s: str | None) -> str:
    """Lowercase a-z only, accents dropped: 'Søren' and 'Smith-Jones' compare with soren@ and smithjones@."""
    s = unicodedata.normalize("NFKD", (s or "").lower().translate(_TRANSLIT))
    return re.sub(r"[^a-z]", "", s)


def name_matches_mailbox(person: dict, email_local: str) -> bool | None:
    """Does the scraped name appear in the mailbox? None = nothing to compare, never a pass.

    The company check proves the organisation; this proves the person. Without it, a
    different employee of the same company reconciles as "verified".
    """
    first, last = _letters(person.get("first_name")), _letters(person.get("last_name"))
    local = _letters(email_local)
    if not (first or last) or len(local) < 3:
        return None
    return any(len(n) >= 3 and n in local for n in (first, last))


def reconcile(person: dict, company: dict, email_domain: str, email_local: str = "") -> dict:
    """verified | weak | mismatch | unconfirmed | thin."""
    ed = registrable(email_domain)
    site = registrable(host_of(company.get("website") or ""))

    if not person and not company:
        return {"verdict": "thin", "on": "nothing was found to reconcile", "detail": ""}
    if not person:
        # The company was derived from the email domain, so matching it to that domain proves nothing.
        return {"verdict": "unconfirmed", "on": "no profile found, so nothing corroborates the person",
                "detail": f"the company ({site or ed}) came from the email domain, not from a profile"}

    name_ok = name_matches_mailbox(person, email_local)
    if site and site == ed:
        if name_ok is False:
            who = f"{person.get('first_name') or ''} {person.get('last_name') or ''}".strip()
            return {"verdict": "mismatch",
                    "on": "the company matches, but the profile is not this mailbox's owner",
                    "detail": f"scraped '{who}' at {site}, mailbox is '{email_local}@'"}
        if name_ok is None:
            # Nothing to compare the name with, so the profile could be any employee of this company.
            return {"verdict": "unconfirmed",
                    "on": "the company matches, but the mailbox or profile gives no name to confirm the person",
                    "detail": f"{site} == {ed}"}
        return {"verdict": "verified",
                "on": "company website matches the email domain and the profile name matches the mailbox",
                "detail": f"{site} == {ed}"}

    # Some companies email from a different domain than their website. Weaker, and labelled so.
    cname = (company.get("name") or "").lower()
    guess = company_guess(email_domain)
    if cname and guess and (guess in cname or cname in guess):
        return {"verdict": "weak",
                "on": "company name resembles the email domain, but the website does not match",
                "detail": f"'{company.get('name')}' vs '{guess}'" + (f" (site: {site})" if site else "")}

    return {"verdict": "mismatch", "on": "the scraped company does not match the email domain",
            "detail": f"scraped '{company.get('name') or '?'}' ({site or 'no site'}) against '{ed}'; "
                      "probably a different person with the same name"}


def enrich(lead: dict, budget: Budget, on_note=None) -> dict:
    """Run the lookup. Raises only on a budget cap. Always lists what is still unknown.

    A sample lead with a `fixture` uses it in place of the search and the scrapes and
    then goes through the same reconciliation.
    """
    email = lead["email"]
    domain = domain_of(email)
    rec: dict = {"email": email, "domain": domain, "person": {}, "company": {},
                 "unknowns": [], "trace": [], "enriched": False, "reconciliation": None}

    def note(msg: str) -> None:
        rec["trace"].append(msg)
        if on_note:
            on_note(msg)

    if not domain:
        note("no domain in the email address, nothing to look up")
        rec["unknowns"].append("company_domain")
        return rec
    if domain in FREE_MAIL:
        note(f"{domain} is a personal mailbox, so no company lookup and no paid calls")
        rec["unknowns"] += ["company", "headcount", "industry", "job_title"]
        return rec

    if lead.get("fixture"):
        note("fictional sample: using its fixture record, no search or scraping calls")
        rec["person"] = dict(lead["fixture"].get("person") or {})
        rec["company"] = dict(lead["fixture"].get("company") or {})
    else:
        _lookup(lead, domain, rec, budget, note)

    rec["reconciliation"] = reconcile(rec["person"], rec["company"], domain, email.split("@")[0])
    note(f"reconciliation: {rec['reconciliation']['verdict']}, {rec['reconciliation']['on']}")

    c, p = rec["company"], rec["person"]
    if not c:
        rec["unknowns"] += ["company", "headcount", "industry"]
    elif c.get("headcount") is None:
        rec["unknowns"].append("headcount")
    if p and not p.get("title"):
        rec["unknowns"].append("job_title")
    rec["unknowns"] = sorted(set(rec["unknowns"] + NEVER_GUESSED + ["headcount_growth"]))
    rec["enriched"] = bool(c) and rec["reconciliation"]["verdict"] in ("verified", "weak")
    return rec


def _lookup(lead: dict, domain: str, rec: dict, budget: Budget, note) -> None:
    missing = [k for k, ok in (("SERPER_API_KEY or EXA_API_KEY", env("SERPER_API_KEY") or env("EXA_API_KEY")),
                               ("APIFY_TOKEN", env("APIFY_TOKEN"))) if not ok]
    if missing:
        rec["blocked"] = f"no {' and no '.join(missing)} set, so no lookup was made"
        note(f"SEAM: {rec['blocked']}")
        return
    found = find_profile(lead.get("first_name", ""), lead.get("last_name", ""), domain, budget)
    if not found["url"]:
        note(f"no LinkedIn profile found for {found['query']}")
        rec["unknowns"].append("linkedin_profile")
    else:
        note(f"profile proposed: {found['url']}")
        try:
            rec["person"] = scrape_person(found["url"], budget)
        except ActorRefused as exc:
            # A plan limit is a fact about our tooling, not about the lead.
            note(f"SEAM: person scraper refused: {exc}")
            rec["blocked"] = f"person scraper refused: {exc}"
        if rec["person"].get("source_actor"):
            note(f"person record from {rec['person']['source_actor']}")
        elif not rec.get("blocked"):
            note("profile page returned nothing")
        if not rec["person"]:
            rec["unknowns"].append("person_record")

    target = rec["person"].get("company_linkedin")
    if not target:
        hint = rec["person"].get("company_name") or company_guess(domain)
        note(f"no company URL on the profile, searching for the page: {hint}")
        target = find_company_page(hint, budget) or hint
    note(f"company lookup: {target}")
    try:
        rec["company"] = scrape_company(target, budget)
    except BudgetExhausted:
        raise
    except Exception as exc:  # noqa: BLE001 - a 403, timeout or network error is a seam, not a crash
        note(f"SEAM: company scraper failed: {exc}")
        rec["blocked"] = f"company scraper failed: {type(exc).__name__}: {str(exc)[:90]}"
    if not rec["company"]:
        note("no company record")
