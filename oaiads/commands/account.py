"""Commands: account, accounts, brand-update, negative-keywords*, spend-limit*, account-pause/activate,
api-limits, api-key-create, landing-check."""

from __future__ import annotations

import re
from datetime import date
from html.parser import HTMLParser
from urllib.parse import unquote, urlencode, urlparse, urlsplit, urlunsplit

import requests

from oaiads import api, lint
from oaiads.formatting import _die, _err, _output_json, fmt_money, print_table
from oaiads.commands.common import (
    emit, money_flag, parse_csv, parse_iso_date, print_plan, run_write,
)


# ---------------------------------------------------------------------------
# account / accounts
# ---------------------------------------------------------------------------

def cmd_account(args) -> None:
    acct = api._api_call("GET", "/ad_account")
    limits = fetch_spend_limits()
    if "_error" not in limits:
        acct["_spend_limit_windows"] = limits.get("data") or []
        acct["_daily_spend_limit"] = limits.get("daily_limit")
    else:
        acct["_spend_limit_windows_error"] = limits["_error"]
    api.account_meta(refresh=True)

    def human(a):
        review = a.get("review") or {}
        integ = (a.get("account_integrity_review") or {}).get("review") or {}
        cur = a.get("currency_code")
        print(f"Account:   {a.get('name')} ({a.get('id')})")
        print(f"URL:       {a.get('url')}   favicon: {'yes' if a.get('preview_url') else 'MISSING'}")
        print(f"Status:    {a.get('status')}   currency: {cur}   timezone: {a.get('timezone')}"
              + (f"   origin country: {a['origin_country_code']}" if a.get("origin_country_code") else ""))
        print(f"Brand review:     {review.get('status')}" + (f" — {review.get('reason')}" if review.get("reason") else ""))
        if integ:
            print(f"Integrity review: {integ.get('status')}" + (f" — {integ.get('reason')}" if integ.get("reason") else ""))
        if "negative_keywords" in a:  # removed from the public spec 2026-09; shown only if an account still returns it
            nk = a.get("negative_keywords") or []
            print(f"Negative keywords: {len(nk)}" + (f" — {', '.join(nk[:8])}{'…' if len(nk) > 8 else ''}" if nk else ""))
        wins = a.get("_spend_limit_windows")
        if a.get("_spend_limit_windows_error"):
            e = a["_spend_limit_windows_error"]
            print(f"Account spending limits: not readable with this key (HTTP {e.get('status')}: {e.get('message')}) — "
                  "they need postpaid invoice billing + billing-admin permission; use campaign daily budgets + end dates.")
        if isinstance(wins, list):
            print(f"Daily account limit: {fmt_daily_limit(a.get('_daily_spend_limit'), cur)}")
            if not wins and not a.get("_daily_spend_limit"):
                print("Date-range limits: NONE — consider daily-spend-limit-set / spend-limit-create before automating writes.")
            for w in wins:
                print(f"  {w.get('window_id')}  {w.get('start_date')} → {w.get('end_date')}  "
                      f"{fmt_money(w.get('amount_micros'), cur)}  spent "
                      f"{fmt_money(w.get('spent_micros'), cur)}  [{w.get('status')}]"
                      + (f"  {w.get('name')}" if w.get("name") else ""))
        if review.get("status") != "approved":
            _err("⚠ Account brand review is not approved — the account cannot serve ads until it is.")

    emit(acct, args, human)


def cmd_accounts(args) -> None:
    rows = api._fetch_all("/ad_accounts", max_items=args.max_items)

    def human(items):
        print_table([[a.get("id"), a.get("name"), a.get("status"), a.get("currency_code"), a.get("timezone"),
                      (a.get("review") or {}).get("status")] for a in items],
                    ["ID", "Name", "Status", "Currency", "Timezone", "Review"])
        print(f"\nLocal .env accounts: {', '.join(api.configured_accounts()) or '(none)'} — active: {api.ACTIVE_ACCOUNT}")

    emit(rows, args, human)


# ---------------------------------------------------------------------------
# brand
# ---------------------------------------------------------------------------

def cmd_brand_update(args) -> None:
    body: dict = {}
    if args.name:
        body["name"] = args.name
    if args.url:
        findings: list = []
        lint.lint_url(args.url, findings, what="url")
        if lint.report(findings):
            _die("Lint errors — fix them first.")
        body["url"] = args.url
    if args.favicon_file_id:
        body["favicon_file_id"] = args.favicon_file_id
    if not body:
        _die("ERROR: give at least one of --name, --url, --favicon-file-id.")
    run_write("POST", "/ad_account/brand", body, args,
              "Brand metadata updated — a new brand review started. Poll `account` until review.status=approved.",
              idempotent=True,
              note="Starts a NEW brand review; the account cannot serve until it is approved again.")


