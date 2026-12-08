"""Source metadata: retrieval method, documentation and terms notes for every adapter.

Docs URLs below answered HTTP 200 when checked on 2026-12-02 unless noted. Terms notes
summarise what the source itself states; they are not legal advice.
"""

from __future__ import annotations

SOURCE_REGISTRY: dict[str, dict[str, object]] = {
    "startupjobs": {
        "method": "public RSS feed",
        "docs_url": "https://startup.jobs/feeds/jobs",
        "terms_note": "RSS feed; attribution to Startup Jobs is retained on every listing.",
        "requires_key": False,
        "kind": "aggregator",
    },
    "hackernews": {
        "method": "public Algolia HN Search API",
        "docs_url": "https://hn.algolia.com/api",
        "terms_note": "Public 'Who is hiring?' comments; each listing links to its HN comment.",
        "requires_key": False,
        "kind": "community",
    },
    "jobicy": {
        "method": "public JSON API",
        "docs_url": "https://github.com/Jobicy/remote-jobs-api",
        "terms_note": "Free API; credit Jobicy and keep request volume low.",
        "requires_key": False,
        "kind": "aggregator",
    },
    "remotive": {
        "method": "public JSON API",
        "docs_url": "https://github.com/remotive-com/remote-jobs-api",
        "terms_note": "Free API; credit Remotive, link back, keep request volume low; listings may lag 24h.",
        "requires_key": False,
        "kind": "aggregator",
    },
    "adzuna": {
        "method": "public Jobs Search API (one page per target country per scan)",
        "docs_url": "https://developer.adzuna.com/docs/search",
        "terms_note": (
            "Display each advert as 'Jobs by Adzuna' linked to its source listing; personal job-search use; "
            "low-volume requests with bounded retries."
        ),
        "requires_key": True,
        "kind": "aggregator",
    },
    "arbeitnow": {
        "method": "public JSON API",
        "docs_url": "https://www.arbeitnow.com/blog/job-board-api",
        "terms_note": "Free job board API; mostly European listings.",
        "requires_key": False,
        "kind": "aggregator",
    },
    "himalayas": {
        "method": "public JSON API (documented search endpoint, country=India)",
        "docs_url": "https://himalayas.app/api",
        "terms_note": (
            "Free, no key; attribute Himalayas and do not pass listings to other job boards, "
            "aggregators, Google Jobs or LinkedIn (himalayas.app/terms#api)."
        ),
        "requires_key": False,
        "kind": "aggregator",
    },
    "remoteok": {
        "method": "public JSON API",
        "docs_url": "https://remoteok.com/api",
        "terms_note": (
            "API legal notice: link back to the Remote OK listing and mention Remote OK as the "
            "source; do not use the Remote OK logo."
        ),
        "requires_key": False,
        "kind": "aggregator",
    },
    "weworkremotely": {
        "method": "public RSS feed",
        "docs_url": "https://weworkremotely.com/categories/remote-programming-jobs.rss",
        "terms_note": (
            "Public category RSS feeds; attribution retained. The RSS documentation page "
            "returned HTTP 403 to this client, so only the feeds themselves were verified."
        ),
        "requires_key": False,
        "kind": "aggregator",
    },
    "workingnomads": {
        "method": "public JSON API",
        "docs_url": "https://www.workingnomads.com/api/exposed_jobs/",
        "terms_note": "Public exposed_jobs endpoint; no separate documentation page was verified.",
        "requires_key": False,
        "kind": "aggregator",
    },
    "greenhouse": {
        "method": "public ATS posting API",
        "docs_url": "https://developers.greenhouse.io/job-board.html",
        "terms_note": "Public Job Board API for an employer's own board; requires a board token.",
        "requires_key": False,
        "kind": "ats",
    },
    "lever": {
        "method": "public ATS posting API",
        "docs_url": "https://github.com/lever/postings-api",
        "terms_note": "Public Postings API for an employer's own site name.",
        "requires_key": False,
        "kind": "ats",
    },
    "ashby": {
        "method": "public ATS posting API",
        "docs_url": "https://developers.ashbyhq.com/docs/public-job-posting-api",
        "terms_note": "Public job posting API for an employer's own job board name.",
        "requires_key": False,
        "kind": "ats",
    },
    "smartrecruiters": {
        "method": "public ATS posting API",
        "docs_url": "https://developers.smartrecruiters.com/docs/posting-api",
        "terms_note": "Public Posting API for an employer's company identifier.",
        "requires_key": False,
        "kind": "ats",
    },
    "workable": {
        "method": "public ATS careers endpoint",
        "docs_url": (
            "https://help.workable.com/hc/en-us/articles/"
            "115012771647-Using-the-Workable-API-to-create-a-careers-page"
        ),
        "terms_note": "Vendor-documented published-jobs endpoint for an account subdomain.",
        "requires_key": False,
        "kind": "ats",
    },
    "personio": {
        "method": "public ATS XML feed",
        "docs_url": "https://developer.personio.de/docs/retrieving-open-job-positions",
        "terms_note": "Vendor-documented public XML feed of open positions.",
        "requires_key": False,
        "kind": "ats",
    },
}

NOT_IMPLEMENTED_SOURCES: dict[str, str] = {
    "wellfound": (
        "No documented public jobs API verified; listings sit behind the Wellfound web app and "
        "its site terms were not verified, so no HTML adapter was built."
    ),
    "ycombinator": (
        "Work at a Startup requires a login and no documented public jobs API was found; "
        "ycombinator.com robots.txt disallows /companies?* queries. YC startups are still "
        "reached through HN 'Who is hiring?' posts and their own ATS boards."
    ),
    "jobpin": "No documented public API verified in this session.",
    "seoulstart": "No documented public API verified in this session.",
    "recruitee": (
        "Careers Site API requires a user token; per the vendor notice recorded in the README, "
        "calls without it are rejected from 10 February 2027."
    ),
    "linkedin": "Permanently excluded: no LinkedIn automation of any kind.",
    "indeed": "Permanently excluded: no Indeed automation of any kind.",
}