# ---------------------------------------------------------------------------
# negative keywords (account level — replace semantics on the API)
# ---------------------------------------------------------------------------

NEGATIVE_KEYWORDS_UNAVAILABLE = ("Account-level negative keywords are not available on this account: GET /ad_account has no "
                                 "`negative_keywords` field and POST /ad_account/negative_keywords answers 404 'Invalid URL' "
                                 "(self-serve, verified 2026-09-02). Steer context with ad-group hints instead.")


def _current_negative_keywords() -> list[str] | None:
    """None when the account resource does not expose the field at all (feature not deployed)."""
    acct = api._api_call("GET", "/ad_account")
    if "negative_keywords" not in acct:
        return None
    return list(acct.get("negative_keywords") or [])


def _write_negative_keywords(keywords: list[str], args, msg: str) -> None:
    findings: list = []
    lint.lint_negative_keywords(keywords, findings)
    if lint.report(findings):
        _die("Lint errors — fix them first.")
    if not args.confirm:
        print_plan("POST", "/ad_account/negative_keywords", {"negative_keywords": keywords}, args,
                   note="The API REPLACES the whole list with what is sent.")
        return
    resp = api._api_call("POST", "/ad_account/negative_keywords", json_body={"negative_keywords": keywords},
                         idempotent=True, soft=True)
    if isinstance(resp, dict) and "_error" in resp:
        e = resp["_error"]
        if e.get("status") == 404:
            _die(f"ERROR: HTTP 404 {e.get('message')}\n  {NEGATIVE_KEYWORDS_UNAVAILABLE}")
        _die(f"ERROR: HTTP {e.get('status')} {e.get('code') or ''}: {e.get('message')}")
    if args.json:
        _output_json(resp)
    else:
        print(msg)


def cmd_negative_keywords(args) -> None:
    kws = _current_negative_keywords()
    if kws is None:
        if args.json:
            _output_json({"available": False, "negative_keywords": None, "note": NEGATIVE_KEYWORDS_UNAVAILABLE})
        else:
            print(NEGATIVE_KEYWORDS_UNAVAILABLE)
        return
    emit(kws, args, lambda k: print("\n".join(k) if k else "(no negative keywords)"))


def cmd_negative_keywords_set(args) -> None:
    kws = parse_csv(args.keywords)
    if args.keywords_file:
        with open(args.keywords_file, encoding="utf-8") as f:
            kws += [line.strip() for line in f if line.strip() and not line.startswith("#")]
    _write_negative_keywords(kws, args, f"Negative keywords replaced ({len(kws)}).")


def cmd_negative_keywords_add(args) -> None:
    current = _current_negative_keywords()
    if current is None:
        _die(f"ERROR: {NEGATIVE_KEYWORDS_UNAVAILABLE}")
    new = [k for k in parse_csv(args.keywords) if k not in current]
    if not new:
        print("Nothing to add — all keywords already present.")
        return
    _write_negative_keywords(current + new, args, f"Added {len(new)} negative keyword(s); total {len(current) + len(new)}.")


def cmd_negative_keywords_remove(args) -> None:
    current = _current_negative_keywords()
    if current is None:
        _die(f"ERROR: {NEGATIVE_KEYWORDS_UNAVAILABLE}")
    drop = set(parse_csv(args.keywords))
    remaining = [k for k in current if k not in drop]
    if len(remaining) == len(current):
        print("Nothing to remove — none of the keywords are present.")
        return
    _write_negative_keywords(remaining, args, f"Removed {len(current) - len(remaining)}; total {len(remaining)}.")


# ---------------------------------------------------------------------------
# spend limit windows — the account-level safety fuse
# ---------------------------------------------------------------------------

SPEND_LIMIT_FALLBACK = ("Account spending limits are not available with this key/account. They need postpaid invoice "
                        "billing AND permission to manage billing (reads included) — live 2026-09-24 a self-serve API key got "
                        "403 'Only ad account admins can perform this action' (before 2026-09-09: 404 'Invalid URL'). Fallback "
                        "fuse: campaign daily budgets (spend can reach 2× on a day) + campaign end_time, and `pulse` to watch spend.")


def spend_limits_unavailable(err: dict) -> bool:
    """404 (not deployed) or 403 (not an admin / not postpaid invoice billing) — both mean 'no account cap via API'."""
    return err.get("status") in (403, 404)


def fetch_spend_limits() -> dict:
    """GET /ad_account/spend_limit_windows as {data, daily_limit, revision, …}; soft (may carry `_error`)."""
    data = api._api_call("GET", "/ad_account/spend_limit_windows", soft=True)
    if isinstance(data, list):  # defensive: older shape was a bare list
        return {"data": data}
    return data if isinstance(data, dict) else {}


def fmt_daily_limit(d: dict | None, cur: str | None) -> str:
    if not d:
        return "none"
    txt = (f"{fmt_money(d.get('amount_micros'), cur)}/day from {d.get('start_date')}"
           f"{' until ' + str(d.get('end_date')) + ' (excl.)' if d.get('end_date') else ', no end date'} [{d.get('status')}]")
    if d.get("spent_micros") is not None:
        txt += f" — today spent {fmt_money(d.get('spent_micros'), cur)}, remaining {fmt_money(d.get('remaining_micros'), cur)}"
    return txt


def cmd_spend_limits(args) -> None:
    data = fetch_spend_limits()
    if "_error" in data:
        e = data["_error"]
        if spend_limits_unavailable(e):
            if args.json:
                _output_json({"available": False, "error": e, "fallback": SPEND_LIMIT_FALLBACK})
            else:
                _err(f"⚠ HTTP {e.get('status')}: {e.get('message')}")
                print(SPEND_LIMIT_FALLBACK)
            return
        _die(f"ERROR: HTTP {e.get('status')} {e.get('code') or ''}: {e.get('message')}")
    cur = api.account_currency()

    def human(d):
        items = d.get("data") or []
        print(f"Daily limit: {fmt_daily_limit(d.get('daily_limit'), cur)}")
        if d.get("daily_limit") is None:
            print(f"  can create: {'yes' if d.get('can_create_daily_limit') else 'no'}"
                  + (f", earliest start {d.get('earliest_daily_start_date')}" if d.get("earliest_daily_start_date") else "")
                  + " — daily-spend-limit-set")
        print(f"Revision: {d.get('revision', 0)} (expected_revision for daily-limit changes)"
              + (f"; date-range limits may start from {d['earliest_dated_start_date']}" if d.get("earliest_dated_start_date") else ""))
        if not items:
            print("Date-range limits: none (spend-limit-create; start inclusive, end exclusive).")
            return
        print("Date-range limits:")
        print_table([[w.get("window_id"), w.get("start_date"), w.get("end_date"), fmt_money(w.get("amount_micros"), cur),
                      fmt_money(w.get("spent_micros"), cur), w.get("status"), w.get("name") or "",
                      "yes" if w.get("can_edit") else "no", "yes" if w.get("can_delete") else "no"]
                     for w in items],
                    ["Window", "Start", "End (excl.)", "Limit", "Spent", "Status", "Name", "Editable", "Deletable"])

    emit(data, args, human)


def _window_body(args, create: bool) -> dict:
    body: dict = {}
    if args.start:
        body["start_date"] = parse_iso_date(args.start, "--start").isoformat()
    if args.end:
        body["end_date"] = parse_iso_date(args.end, "--end").isoformat()
    if args.amount is not None:
        body["amount_micros"] = money_flag(args.amount, "--amount", minimum_micros=0)
    if args.name is not None:
        body["name"] = args.name
    if getattr(args, "io_id", None) is not None:
        body["io_id"] = args.io_id
    if create:
        for k in ("start_date", "end_date", "amount_micros"):
            if k not in body:
                _die(f"ERROR: --start, --end and --amount are required (missing {k}).")
    if "start_date" in body and "end_date" in body and body["end_date"] <= body["start_date"]:
        _die("ERROR: --end must be after --start (end date is exclusive).")
    if "end_date" in body and body["end_date"] <= date.today().isoformat():
        _err("⚠ --end is not in the future — the window would already be over.")
    return body


def cmd_spend_limit_create(args) -> None:
    body = _window_body(args, create=True)
    run_write("POST", "/ad_account/spend_limit_windows", body, args,
              lambda: f"Spend limit window created: {body['start_date']} → {body['end_date']} "
                      f"{fmt_money(body['amount_micros'], api.account_currency())}.", idempotent=True)


def cmd_spend_limit_update(args) -> None:
    body = _window_body(args, create=False)
    if not body:
        _die("ERROR: nothing to update.")
    run_write("POST", f"/ad_account/spend_limit_windows/{args.window_id}", body, args,
              f"Spend limit window {args.window_id} updated.", idempotent=True)


def cmd_spend_limit_delete(args) -> None:
    run_write("POST", f"/ad_account/spend_limit_windows/{args.window_id}/delete", None, args,
              f"Spend limit window {args.window_id} deleted — the account has one fewer spend cap.",
              idempotent=True, note="Removes a spend cap. Make sure another guard exists.")


# ---------------------------------------------------------------------------
# daily account spending limit (2026-09-09) — renews at midnight in the account timezone
# ---------------------------------------------------------------------------

def _current_revision(args) -> int:
    """expected_revision: the flag, else the `revision` of a fresh list read (0 when the field is absent)."""
    if args.expected_revision is not None:
        return int(args.expected_revision)
    data = fetch_spend_limits()
    if "_error" in data:
        e = data["_error"]
        _die(f"ERROR: cannot read the current spending-limit revision — HTTP {e.get('status')}: {e.get('message')}"
             + (f"\n  {SPEND_LIMIT_FALLBACK}" if spend_limits_unavailable(e) else ""))
    return int(data.get("revision") or 0)


DAILY_MUTATION_NOTE = ("Daily-limit writes are guarded by expected_revision: 409 = stale revision (re-read with spend-limits); "
                       "503 = the change may have landed — re-read before retrying (never auto-retried).")


def cmd_daily_spend_limit_set(args) -> None:
    body: dict = {"amount_micros": money_flag(args.amount, "--amount", minimum_micros=0),
                  "expected_revision": _current_revision(args)}
    if args.start:
        body["start_date"] = parse_iso_date(args.start, "--start").isoformat()
        if body["start_date"] <= date.today().isoformat():
            _err("⚠ a NEW daily limit starts tomorrow at the earliest (earliest_daily_start_date in spend-limits).")
    if args.no_end:
        body["end_date"] = None
    elif args.end:
        body["end_date"] = parse_iso_date(args.end, "--end").isoformat()
        if body.get("start_date") and body["end_date"] <= body["start_date"]:
            _die("ERROR: --end must be after --start (end date is exclusive).")
    run_write("POST", "/ad_account/daily_spend_limit", body, args,
              lambda: f"Daily spending limit saved: {fmt_money(body['amount_micros'], api.account_currency())}/day.",
              note=DAILY_MUTATION_NOTE + " Omit --start when editing (an existing start date cannot change); "
                                         "--no-end clears the end date.")


def cmd_daily_spend_limit_delete(args) -> None:
    body = {"expected_revision": _current_revision(args)}
    run_write("POST", "/ad_account/daily_spend_limit/delete", body, args,
              "Daily spending limit removed — the account has one fewer spend cap.",
              note="Removes the daily account cap (date-range limits stay). " + DAILY_MUTATION_NOTE)


# ---------------------------------------------------------------------------
# account state
# ---------------------------------------------------------------------------

def cmd_account_pause(args) -> None:
    run_write("POST", "/ad_account/pause", None, args, "Ad account paused — nothing delivers.", idempotent=True)


def cmd_account_activate(args) -> None:
    run_write("POST", "/ad_account/activate", None, args, "Ad account activated.", idempotent=True,
              note="Re-enables delivery for every active campaign in the account.")


# ---------------------------------------------------------------------------
# api-limits / api-key-create
# ---------------------------------------------------------------------------

def cmd_api_limits(args) -> None:
    snap = api.budget_snapshot()
    snap["account"] = api.ACTIVE_ACCOUNT
    snap["documented"] = {
        "per_endpoint_per_minute": api.RATE_LIMIT_PER_ENDPOINT,
        "overall_per_minute": api.RATE_LIMIT_OVERALL,
        "scope": "per ad account AND per IP address",
        "bulk_job_creates": f"{api.BULK_CREATE_LIMIT} per {api.BULK_CREATE_WINDOW_SECS}s per ad account",
    }

    def human(s):
        print(f"Account '{s['account']}' — local sliding-window usage (last {s['window_secs']} s):")
        print(f"  overall: {s['overall_calls']} / {s['overall_limit']} (pacing starts at {int(s['soft_factor'] * 100)} %)")
        for fam, n in sorted(s["per_endpoint_calls"].items(), key=lambda x: -x[1]):
            print(f"  {n:4d} / {s['per_endpoint_limit']}  {fam}")
        print("Documented: 600 req/min per endpoint, 1 200 req/min overall (account AND IP); "
              "bulk job creates 10 / 10 s. Usage is not exposed by the API — this is the CLI's own count.")

    emit(snap, args, human)


def cmd_api_key_create(args) -> None:
    body = {"key_name": args.name} if args.name else {}
    if not args.confirm:
        print_plan("POST", "/api_keys", body, args,
                   note="Creates a NEW API key scoped to this ad account. The key is shown once.")
        return
    resp = api._api_call("POST", "/api_keys", json_body=body, idempotent=False)
    if args.json:
        _output_json(resp)
    else:
        print(f"New API key created (organization {resp.get('api_organization_id')}, "
              f"service account {resp.get('service_account_id')}).")
        print(f"API key (shown ONCE — store it in .env / a secret manager now):\n{resp.get('api_key')}")
    _err("⚠ Never commit this key. Revoke unused keys in Ads Manager → Settings.")


# ---------------------------------------------------------------------------
# landing-check — the cheapest fix for the most common review rejection
# ---------------------------------------------------------------------------

# OAI-AdsBot must be allowed (it reviews the landing page and feeds relevance);
# OAI-SearchBot is recommended; '*' rules apply to both when no specific group exists.
_CRAWLER_UAS = ("OAI-AdsBot", "OAI-SearchBot", "*")
_BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36"
# Best-effort imitation of the reviewer's crawler UA string (the exact string is not published).
_BOT_UA = "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; OAI-AdsBot/1.0; +https://openai.com/bots"
OPPREF_PROBE = "oaiads-test123"
_CHALLENGE_RE = re.compile(r"captcha|cf-challenge|just a moment")


def oppref_survives(final_url: str, probe: str = OPPREF_PROBE) -> bool:
    """True when the click-attribution param is still in the URL after redirects/routing."""
    q = urlparse(final_url).query
    return any(p.split("=", 1) == ["oppref", probe] for p in q.split("&") if p)


def oppref_probe_url(url: str, probe: str = OPPREF_PROBE) -> str:
    """Append the attribution probe to the query, before any fragment."""
    parts = urlsplit(url)
    query = parts.query + ("&" if parts.query else "") + urlencode({"oppref": probe})
    return urlunsplit(parts._replace(query=query))


# Best-effort HTML discovery: duplicate attributes and <noscript> meta may
# differ from browsers; implicit head recovery and resource ordering are not modeled.
class _CSPMetaParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.policies = []
        self.in_head = False
        self.template_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag == "template":
            self.template_depth += 1
        if self.template_depth:
            return
        if tag == "head":
            self.in_head = True
        elif tag == "body":
            self.in_head = False
        if tag != "meta" or not self.in_head:
            return
        attrs = dict(attrs)
        if (attrs.get("http-equiv") or "").strip().lower() == "content-security-policy":
            self.policies.append(("meta", attrs.get("content") or ""))

    def handle_endtag(self, tag):
        if tag == "template":
            self.template_depth = max(0, self.template_depth - 1)
        elif tag == "head" and not self.template_depth:
            self.in_head = False


def _csp_path_matches(source_path: str, target_path: str) -> bool:
    # CSP splits before decoding: %2F is part of a segment, not a separator.
    source = [unquote(p) for p in source_path.split("/")]
    target = [unquote(p) for p in target_path.split("/")]
    return target[:len(source) - 1] == source[:-1] if source_path.endswith("/") else source == target


def _csp_source_allows(source: str, target: str, page_url: str, known_path: bool = True) -> bool | str:
    """Match HTTPS Pixel URLs; return 'conditional' for uncertain path grants.

    Static advisory, not a browser CSP implementation: no nonce/hash validation,
    redirects or JS execution. Meta policies are not applied in resource order;
    directives such as sandbox and implicit HTML head recovery are not modeled.
    """
    if any(char.isspace() and char not in "\t\n\f\r " for char in source):
        return False
    url = urlsplit(target)
    keyword = source.lower()  # never normalize path or nonce/hash payloads
    if keyword in ("*", "https:", "http:"):
        return True  # http: upgrades to https; ws:/wss: do not cover https in Chromium (checked in a browser)
    if keyword == "'self'":
        try:
            page = urlsplit(page_url)
            page_port = page.port if page.port is not None else (443 if page.scheme == "https" else 80)
            target_port = url.port if url.port is not None else 443
            same_origin = (page.scheme, page.hostname, page_port) == (url.scheme, url.hostname, target_port)
            upgraded = (page.scheme == "http" and url.scheme == "https" and page.hostname == url.hostname
                        and (page_port == target_port or (page_port == 80 and target_port == 443)))
            return same_origin or upgraded
        except ValueError:
            return False
    if source.startswith("'"):
        return False
    authority = source.split("://", 1)[-1].split("/", 1)[0]
    if ":" in authority and not re.fullmatch(r"[0-9]+|\*", authority.rsplit(":", 1)[1]):
        return False  # urlsplit accepts an empty port; CSP does not
    try:
        host_source = urlsplit(source if "://" in source else "https://" + source)
        if host_source.username is not None or host_source.query or host_source.fragment:
            return False
        if host_source.scheme not in ("http", "https") or not host_source.hostname:
            return False
        host = host_source.hostname.lower()
        if not (url.hostname == host or host == "*" or
                (host.startswith("*.") and url.hostname.endswith(host[1:]))):
            return False
        wildcard_port = host_source.netloc.endswith(":*")
        port = None if wildcard_port else host_source.port
        if not wildcard_port and port not in (None, 443) and not (host_source.scheme == "http" and port == 80):
            return False
    except ValueError:
        return False  # malformed source expressions cannot grant access
    path = host_source.path
    if not path or path == "/":
        return True
    if known_path and _csp_path_matches(path, url.path):
        return True
    return "conditional"  # matching host, but actual path coverage needs browser verification


class _PixelScriptParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = False
        self.inline_script = False
        self.script_text = []

    def handle_starttag(self, tag, attrs):
        if tag != "script":
            return
        attrs = dict(attrs)
        src = attrs.get("src") or ""
        if src:
            url = urlsplit(src)
            if url.scheme in ("", "http", "https") and url.hostname == "bzrcdn.openai.com":
                self.found = True
        self.inline_script = "src" not in attrs
        self.script_text = []

    def handle_data(self, data):
        if self.inline_script:
            self.script_text.append(data)

    def handle_endtag(self, tag):
        if tag == "script":
            text = "".join(self.script_text)
            if re.search(r"\boaiq\s*\(|https://bzrcdn\.openai\.com/sdk/oaiq\.min\.js", text):
                self.found = True
            self.inline_script = False
            self.script_text = []


def _pixel_in_source(html: str) -> bool:
    parser = _PixelScriptParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        pass  # remote markup/URLs must never break the landing check; keep what was found before
    return parser.found


def _is_html(content_type: str) -> bool:
    return content_type.split(";", 1)[0].strip().lower() in ("text/html", "application/xhtml+xml")


def csp_pixel_findings(headers=None, html: str = "", page_url: str = "") -> tuple[list, list, str | None]:
    """Return (per-policy summary, findings, meta parse error), entirely offline."""
    policies = []
    for key, value in (headers or {}).items():
        source = {"content-security-policy": "header",
                  "content-security-policy-report-only": "report-only"}.get(key.lower())
        if source:
            policies.extend((source, policy.strip("\t\n\f\r ")) for policy in value.split(",") if policy.strip("\t\n\f\r "))
    parser = _CSPMetaParser()
    meta_error = None
    try:
        parser.feed(html)
        parser.close()
    except Exception as e:
        # Remote markup must never abort landing-check, even on HTMLParser's
        # AssertionError/NotImplementedError paths. Keep headers and parsed metas.
        meta_error = f"{type(e).__name__}: {str(e)[:160]}"
    policies.extend(parser.policies)
    capabilities = {
        "script": (("script-src-elem", "script-src", "default-src"), "https://bzrcdn.openai.com/sdk/oaiq.min.js",
                   "the SDK source is not allowed"),
        "connect_events": (("connect-src", "default-src"), "https://bzr.openai.com/v1/sdk/events", "Pixel event delivery via fetch/sendBeacon is restricted"),
        "connect_config": (("connect-src", "default-src"), "https://bzrcdn.openai.com/", "Pixel configuration requests are restricted"),
        "img": (("img-src", "default-src"), "https://bzr.openai.com/v1/sdk/events", "the Pixel image request fallback is restricted"),
    }
    summary, findings = [], []
    blocked, conditional = {}, {}
    for source, policy in policies:
        directives = {}
        for directive in policy.split(";"):
            tokens = re.findall(r"[^\t\n\f\r ]+", directive)
            if tokens:
                directives.setdefault(tokens[0].lower(), tokens[1:])  # first occurrence wins
        allowed = {}
        kind = "report-only" if source == "report-only" else "enforced"
        for capability, (fallback, target, _) in capabilities.items():
            name = next((name for name in fallback if name in directives), None)
            expressions = [expr for expr in directives.get(name, [])
                           if not any(char.isspace() and char not in "\t\n\f\r " for char in expr)]
            grants = [_csp_source_allows(expr, target, page_url, known_path=capability != "connect_config")
                      for expr in expressions]
            reason = None
            if capability == "script" and any(expr.lower() == "'strict-dynamic'" for expr in expressions):
                reason = "uses 'strict-dynamic': host allowlists are ignored; the SDK must be loaded by a nonced/hashed script"
            elif name is None or any(grant is True for grant in grants):
                allowed[capability] = True
            elif capability == "script" and any(re.match(r"^'(?:nonce|sha256|sha384|sha512)-[^']+'$", expr, re.I) for expr in expressions):
                reason = ("relies on nonces/hashes; make sure the Pixel loader and SDK script carry the nonce "
                          "(or allow https://bzrcdn.openai.com); hash authorization must also be verified in the browser")
            elif "conditional" in grants:
                reason = "has a path-restricted source, verify the actual request URL in the browser console"
            else:
                allowed[capability] = False
                blocked.setdefault((kind, capability), set()).add(name)
            if reason:
                allowed[capability] = "conditional"
                conditional.setdefault((kind, capability, reason), set()).add(name)
        summary.append({"source": source, "allowed": allowed})
    pixel_visible = _pixel_in_source(html)
    if (blocked or conditional or meta_error) and not pixel_visible:
        findings.append(("info", "Pixel not found in the page source (it may be loaded via a tag manager): "
                         "CSP findings below matter only if you use the Measurement Pixel."))
    for (kind, capability), names in blocked.items():
        _, target, consequence = capabilities[capability]
        origin = "https://" + urlsplit(target).netloc
        prefix = "CSP report-only (not enforced) would block" if kind == "report-only" else "CSP blocks"
        advice = " Use a nonce/hash or allow this source; do not add 'unsafe-inline'." if capability == "script" else " Allow this source if needed."
        findings.append(("warn" if pixel_visible and kind == "enforced" else "info",
                         f"{prefix} the OpenAI Measurement Pixel: {', '.join(sorted(names))} does not allow {origin} — {consequence}.{advice}"))
    for (kind, capability, reason), names in conditional.items():
        findings.append(("info", f"CSP ({kind}{', not enforced' if kind == 'report-only' else ''}), {capability}: "
                         f"{', '.join(sorted(names))} {reason}; static check is conditional."))
    if meta_error:
        findings.append(("info", f"CSP meta parsing incomplete ({meta_error}); header policies and other landing checks still evaluated."))
    return summary, findings, meta_error


def cmd_landing_check(args) -> None:
    """Local reachability + WAF + robots + favicon + oppref + CSP check for a landing page."""
    url = args.url
    findings: list = []
    lint.lint_url(url, findings)
    result: dict = {"url": url, "checks": {}}
    parsed = urlparse(url)
    checks = result["checks"]

    def get(u, ua, **kw):
        return requests.get(u, headers={"User-Agent": ua}, timeout=20, allow_redirects=True, **kw)

    # 1) browser view + favicon
    html = ""
    try:
        r = get(url, _BROWSER_UA)
        checks["status"] = r.status_code
        checks["final_url"] = r.url
        checks["content_type"] = r.headers.get("Content-Type", "")
        if r.status_code >= 400:
            findings.append(("error", f"landing page returned HTTP {r.status_code} (review reason crawler_{r.status_code})."))
        if "text/html" not in checks["content_type"]:
            findings.append(("warn", f"content-type is {checks['content_type'] or 'unknown'} — reviewers expect an HTML page (unsupported_content_type)."))
        checks["pixel_in_source"] = _pixel_in_source(r.text)
        checks["csp"], csp_findings, meta_error = csp_pixel_findings(r.headers, r.text, r.url)
        if meta_error:
            checks["csp_meta_error"] = meta_error
        findings.extend(csp_findings)
        html = r.text[:400_000].lower()
        has_favicon = bool(re.search(r'<link[^>]+rel=["\'](?:shortcut )?icon', html))
        checks["favicon_link"] = has_favicon
        if not has_favicon:
            fav = get(f"{parsed.scheme}://{parsed.netloc}/favicon.ico", _BROWSER_UA)
            has_favicon = fav.status_code == 200
            checks["favicon_ico"] = fav.status_code
        if not has_favicon:
            findings.append(("warn", "no favicon found — `missing_favicon` is a documented review reason (account favicon: image-upload --purpose account_favicon + brand-update)."))
        if _CHALLENGE_RE.search(html):
            findings.append(("warn", "page looks like a bot challenge/captcha (crawler_captcha)."))
        if re.search(r'<meta[^>]+name=["\']robots["\'][^>]+noindex', html):
            findings.append(("warn", "meta robots noindex present — the reviewer's crawler may skip the page."))
    except requests.RequestException as e:
        findings.append(("error", f"landing page not reachable: {str(e)[:160]} (crawl_failed)."))

    # 2) bot view — WAF/CDN/anti-bot layers (Cloudflare, Akamai, rate limiting) often 403/429 crawlers
    try:
        rb = get(url, _BOT_UA)
        checks["bot_status"] = rb.status_code
        if rb.status_code in (401, 403, 429, 503) and checks.get("status", 0) < 400:
            findings.append(("error", f"a crawler-like User-Agent gets HTTP {rb.status_code} while a browser gets {checks['status']} — "
                                      "WAF/CDN/anti-bot blocks OAI-AdsBot; allow it (crawler_bot_blocked)."))
        elif re.search(r"captcha|cf-challenge|just a moment|access denied", rb.text[:200_000].lower()) and "captcha" not in html:
            findings.append(("error", "the crawler-like User-Agent hits a challenge page — allow OAI-AdsBot in the WAF/CDN."))
    except requests.RequestException as e:
        checks["bot_status"] = None
        findings.append(("warn", f"bot-UA request failed: {str(e)[:120]}"))

    # 3) oppref — OpenAI appends ?oppref=<click ref>; redirects/routing must keep it for attribution
    try:
        ro = get(oppref_probe_url(url), _BROWSER_UA)
        checks["oppref_status"] = ro.status_code
        checks["oppref_final_url"] = ro.url
        checks["oppref_survives"] = oppref_survives(ro.url)
        if ro.status_code >= 400 and 0 < checks.get("status", 0) < 400:
            findings.append(("error", f"the test request with ?oppref= returned HTTP {ro.status_code} while the clean URL returned {checks['status']} — "
                                      "ad clicks always carry ?oppref=…, so check WAF rules / query-parameter handling."))
        if _CHALLENGE_RE.search(ro.text[:400_000].lower()) and not _CHALLENGE_RE.search(html):
            findings.append(("warn", "the response to the ?oppref= test request contains captcha/challenge text that the clean page does not — "
                                     f"open {oppref_probe_url(url)} in a browser and check."))
        if _is_html(checks.get("content_type", "")) and not _is_html(ro.headers.get("Content-Type", "")):
            findings.append(("warn", "the oppref probe returns non-HTML while the clean page is HTML — "
                                     "ad clicks may not reach the landing page; check WAF rules / query-param handling."))
        if not checks["oppref_survives"]:
            findings.append(("error", "the oppref query parameter is stripped by a redirect/router — the Pixel cannot store the click "
                                      "reference (__oppref cookie) and click attribution is silently lost. Preserve query params on "
                                      "www/https/locale/consent redirects."))
    except requests.RequestException as e:
        checks["oppref_status"] = None
        checks["oppref_survives"] = None
        findings.append(("warn", f"oppref probe request failed ({str(e)[:160]}) — attribution check inconclusive."))

    # 4) robots.txt
    try:
        rr = get(f"{parsed.scheme}://{parsed.netloc}/robots.txt", _BROWSER_UA)
        checks["robots_status"] = rr.status_code
        if rr.status_code == 200:
            blocked = _robots_blocks(rr.text, parsed.path or "/")
            checks["robots_blocks"] = blocked
            for ua in blocked:
                level = "warn" if ua == "OAI-SearchBot" else "error"
                findings.append((level, f"robots.txt disallows '{ua}' for this path — review reason robots_txt / crawler_bot_blocked"
                                        + (" (OAI-AdsBot is MANDATORY for ads)." if ua in ("OAI-AdsBot", "*") else " (recommended for relevance).")))
    except requests.RequestException:
        checks["robots_status"] = None

    result["findings"] = [{"level": lvl, "message": m} for lvl, m in findings]
    if args.json:
        _output_json(result)
    else:
        print(f"Landing check: {url}")
        for k, v in checks.items():
            print(f"  {k}: {v}")
        if not findings and checks.get("oppref_survives") is True:
            print("✅ No issues found (reachable for browser and bot UA, HTML, favicon present, oppref survives, robots ok).")
        else:
            lint.report(findings, strict=False)
        if checks.get("robots_blocks") or checks.get("robots_status") != 200:
            print("Recommended robots.txt:\n  User-agent: OAI-AdsBot\n  Allow: /\n  User-agent: OAI-SearchBot\n  Allow: /")


def _robots_blocks(text: str, path: str) -> list[str]:
    """Which of the relevant UA tokens are disallowed for `path` (specific group wins over '*')."""
    groups: dict[str, list[str]] = {}
    current: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#")[0].strip()
        if not line or ":" not in line:
            continue
        key, val = [p.strip() for p in line.split(":", 1)]
        key = key.lower()
        if key == "user-agent":
            if current and any(groups.get(c) for c in current):
                current = []
            current.append(val)
            groups.setdefault(val, [])
        elif key in ("disallow", "allow") and current:
            for ua in current:
                groups.setdefault(ua, []).append((key, val))

    def rules_for(ua: str):
        for g, r in groups.items():
            if g.lower() == ua.lower():
                return r
        return None

    def blocked_by(rules, p: str) -> bool:
        best = None  # longest matching rule wins; allow beats disallow on ties
        for kind, pattern in rules:
            if not pattern:
                continue
            prefix = pattern.rstrip("*").rstrip("$")
            if p.startswith(prefix):
                if best is None or len(prefix) > len(best[1]) or (len(prefix) == len(best[1]) and kind == "allow"):
                    best = (kind, prefix)
        return best is not None and best[0] == "disallow"

    blocked = []
    star = rules_for("*")
    for ua in _CRAWLER_UAS:
        rules = rules_for(ua)
        if ua != "*" and rules is None:
            continue  # falls under '*', reported once there
        if rules is None:
            continue
        if blocked_by(rules, path):
            blocked.append(ua)
    return blocked
