"""Command wiring tests through the real argparse parser with a faked API layer (offline)."""

import json

import pytest

from oaiads import api
from oaiads.cli import build_parser


@pytest.fixture
def fake_api(monkeypatch):
    """Replace api._api_call: record calls, answer from a dict of path → response (or list queue)."""
    calls = []
    answers = {}

    def _call(method, path, params=None, json_body=None, files=None, data=None, extra_headers=None,
              idempotent=False, idempotency_key=None, timeout=60, soft=False, _attempt=0):
        calls.append({"method": method, "path": path, "params": params, "json": json_body,
                      "idempotency_key": idempotency_key, "idempotent": idempotent, "soft": soft, "data": data})
        key = f"{method} {path}"
        if key in answers:
            val = answers[key]
            return val.pop(0) if isinstance(val, list) else val
        for k, v in answers.items():
            if k.endswith("*") and key.startswith(k[:-1]):
                return v
        return {}

    monkeypatch.setattr(api, "_api_call", _call)

    def _meta(refresh=False):
        calls.append({"method": "META", "path": "/ad_account", "params": None, "json": None,
                      "idempotency_key": None, "idempotent": False, "soft": True, "data": None})
        return {"id": "adacct_1", "currency_code": "USD", "timezone": "Europe/Prague"}

    monkeypatch.setattr(api, "account_meta", _meta)
    return calls, answers


def run(argv):
    args = build_parser().parse_args(argv)
    api.set_account(args.account)
    args.func(args)
    return args


def writes(calls):
    return [c for c in calls if c["method"] not in ("GET", "META")]


# ---------------------------------------------------------------------------
# Campaigns
# ---------------------------------------------------------------------------

def test_campaign_create_dry_run_sends_nothing_and_prints_plan(fake_api, capsys):
    calls, _ = fake_api
    run(["campaign-create", "--name", "Spring launch", "--lifetime-budget", "250", "--countries", "cz,sk",
         "--bidding-type", "clicks", "--json"])
    assert not calls
    out = json.loads(capsys.readouterr().out)
    assert out["executed"] is False
    body = out["plan"]["body"]
    assert body["status"] == "paused"
    assert body["budget"] == {"lifetime_spend_limit_micros": 250_000_000}
    assert body["targeting"]["locations"]["countries"] == ["CZ", "SK"]
    assert body["bidding_type"] == "clicks"


def test_campaign_create_confirm_posts_with_idempotency(fake_api):
    calls, answers = fake_api
    answers["POST /campaigns"] = {"id": "cmpn_1", "name": "X", "status": "paused", "bidding_type": "impressions"}
    run(["campaign-create", "--name", "Spring launch", "--daily-budget", "20", "--confirm"])
    w = writes(calls)
    assert len(w) == 1 and w[0]["path"] == "/campaigns"
    assert w[0]["json"]["budget"] == {"daily_spend_limit_micros": 20_000_000}
    assert w[0]["idempotency_key"].startswith("oaiads-")


def test_campaign_create_budget_below_minimum_blocked(fake_api, capsys):
    calls, _ = fake_api
    with pytest.raises(SystemExit):
        run(["campaign-create", "--name", "Spring launch", "--lifetime-budget", "0.5", "--confirm"])
    assert not calls


def test_campaign_create_ocpc_requires_event_setting(fake_api, capsys):
    with pytest.raises(SystemExit):
        run(["campaign-create", "--name", "Spring launch", "--lifetime-budget", "5", "--bidding-type", "conversions"])
    assert "conversion-event-setting-id" in capsys.readouterr().err


def test_campaign_create_event_setting_on_cpc_is_a_reporting_link(fake_api, capsys):
    run(["campaign-create", "--name", "Spring launch", "--daily-budget", "20", "--bidding-type", "clicks",
         "--conversion-event-setting-id", "ces_1,ces_2", "--json"])
    body = json.loads(capsys.readouterr().out)["plan"]["body"]
    assert body["bidding_type"] == "clicks" and body["conversion_event_setting_ids"] == ["ces_1", "ces_2"]


def test_campaign_create_without_event_setting_warns(fake_api, capsys):
    run(["campaign-create", "--name", "Spring launch", "--daily-budget", "20", "--bidding-type", "clicks"])
    assert "No conversion event setting linked" in capsys.readouterr().err


def test_conversion_check_flags_unlinked_campaigns(fake_api, capsys):
    _, answers = fake_api
    answers["GET /conversions/pixels"] = {"data": [{"id": "clidsrc_1", "pixel_id": "px1", "name": "Web"}]}
    answers["GET /conversions/event_settings"] = {"data": [{"id": "ces_1", "event_type": "order_created", "name": "Purchases", "archived": False, "sources": [], "campaigns": []}]}
    answers["GET /campaigns"] = {"data": [{"id": "c1", "name": "Linked", "status": "active", "conversion_event_setting_ids": ["ces_1"]},
                                          {"id": "c2", "name": "Unlinked", "status": "active", "conversion_event_setting_ids": []}], "has_more": False}
    run(["conversion-check", "--json"])
    out = json.loads(capsys.readouterr().out)
    msgs = " ".join(f["message"] for f in out["findings"])
    assert "c2" in msgs and "c1" not in msgs


def test_conversion_check_gated_pixels(fake_api, capsys):
    _, answers = fake_api
    answers["GET /conversions/pixels"] = {"_error": {"status": 404, "message": "Not found"}}
    answers["GET /conversions/event_settings"] = {"data": []}
    answers["GET /campaigns"] = {"data": [], "has_more": False}
    run(["conversion-check", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["errors"]["pixels"].startswith("HTTP 404")
    assert any("no conversion event settings" in f["message"] for f in out["findings"])


def test_campaign_update_merges_targeting_ids_only(fake_api):
    calls, answers = fake_api
    answers["GET /campaigns/cmpn_1"] = {"id": "cmpn_1", "targeting": {"locations": {"include": [
        {"id": "2000043", "name": "California", "type": "region", "country_code": "US"}]}}}
    run(["campaign-update", "--campaign-id", "cmpn_1", "--countries", "CZ", "--confirm"])
    body = writes(calls)[0]["json"]
    assert body["targeting"]["locations"]["include"] == [{"id": "2000043"}]
    assert body["targeting"]["locations"]["countries"] == ["CZ"]


def test_campaign_archive_refuses_active_without_force(fake_api, capsys):
    calls, answers = fake_api
    answers["GET /campaigns/cmpn_1"] = {"id": "cmpn_1", "status": "active", "name": "Live"}
    with pytest.raises(SystemExit):
        run(["campaign-archive", "--campaign-id", "cmpn_1", "--confirm"])
    assert not writes(calls)
    assert "refusing to archive" in capsys.readouterr().err


def test_campaign_archive_paused_with_confirm(fake_api):
    calls, answers = fake_api
    answers["GET /campaigns/cmpn_1"] = {"id": "cmpn_1", "status": "paused", "name": "Old"}
    run(["campaign-archive", "--campaign-id", "cmpn_1", "--confirm"])
    assert writes(calls)[0]["path"] == "/campaigns/cmpn_1/archive"


def test_campaign_activate_dry_run_makes_no_call(fake_api, capsys):
    calls, _ = fake_api
    run(["campaign-activate", "--campaign-id", "cmpn_1"])
    assert not calls
    assert "starts delivery" in capsys.readouterr().out


def test_campaigns_hide_archived_by_default(fake_api, capsys):
    calls, answers = fake_api
    answers["GET /campaigns"] = {"data": [{"id": "a", "status": "active", "name": "A", "budget": {}},
                                          {"id": "b", "status": "archived", "name": "B", "budget": {}}], "has_more": False}
    run(["campaigns", "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in rows] == ["a"]


# ---------------------------------------------------------------------------
# Ad groups
# ---------------------------------------------------------------------------

def test_adgroup_create_infers_billing_and_converts_cpm(fake_api, capsys):
    calls, answers = fake_api
    answers["GET /campaigns/cmpn_1"] = {"id": "cmpn_1", "bidding_type": "impressions"}
    run(["adgroup-create", "--campaign-id", "cmpn_1", "--name", "US English", "--max-cpm", "60",
         "--hints", "productivity, team collaboration", "--json"])
    out = json.loads(capsys.readouterr().out)
    bc = out["plan"]["body"]["bidding_config"]
    assert bc == {"billing_event_type": "impression", "max_bid_micros": 60_000}
    assert out["plan"]["body"]["context_hints"] == ["productivity", "team collaboration"]
    assert not writes(calls)
    assert [c["method"] for c in calls] == ["GET"], "dry-run reads the campaign only; no account-meta fetch"


def test_adgroup_create_click_campaign_rejects_impression_billing(fake_api, capsys):
    _, answers = fake_api
    answers["GET /campaigns/cmpn_1"] = {"id": "cmpn_1", "bidding_type": "clicks"}
    with pytest.raises(SystemExit):
        run(["adgroup-create", "--campaign-id", "cmpn_1", "--name", "Grp", "--billing-event", "impression", "--max-bid", "0.5"])
    assert "billing_event_type=click" in capsys.readouterr().err


def test_adgroup_update_sends_full_bidding_config(fake_api):
    calls, answers = fake_api
    answers["GET /ad_groups/adgrp_1"] = {"id": "adgrp_1", "bidding_config": {"billing_event_type": "click", "max_bid_micros": 500000, "strategy": "fixed_bid"}}
    run(["adgroup-update", "--ad-group-id", "adgrp_1", "--max-bid", "0.75", "--confirm"])
    body = writes(calls)[0]["json"]
    assert body["bidding_config"] == {"billing_event_type": "click", "max_bid_micros": 750_000, "strategy": "fixed_bid"}


def test_product_filter_parsing(fake_api, capsys):
    _, answers = fake_api
    answers["GET /campaigns/cmpn_1"] = {"id": "cmpn_1", "bidding_type": "impressions", "mode": "product_feed", "product_feed_id": "feed_1"}
    run(["adgroup-create", "--campaign-id", "cmpn_1", "--name", "Nike", "--max-cpm", "50", "--product-feed-id", "feed_1",
         "--product-filter", "brand:in:Nike|Adidas", "--product-filter", "price:lte:100", "--json"])
    ps = json.loads(capsys.readouterr().out)["plan"]["body"]["product_set"]
    assert ps["filters"][0] == {"field": "brand", "operator": "in", "values": ["Nike", "Adidas"]}
    assert ps["filters"][1]["values"] == ["100"]


# ---------------------------------------------------------------------------
# Ads
# ---------------------------------------------------------------------------

def test_ad_create_lint_blocks_long_title(fake_api, capsys):
    calls, _ = fake_api
    with pytest.raises(SystemExit):
        run(["ad-create", "--ad-group-id", "adgrp_1", "--name", "Card", "--title", "x" * 51, "--body", "ok",
             "--target-url", "https://example.com", "--file-id", "file_1", "--confirm"])
    assert not calls
    assert "3–50" in capsys.readouterr().err


def test_ad_create_dry_run_plan_and_confirm_body(fake_api, capsys):
    calls, answers = fake_api
    run(["ad-create", "--ad-group-id", "adgrp_1", "--name", "Card", "--title", "Try the planner", "--body", "Tasks in one place.",
         "--target-url", "https://example.com/p", "--file-id", "file_1", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["plan"]["body"]["creative"] == {"type": "chat_card", "title": "Try the planner", "body": "Tasks in one place.",
                                               "target_url": "https://example.com/p", "file_id": "file_1"}
    assert out["plan"]["body"]["status"] == "paused"
    answers["POST /ads"] = {"id": "ad_1", "name": "Card", "status": "paused", "review_status": "in_review"}
    run(["ad-create", "--ad-group-id", "adgrp_1", "--name", "Card", "--title", "Try the planner", "--body", "Tasks in one place.",
         "--target-url", "https://example.com/p", "--file-id", "file_1", "--confirm"])
    assert writes(calls)[0]["idempotency_key"]


def test_ad_create_image_url_uploads_only_on_confirm(fake_api, monkeypatch, capsys):
    calls, answers = fake_api
    uploaded = []
    monkeypatch.setattr("oaiads.commands.ads.upload_image", lambda url=None, path=None, purpose=None: uploaded.append(url) or {"file_id": "file_9"})
    run(["ad-create", "--ad-group-id", "adgrp_1", "--name", "Card", "--title", "Try the planner", "--body", "ok",
         "--target-url", "https://example.com/p", "--image-url", "https://cdn/x.png"])
    assert not uploaded and not calls
    answers["POST /ads"] = {"id": "ad_1"}
    run(["ad-create", "--ad-group-id", "adgrp_1", "--name", "Card", "--title", "Try the planner", "--body", "ok",
         "--target-url", "https://example.com/p", "--image-url", "https://cdn/x.png", "--confirm"])
    assert uploaded == ["https://cdn/x.png"]
    assert writes(calls)[0]["json"]["creative"]["file_id"] == "file_9"


def test_ad_update_merges_current_creative(fake_api):
    calls, answers = fake_api
    answers["GET /ads/ad_1"] = {"id": "ad_1", "creative": {"type": "chat_card", "title": "Old", "body": "B", "target_url": "https://e.com", "file_id": "f1", "image_url": "https://cdn/x"}}
    run(["ad-update", "--ad-id", "ad_1", "--title", "New title", "--confirm"])
    cr = writes(calls)[0]["json"]["creative"]
    assert cr == {"type": "chat_card", "title": "New title", "body": "B", "target_url": "https://e.com", "file_id": "f1"}


def test_ad_review_flags_unapproved(fake_api, capsys):
    _, answers = fake_api
    answers["GET /ads"] = {"data": [{"id": "ad_1", "review_status": "approved", "status": "active", "serving_issues": []},
                                    {"id": "ad_2", "review_status": "rejected", "status": "active", "review": {"reason": "missing_favicon"}},
                                    {"id": "ad_3", "review_status": "approved", "status": "active",
                                     "serving_issues": [{"code": "campaign_not_active"}]}], "has_more": False}
    run(["ad-review", "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in rows] == ["ad_2"], "paused-hierarchy codes are not attention items"


def test_raw_list_params_get_array_suffix(fake_api):
    calls, _ = fake_api
    run(["raw", "GET", "/campaigns/c1", "--params", '{"include": ["serving_issues"], "limit": 5}'])
    assert calls[0]["params"] == [("include[]", "serving_issues"), ("limit", 5)]


# ---------------------------------------------------------------------------
# Account: negative keywords, spend limits
# ---------------------------------------------------------------------------

def test_negative_keywords_add_is_read_modify_write(fake_api):
    calls, answers = fake_api
    answers["GET /ad_account"] = {"negative_keywords": ["casino"]}
    run(["negative-keywords-add", "--keywords", "betting, casino", "--confirm"])
    assert writes(calls)[0]["json"] == {"negative_keywords": ["casino", "betting"]}


def test_spend_limit_create_body_and_exclusive_end(fake_api, capsys):
    calls, _ = fake_api
    run(["spend-limit-create", "--start", "2099-01-01", "--end", "2099-02-01", "--amount", "500", "--name", "Q1 cap", "--json"])
    assert not calls, "dry-run must not touch the API (not even account meta)"
    body = json.loads(capsys.readouterr().out)["plan"]["body"]
    assert body == {"start_date": "2099-01-01", "end_date": "2099-02-01", "amount_micros": 500_000_000, "name": "Q1 cap"}
    with pytest.raises(SystemExit):
        run(["spend-limit-create", "--start", "2099-02-01", "--end", "2099-01-01", "--amount", "5"])


# ---------------------------------------------------------------------------
# Insights & pulse
# ---------------------------------------------------------------------------

def test_insights_params_use_array_suffix_and_account_tz(fake_api):
    calls, answers = fake_api
    answers["GET /ad_account/insights"] = {"data": [], "has_more": False}
    run(["insights", "--since", "2026-08-01", "--until", "2026-08-07", "--json"])
    params = next(c for c in calls if c["method"] == "GET")["params"]
    keys = [k for k, _ in params]
    assert "fields[]" in keys and "time_ranges[]" in keys
    assert ("aggregation_level", "campaign") in params
    tr = json.loads(dict(params)["time_ranges[]"])
    assert tr == {"type": "date_range", "since": "2026-08-01", "until": "2026-08-07", "timezone": "Europe/Prague"}


def test_insights_level_requires_object_id(fake_api):
    with pytest.raises(SystemExit):
        run(["insights", "--level", "campaign"])


def test_insights_aggregation_above_scope_rejected(fake_api):
    with pytest.raises(SystemExit):
        run(["insights", "--level", "ad", "--object-id", "ad_1", "--aggregation-level", "campaign"])


def test_pulse_survives_partial_failures(fake_api, capsys):
    _, answers = fake_api
    answers["GET /ad_account"] = {"id": "adacct_1", "name": "Acme", "status": "active", "review": {"status": "approved"}}
    answers["GET /ad_account/spend_limit_windows"] = {"data": []}
    answers["GET /ad_account/insights"] = [
        {"data": [{"campaign_id": "c1", "campaign_name": "A", "impressions": 100, "clicks": 10, "spend": 5.0}]},
        {"data": [{"campaign_id": "c1", "campaign_name": "A", "impressions": 50, "clicks": 4, "spend": 2.0}]},
    ]
    answers["POST /conversions/insights"] = {"_error": {"status": 403, "message": "not enabled"}}
    answers["GET /ads"] = {"data": []}
    answers["GET /conversions/event_settings"] = {"data": [{"id": "ces_1", "archived": False}]}
    answers["GET /campaigns"] = {"data": [{"id": "c1", "name": "A", "status": "active", "conversion_event_setting_ids": []}]}
    run(["pulse"])
    out = capsys.readouterr().out
    assert "PULSE" in out and "Spend" in out and "account spending limits: NONE" in out and "conversions: HTTP 403" in out
    assert "no conversion event linked" in out


# ---------------------------------------------------------------------------
# Audiences, raw, bulk
# ---------------------------------------------------------------------------

def test_audience_add_inline_identifiers_and_revision(fake_api):
    calls, answers = fake_api
    answers["GET /custom_audiences/caud_1"] = {"id": "caud_1", "status": "ready", "membership_revision": 4}
    run(["audience-add", "--audience-id", "caud_1", "--identifiers", "email:a@b.cz, gaid:38400000-8cf0-11bd-b23e-10b96e40000d", "--confirm"])
    w = writes(calls)[0]
    assert w["json"]["expected_revision"] == 4
    assert w["json"]["identifiers"][1] == {"identifier_type": "gaid", "identifier": "38400000-8cf0-11bd-b23e-10b96e40000d"}
    assert w["idempotency_key"]


def test_audience_merge_needs_two_ids(fake_api):
    with pytest.raises(SystemExit):
        run(["audience-merge", "--name", "All", "--ids", "caud_1"])


def test_raw_write_requires_confirm(fake_api, capsys):
    calls, _ = fake_api
    run(["raw", "POST", "/campaigns/c/pause"])
    assert not calls
    run(["raw", "GET", "campaigns", "--params", '{"limit": 5, "include": ["serving_issues"]}'])
    assert calls[0]["params"] == [("limit", 5), ("include[]", "serving_issues")]


def test_bulk_submit_validates_ops(fake_api, tmp_path, capsys):
    f = tmp_path / "ops.json"
    f.write_text(json.dumps({"operations": [{"operation_id": "a", "type": "campaign.create", "input": {"name": "x"}}]}))
    with pytest.raises(SystemExit):
        run(["bulk-submit", "--file", str(f)])
    assert "idempotency_key" in capsys.readouterr().err


def test_bulk_submit_dry_run_uses_validate_only(fake_api, tmp_path, monkeypatch):
    calls, answers = fake_api
    monkeypatch.setattr(api, "bulk_budget_wait_and_record", lambda: None)
    f = tmp_path / "ops.json"
    f.write_text(json.dumps([{"operation_id": "a", "type": "campaign.create", "idempotency_key": "k", "input": {"name": "x", "max_budget_micros": 1000000}}]))
    answers["POST /bulk_mutation_jobs"] = {"id": "blk_1", "status": "pending", "operation_count": 1}
    run(["bulk-submit", "--file", str(f)])
    assert writes(calls)[0]["json"]["validate_only"] is True
    run(["bulk-submit", "--file", str(f), "--confirm"])
    assert writes(calls)[1]["json"]["validate_only"] is False


# ---------------------------------------------------------------------------
# landing-check helpers (pure functions)
# ---------------------------------------------------------------------------

def test_robots_blocks_oai_adsbot_and_star():
    from oaiads.commands.account import _robots_blocks
    txt = "User-agent: *\nAllow: /\nDisallow: /objednavka\n\nUser-agent: OAI-AdsBot\nDisallow: /\n"
    assert _robots_blocks(txt, "/kurz") == ["OAI-AdsBot"]
    assert set(_robots_blocks(txt, "/objednavka")) == {"OAI-AdsBot", "*"}
    assert _robots_blocks("User-agent: *\nAllow: /\n", "/x") == []
    assert _robots_blocks("User-agent: OAI-SearchBot\nDisallow: /private\n", "/private/a") == ["OAI-SearchBot"]


def test_oppref_survives_helper():
    from oaiads.commands.account import oppref_survives
    assert oppref_survives("https://www.example.com/?oppref=oaiads-test123")
    assert oppref_survives("https://www.example.com/kurz?utm=1&oppref=oaiads-test123")
    assert not oppref_survives("https://www.example.com/kurz")
    assert not oppref_survives("https://www.example.com/?oppref=other")


@pytest.mark.parametrize("suffix, expected", [
    ("", "?oppref=oaiads-test123"),
    ("?a=1", "?a=1&oppref=oaiads-test123"),
    ("#prihlaska", "?oppref=oaiads-test123#prihlaska"),
    ("?a=1#x", "?a=1&oppref=oaiads-test123#x"),
])
def test_oppref_probe_url(suffix, expected):
    from oaiads.commands.account import oppref_probe_url
    assert oppref_probe_url("https://example.com/kurz" + suffix) == "https://example.com/kurz" + expected
    assert oppref_probe_url("https://example.com", "a&b").endswith("?oppref=a%26b")


def test_csp_no_policy():
    from oaiads.commands.account import csp_pixel_findings
    assert csp_pixel_findings() == ([], [], None)


@pytest.mark.parametrize("policy, allowed", [
    ("default-src 'self'", [False, False, False, False]),
    ("default-src https://*.openai.com", [True, True, True, True]),
    ("default-src *.openai.com", [True, True, True, True]),
    ("default-src https:", [True, True, True, True]),
    ("default-src *", [True, True, True, True]),
    ("default-src 'none'", [False, False, False, False]),
    ("script-src-elem 'none'; script-src *", [False, True, True, True]),
    ("script-src-elem *; script-src 'none'", [True, True, True, True]),
    ("default-src 'none'; script-src https://bzrcdn.openai.com; connect-src https://bzr.openai.com https://bzrcdn.openai.com; img-src https://bzr.openai.com", [True, True, True, True]),
    ("script-src bzrcdn.openai.com/sdk/", [True, True, True, True]),
    ("script-src http://bzrcdn.openai.com:80/sdk/oaiq.min.js", [True, True, True, True]),
    ("script-src https://bzrcdn.openai.com:*/sdk/oaiq.min.js", [True, True, True, True]),
    ("script-src https://bzrcdn.openai.com:8443", [False, True, True, True]),
    ("script-src https://[invalid", [False, True, True, True]),
    ("script-src https://user@bzrcdn.openai.com", [False, True, True, True]),
    ("script-src https://bzrcdn.openai.com/other.js", ["conditional", True, True, True]),
    ("script-src https://evilbzrcdn.openai.com https://bzrcdn.openai.com.evil.test", [False, True, True, True]),
    ("script-src 'none'; script-src *", [False, True, True, True]),
])
def test_csp_pixel_sources_and_fallback(policy, allowed):
    from oaiads.commands.account import csp_pixel_findings
    summary, findings, meta_error = csp_pixel_findings({"Content-Security-Policy": policy}, "<script>oaiq()</script>")
    assert summary == [{"source": "header", "allowed": dict(zip(
        ("script", "connect_events", "connect_config", "img"), allowed))}]
    assert sum(level == "warn" for level, _ in findings) == allowed.count(False)
    assert meta_error is None


def test_csp_multiple_policies_all_must_allow():
    from oaiads.commands.account import csp_pixel_findings
    summary, findings, meta_error = csp_pixel_findings({"Content-Security-Policy": "default-src *, default-src 'none', default-src 'self'"}, "<script>oaiq()</script>")
    assert len(summary) == 3
    assert all(summary[0]["allowed"].values())
    assert not any(summary[1]["allowed"].values())
    assert sum(level == "warn" for level, _ in findings) == 4


def test_csp_meta_parsing():
    from oaiads.commands.account import csp_pixel_findings
    html = """<head><script>oaiq()</script><META content='script-src &apos;none&apos;' data-x="ignored"
        HTTP-EQUIV="Content-Security-Policy">
        <meta http-equiv='content-security-policy' content="img-src 'none'"/>
        <meta http-equiv="other" content="default-src 'none'"></head>"""
    summary, findings, meta_error = csp_pixel_findings({"Content-Security-Policy": "default-src *"}, html)
    assert [s["source"] for s in summary] == ["header", "meta", "meta"]
    assert summary[1]["allowed"]["script"] is False
    assert summary[2]["allowed"]["img"] is False
    assert sum(level == "warn" for level, _ in findings) == 2


def test_csp_report_only():
    from oaiads.commands.account import csp_pixel_findings
    summary, findings, meta_error = csp_pixel_findings({"Content-Security-Policy-Report-Only": "default-src 'none'"})
    assert summary[0]["source"] == "report-only"
    assert not any(summary[0]["allowed"].values())
    assert not any(level == "warn" for level, _ in findings)
    assert sum("not enforced" in msg for _, msg in findings) == 4


@pytest.mark.parametrize("header", ["Content-Security-Policy", "Content-Security-Policy-Report-Only"])
def test_csp_strict_dynamic(header):
    from oaiads.commands.account import csp_pixel_findings
    summary, findings, meta_error = csp_pixel_findings({header: "default-src 'none'; script-src 'nonce-test' 'strict-dynamic'"})
    assert summary[0]["allowed"]["script"] == "conditional"
    assert not any("SDK will not load" in msg for _, msg in findings)
    assert any(level == "info" and "nonced/hashed" in msg for level, msg in findings)


@pytest.mark.parametrize("json_output", [False, True])
def test_landing_check_csp(monkeypatch, dummy_resp, capsys, json_output):
    from oaiads.commands import account
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        response = dummy_resp(headers={"Content-Type": "text/html", "Content-Security-Policy": "default-src 'none'"},
                              text='<html><link rel="icon" href="/icon.ico"><script>oaiq()</script></html>')
        response.url = url
        return response

    monkeypatch.setattr(account.requests, "get", fake_get)
    run(["landing-check", "--url", "https://example.com/kurz?a=1#x"] + (["--json"] if json_output else []))
    captured = capsys.readouterr()
    if json_output:
        result = json.loads(captured.out)
        assert result["checks"]["oppref_survives"] is True
        assert result["checks"]["csp"][0]["allowed"]["script"] is False
        assert any(f["level"] == "warn" and "CSP blocks" in f["message"] for f in result["findings"])
    else:
        assert "csp:" in captured.out
        assert "CSP blocks" in captured.err
        assert "Pixel not found" not in captured.err
    assert calls[2][0] == "https://example.com/kurz?a=1&oppref=oaiads-test123#x"


@pytest.mark.parametrize("clean_status, probe_status, clean_text, probe_text, content_type, expected", [
    (200, 403, "ok", "denied", "text/html", [("error", "ad clicks always carry ?oppref=")]),
    (200, 500, "ok", "failed", "text/html", [("error", "ad clicks always carry ?oppref=")]),
    (200, 200, "ok", "<p>Protected by reCAPTCHA</p>", "text/html", [("warn", "contains captcha/challenge text")]),
    (200, 200, "ok", "CAPTCHA", "text/html", [("warn", "contains captcha/challenge text")]),
    (200, 200, "ok", "cf-challenge", "text/html", [("warn", "contains captcha/challenge text")]),
    (200, 200, "ok", "Just a Moment", "text/html", [("warn", "contains captcha/challenge text")]),
    (200, 200, "cf-challenge", "cf-challenge", "text/html", []),
    (500, 500, "failed", "failed", "text/html", []),
    (200, 200, "ok", "{}", "application/json", [("warn", "oppref probe returns non-HTML")]),
    (200, 200, "ok", "ok", "text/html", []),
])
def test_landing_check_oppref_response(monkeypatch, dummy_resp, capsys, clean_status, probe_status,
                                     clean_text, probe_text, content_type, expected):
    from oaiads.commands import account

    def fake_get(url, **kwargs):
        probe = "oppref=" in url
        response = dummy_resp(
            status_code=probe_status if probe else clean_status,
            headers={"Content-Type": content_type if probe else "text/html"},
            text='<link rel="icon" href="/icon.ico">' + (probe_text if probe else clean_text))
        response.url = url
        return response

    monkeypatch.setattr(account.requests, "get", fake_get)
    run(["landing-check", "--url", "https://example.com/kurz#x", "--json"])
    result = json.loads(capsys.readouterr().out)
    assert result["checks"]["oppref_status"] == probe_status
    assert result["checks"]["oppref_survives"] is True  # preservation says nothing about usability
    probe_findings = [f for f in result["findings"] if "oppref probe" in f["message"] or "test request" in f["message"]]
    assert len(probe_findings) == len(expected)
    for finding, (level, text) in zip(probe_findings, expected):
        assert finding["level"] == level
        assert text in finding["message"]
        if "test request with" in finding["message"]:
            assert f"HTTP {probe_status} while the clean URL returned {clean_status}" in finding["message"]
        if "contains captcha/challenge text" in finding["message"]:
            assert "open https://example.com/kurz?oppref=oaiads-test123#x in a browser and check" in finding["message"]


@pytest.mark.parametrize("policy, capability, expected", [
    ("DEFAULT-SRC HTTPS:", "script", True),
    ("default-src HTTP:", "img", True),
    ("SCRIPT-SRC 'NONE'", "script", False),
    ("SCRIPT-SRC HTTPS://BZRCDN.OPENAI.COM", "script", True),
    ("SCRIPT-SRC https://bzrcdn.openai.com:0443", "script", True),
    ("script-src https://bzrcdn.openai.com/SDK/", "script", "conditional"),
    ("script-src https://bzrcdn.openai.com/sdk%2F", "script", "conditional"),
    ("script-src https://bzrcdn.openai.com/%73dk/oaiq.min.js", "script", True),
    ("script-src 'NONCE-dGVzdA=='", "script", "conditional"),
    ("script-src 'sha256-AbCd=='", "script", "conditional"),
    ("script-src 'SHA384-AbCd=='", "script", "conditional"),
    ("script-src 'sha512-AbCd=='", "script", "conditional"),
    ("script-src 'nonce-dGVzdA==' https://bzrcdn.openai.com", "script", True),
    ("script-src 'STRICT-DYNAMIC' https://bzrcdn.openai.com", "script", "conditional"),
    ("connect-src https://bzr.openai.com/v1/sdk/ https://bzrcdn.openai.com/", "connect_events", True),
    ("img-src https://bzr.openai.com/v1/sdk/events", "img", True),
    ("connect-src https://bzrcdn.openai.com/config/", "connect_config", "conditional"),
    ("connect-src https://bzr.openai.com/other/", "connect_events", "conditional"),
])
def test_csp_review_counterexamples(policy, capability, expected):
    from oaiads.commands.account import csp_pixel_findings
    html = '<script nonce="dGVzdA==" src="https://bzrcdn.openai.com/sdk/oaiq.min.js"></script>'
    summary, findings, error = csp_pixel_findings({"Content-Security-Policy": policy}, html)
    assert error is None
    assert summary[0]["allowed"][capability] == expected
    if expected == "conditional":
        assert any(level == "info" and "conditional" in msg for level, msg in findings)
        assert not any(level == "warn" and "script-src" in msg for level, msg in findings)
    if "nonce" in policy.lower() and expected == "conditional":
        assert any("relies on nonces/hashes" in msg for _, msg in findings)
    if "/config/" in policy or "/other/" in policy:
        assert any("path-restricted source, verify the actual request URL" in msg for _, msg in findings)


def test_csp_segment_matching_and_self_default_port():
    from oaiads.commands.account import _csp_path_matches, csp_pixel_findings
    assert not _csp_path_matches("/sdk%2F", "/sdk/oaiq.min.js")
    assert _csp_path_matches("/sdk%2F", "/sdk%2f")
    assert not _csp_path_matches("/SDK/", "/sdk/oaiq.min.js")
    assert _csp_path_matches("/%73dk/", "/sdk/oaiq.min.js")
    summary, _, _ = csp_pixel_findings({"Content-Security-Policy": "default-src 'SELF'"},
                                     page_url="https://bzrcdn.openai.com:443/")
    assert summary[0]["allowed"] == {"script": True, "connect_config": True, "connect_events": False, "img": False}
    summary, _, _ = csp_pixel_findings({"Content-Security-Policy": "script-src 'self'"},
                                     page_url="https://bzrcdn.openai.com:0/")
    assert summary[0]["allowed"]["script"] is False


@pytest.mark.parametrize("html", [
    '<html><head></head><body><meta http-equiv="Content-Security-Policy" content="default-src none"></body></html>',
    '<head><template><meta http-equiv="Content-Security-Policy" content="default-src none"></template></head>',
    '<head><template><template></template><meta http-equiv="Content-Security-Policy" content="default-src none"></template></head>',
])
def test_csp_ignores_inert_meta(html):
    from oaiads.commands.account import csp_pixel_findings
    assert csp_pixel_findings(html=html) == ([], [], None)


@pytest.mark.parametrize("pixel_markup", ["", "<script>oaiq('init')</script>", '<script src="https://bzrcdn.openai.com/sdk/oaiq.min.js"></script>'])
def test_landing_check_csp_pixel_visibility(monkeypatch, dummy_resp, capsys, pixel_markup):
    from oaiads.commands import account

    def fake_get(url, **kwargs):
        response = dummy_resp(headers={"Content-Type": "text/html", "Content-Security-Policy": "default-src 'none'"},
                              text='<head><link rel="icon" href="/icon.ico"></head>' + pixel_markup)
        response.url = url
        return response

    monkeypatch.setattr(account.requests, "get", fake_get)
    run(["landing-check", "--url", "https://example.com/", "--json"])
    result = json.loads(capsys.readouterr().out)
    assert result["checks"]["pixel_in_source"] is bool(pixel_markup)
    assert any(f["level"] == "warn" for f in result["findings"]) is bool(pixel_markup)
    run(["landing-check", "--url", "https://example.com/"])
    err = capsys.readouterr().err.splitlines()
    if not pixel_markup:
        assert err[0] == ("ℹ Pixel not found in the page source (it may be loaded via a tag manager): "
                          "CSP findings below matter only if you use the Measurement Pixel.")
        assert all(line.startswith("ℹ") for line in err)


def _break_csp_parser(monkeypatch):
    """Whether `<![foo]>` breaks HTMLParser depends on the Python patch version, so raise explicitly."""
    from oaiads.commands import account
    feed = account._CSPMetaParser.feed

    def broken(self, data):
        feed(self, data)
        raise NotImplementedError("malformed markup")

    monkeypatch.setattr(account._CSPMetaParser, "feed", broken)


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("failure", ["malformed", "timeout", "connection"])
def test_landing_check_incomplete_checks_continue(monkeypatch, dummy_resp, capsys, json_output, failure):
    from oaiads.commands import account
    calls = []
    if failure == "malformed":
        _break_csp_parser(monkeypatch)

    def fake_get(url, **kwargs):
        calls.append(url)
        if "oppref=" in url and failure != "malformed":
            error = account.requests.Timeout if failure == "timeout" else account.requests.ConnectionError
            raise error("probe unavailable")
        response = dummy_resp(headers={"Content-Type": "text/html", **({"Content-Security-Policy": "script-src 'none'"} if failure == "malformed" else {})},
                              text='<head><link rel="icon" href="/icon.ico"></head>' + ('<![foo]>' if failure == "malformed" else ''))
        response.url = url
        return response

    monkeypatch.setattr(account.requests, "get", fake_get)
    run(["landing-check", "--url", "https://example.com/"] + (["--json"] if json_output else []))
    captured = capsys.readouterr()
    assert calls[-1].endswith("/robots.txt")
    if json_output:
        result = json.loads(captured.out)
        checks = result["checks"]
        assert checks["bot_status"] == 200
        assert checks["robots_status"] == 200
        if failure == "malformed":
            assert "NotImplementedError" in checks["csp_meta_error"]
            assert checks["csp"][0]["allowed"]["script"] is False
            assert checks["oppref_survives"] is True
            assert any("meta parsing incomplete" in f["message"] for f in result["findings"])
        else:
            assert checks["oppref_survives"] is None
            assert checks["oppref_status"] is None
            assert any(f["level"] == "warn" and "attribution check inconclusive" in f["message"] for f in result["findings"])
    else:
        assert "✅" not in captured.out
        assert ("meta parsing incomplete" if failure == "malformed" else "oppref probe request failed (probe unavailable)") in captured.err


def test_csp_malformed_html_keeps_headers_and_parsed_head_meta(monkeypatch):
    _break_csp_parser(monkeypatch)
    from oaiads.commands.account import csp_pixel_findings
    summary, findings, error = csp_pixel_findings({"Content-Security-Policy": "connect-src 'none'"},
        '<head><meta http-equiv="Content-Security-Policy" content="img-src &apos;none&apos;"><![foo]>')
    assert [s["source"] for s in summary] == ["header", "meta"]
    assert error is not None
    assert any("meta parsing incomplete" in msg for _, msg in findings)


@pytest.mark.parametrize("html, expected", [
    ('<head><link rel="icon" href="/i"><meta http-equiv="Content-Security-Policy" '
     'content="script-src https://bzrcdn.openai.com; connect-src &apos;none&apos;"></head>', False),
    ('<!-- <script src="https://bzrcdn.openai.com/sdk/oaiq.min.js"></script> oaiq() -->', False),
    ('<p>Load https://bzrcdn.openai.com/sdk/oaiq.min.js and call oaiq()</p>', False),
    ('<meta name="docs" content="oaiq()">', False),
    ('<script src="https://bzrcdn.openai.com/sdk/oaiq.min.js"></script>', True),
    ('<SCRIPT SRC="//BZRCDN.OPENAI.COM/sdk/oaiq.min.js"></SCRIPT>', True),
    ('<script>oaiq("init")</script>', True),
    ('<script>const sdk = "https://bzrcdn.openai.com/sdk/oaiq.min.js";</script>', True),
    ('<script src="https://bzrcdn.openai.com.evil.test/sdk/oaiq.min.js"></script>', False),
    ('<script src="https://[bad"></script>', False),
    ('<![foo]>', False),
    ('<script>oaiq()</script><![foo]>', True),
])
def test_pixel_script_evidence(html, expected):
    from oaiads.commands.account import _pixel_in_source
    assert _pixel_in_source(html) is expected


def test_landing_check_csp_meta_is_not_pixel(monkeypatch, dummy_resp, capsys):
    from oaiads.commands import account

    def fake_get(url, **kwargs):
        response = dummy_resp(headers={"Content-Type": "text/html"}, text=(
            '<head><link rel="icon" href="/i"><meta http-equiv="Content-Security-Policy" '
            'content="script-src https://bzrcdn.openai.com; connect-src &apos;none&apos;"></head>'))
        response.url = url
        return response

    monkeypatch.setattr(account.requests, "get", fake_get)
    run(["landing-check", "--url", "https://example.com/", "--json"])
    result = json.loads(capsys.readouterr().out)
    assert result["checks"]["pixel_in_source"] is False
    assert result["findings"][0]["message"].startswith("Pixel not found")
    assert len(result["findings"]) == 3
    assert all(f["level"] == "info" for f in result["findings"])


@pytest.mark.parametrize("clean_type, probe_type, warns", [
    ("text/html", "TEXT/HTML; charset=UTF-8", False),
    (" TEXT/HTML ; charset=UTF-8", "text/html", False),
    ("text/html", "application/xhtml+xml; charset=UTF-8", False),
    ("APPLICATION/XHTML+XML", "text/html", False),
    ("application/xhtml+xml", "application/json", True),
    ("text/html", "application/text/html", True),
    ("application/text/html", "application/json", False),
])
def test_landing_check_probe_media_types(monkeypatch, dummy_resp, capsys, clean_type, probe_type, warns):
    from oaiads.commands import account

    def fake_get(url, **kwargs):
        response = dummy_resp(headers={"Content-Type": probe_type if "oppref=" in url else clean_type},
                              text='<head><link rel="icon" href="/i"></head>')
        response.url = url
        return response

    monkeypatch.setattr(account.requests, "get", fake_get)
    run(["landing-check", "--url", "https://example.com/", "--json"])
    result = json.loads(capsys.readouterr().out)
    assert any("oppref probe returns non-HTML" in f["message"] for f in result["findings"]) is warns
    if not warns and "application/text/html" not in clean_type:
        # the clean-page content-type warning is pre-existing behaviour and out of scope here
        assert [f for f in result["findings"] if not f["message"].startswith("content-type is")] == []


@pytest.mark.parametrize("source", [
    "script-src\u00a0https:",
    "script-src https://bzrcdn.openai.com:",
    "script-src https://bzrcdn.openai.com:\t",
    "script-src https://bzrcdn.openai.com:+443",
    "script-src https://bzrcdn.openai.com:٤٤٣",
    "script-src https://bzrcdn.openai.com\u00a0",
    "script-src 'nonce-Ab\u00a0Cd'",
    "script-src https:\u2003https://bzrcdn.openai.com",
])
def test_csp_rejects_malformed_grants(source):
    from oaiads.commands.account import csp_pixel_findings
    summary, findings, error = csp_pixel_findings(
        {"Content-Security-Policy": "default-src 'none'; " + source}, '<script>oaiq()</script>')
    assert error is None
    assert summary[0]["allowed"]["script"] is False
    assert any(level == "warn" and "SDK source is not allowed" in msg for level, msg in findings)


@pytest.mark.parametrize("whitespace", [" ", "\t", "\n", "\f", "\r"])
def test_csp_ascii_whitespace(whitespace):
    from oaiads.commands.account import csp_pixel_findings
    summary, _, _ = csp_pixel_findings({"Content-Security-Policy": "script-src" + whitespace + "https:"})
    assert summary[0]["allowed"]["script"] is True


@pytest.mark.parametrize("scheme, expected", [("http:", True), ("HTTP:", True), ("ws:", False), ("wss:", False)])
def test_csp_scheme_sources_for_https_pixel(scheme, expected):
    from oaiads.commands.account import csp_pixel_findings
    summary, _, _ = csp_pixel_findings({"Content-Security-Policy": "default-src " + scheme})
    assert all(value is expected for value in summary[0]["allowed"].values())


@pytest.mark.parametrize("page, expected", [
    ("http://bzrcdn.openai.com/", True),
    ("http://bzrcdn.openai.com:80/", True),
    ("http://bzrcdn.openai.com:443/", True),
    ("http://bzrcdn.openai.com:8080/", False),
    ("http://example.com/", False),
])
def test_csp_self_http_upgrade(page, expected):
    from oaiads.commands.account import csp_pixel_findings
    summary, _, _ = csp_pixel_findings({"Content-Security-Policy": "script-src 'self'"}, page_url=page)
    assert summary[0]["allowed"]["script"] is expected


# ---------------------------------------------------------------------------
# 1.2.0 — findings from the first live write session
# ---------------------------------------------------------------------------

def test_negative_keywords_unavailable_when_field_absent(fake_api, capsys):
    calls, answers = fake_api
    answers["GET /ad_account"] = {"id": "adacct_1", "name": "X"}  # no negative_keywords key at all
    run(["negative-keywords"])
    assert "not available on this account" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        run(["negative-keywords-add", "--keywords", "casino", "--confirm"])
    assert not writes(calls)


def test_negative_keywords_set_explains_404(fake_api, capsys):
    _, answers = fake_api
    answers["POST /ad_account/negative_keywords"] = {"_error": {"status": 404, "message": "Invalid URL (POST /v1/ad_account/negative_keywords)"}}
    with pytest.raises(SystemExit):
        run(["negative-keywords-set", "--keywords", "casino", "--confirm"])
    err = capsys.readouterr().err
    assert "HTTP 404" in err and "not available on this account" in err


def test_campaign_detail_tree_fetches_ads(fake_api, capsys):
    _, answers = fake_api
    answers["GET /campaigns/c1"] = {"id": "c1", "name": "C", "status": "paused", "budget": {}}
    answers["GET /ad_groups"] = {"data": [{"id": "g1", "name": "G", "status": "active", "bidding_config": {}}], "has_more": False}
    answers["GET /ads"] = {"data": [{"id": "a1", "name": "A", "status": "active", "review_status": "approved", "creative": {"title": "T"}}], "has_more": False}
    run(["campaign-detail", "--campaign-id", "c1", "--with-children", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["_ad_groups"][0]["_ads"][0]["id"] == "a1"


def test_campaign_update_verifies_via_detail(fake_api, capsys):
    calls, answers = fake_api
    answers["POST /campaigns/cmpn_1"] = {"id": "cmpn_1", "name": "Old"}
    answers["GET /campaigns/cmpn_1"] = {"id": "cmpn_1", "name": "New", "status": "paused"}
    run(["campaign-update", "--campaign-id", "cmpn_1", "--name", "New", "--confirm"])
    methods = [(c["method"], c["path"]) for c in calls]
    assert methods.index(("POST", "/campaigns/cmpn_1")) < methods.index(("GET", "/campaigns/cmpn_1"))
    captured = capsys.readouterr()
    assert "Verified via detail" in captured.out and "lag a few seconds" in captured.err


def test_ad_review_splits_waiting_from_problems(fake_api, capsys):
    _, answers = fake_api
    answers["GET /ads"] = {"data": [
        {"id": "ad_1", "name": "fresh", "review_status": "in_review", "status": "paused", "serving_issues": []},
        {"id": "ad_2", "name": "bad", "review_status": "rejected", "status": "paused", "review": {"reason": "robots_txt"}},
        {"id": "ad_3", "name": "ok", "review_status": "approved", "status": "paused", "serving_issues": [{"code": "campaign_not_active"}]},
    ], "has_more": False}
    run(["ad-review"])
    out = capsys.readouterr().out
    assert "Problems (1)" in out and "Waiting for review (1)" in out and "1 problem(s), 1 in review, 1 fine" in out


def test_pulse_warns_on_foreign_country_targeting(fake_api, capsys):
    _, answers = fake_api
    answers["GET /ad_account"] = {"id": "adacct_1", "name": "Acme", "status": "active", "review": {"status": "approved"}}
    answers["GET /ad_account/spend_limit_windows"] = {"_error": {"status": 404, "message": "Invalid URL"}}
    answers["GET /ad_account/insights"] = {"data": []}
    answers["POST /conversions/insights"] = {"data": []}
    answers["GET /ads"] = {"data": []}
    answers["GET /conversions/event_settings"] = {"data": []}
    answers["GET /campaigns"] = {"data": [{"id": "c1", "name": "Recommended", "status": "paused", "conversion_event_setting_ids": [],
                                          "targeting": {"locations": {"include": [{"id": "1000232", "type": "country", "country_code": "US"}]}}}]}
    run(["pulse"])
    out = capsys.readouterr().out
    assert "targets ['US']" in out and "not readable" in out


# ---------------------------------------------------------------------------
# plan-apply
# ---------------------------------------------------------------------------

def _write_plan(tmp_path, campaign=None, extra=None):
    (tmp_path / "card.png").write_bytes(b"\x89PNG fake")
    (tmp_path / "hints-A.txt").write_text("marketér chce postavit appku bez kódu\n# comment\nchce si automatizovat reporting\n", encoding="utf-8")
    plan = {
        "campaign": campaign or {"name": "Podzim", "bidding_type": "clicks", "daily_budget": 15, "end": "2099-01-01",
                                 "location_ids": ["1000055"], "conversion_event_setting_ids": ["ces_1"]},
        "image_file": "card.png",
        "defaults": {"ad_group": {"max_bid": 1}, "ad": {"target_url": "https://www.example.com/"}},
        "ad_groups": [
            {"key": "A", "name": "A situace", "hints_file": "hints-A.txt", "query_string_template": "utm_content=A",
             "ads": [{"name": "A1 čas", "title": "Kurz práce s AI", "body": "Postav si appku bez kódování."},
                     {"title": "AI v praxi", "body": "Praktický videokurz."}]},
            {"key": "G", "name": "G kontrola", "hints": ["kurz AI", "vibe coding"],
             "ads": [{"name": "G1 čas", "title": "Kurz práce s AI", "body": "Postav si appku bez kódování."}]},
        ],
    }
    if extra:
        plan.update(extra)
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    return p


def test_plan_apply_dry_run_sends_nothing(fake_api, tmp_path, capsys, monkeypatch):
    calls, _ = fake_api
    uploads = []
    monkeypatch.setattr("oaiads.commands.plan.upload_image", lambda url=None, path=None, purpose=None: uploads.append(path) or {"file_id": "file_9"})
    p = _write_plan(tmp_path)
    run(["plan-apply", "--file", str(p), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["executed"] is False and out["plan"]["writes_remaining"] == 1 + 2 + 3
    assert out["plan"]["campaign"]["budget"] == {"daily_spend_limit_micros": 15_000_000}
    assert out["plan"]["ad_groups"][0]["body"]["context_hints"] == ["marketér chce postavit appku bez kódu", "chce si automatizovat reporting"]
    assert out["plan"]["ad_groups"][0]["body"]["landing_page_configuration"] == {"query_string_template": "utm_content=A"}
    assert out["plan"]["ad_groups"][0]["body"]["bidding_config"] == {"billing_event_type": "click", "max_bid_micros": 1_000_000}
    assert out["plan"]["ad_groups"][0]["ads"][1]["body"]["name"] == "A/1 · AI v praxi", "missing ad name is derived"
    assert not calls and not uploads
    assert not (tmp_path / "plan.state.json").exists()


def test_plan_apply_confirm_creates_tree_with_keys_and_state(fake_api, tmp_path, capsys, monkeypatch):
    calls, answers = fake_api
    uploads = []
    monkeypatch.setattr("oaiads.commands.plan.upload_image", lambda url=None, path=None, purpose=None: uploads.append(path) or {"file_id": "file_9"})
    answers["POST /campaigns"] = {"id": "cmpn_1", "name": "Podzim", "status": "paused"}
    answers["POST /ad_groups"] = [{"id": "adgrp_A", "name": "A"}, {"id": "adgrp_G", "name": "G"}]
    answers["POST /ads"] = [{"id": "ad_1", "review_status": "in_review"}, {"id": "ad_2", "review_status": "in_review"}, {"id": "ad_3", "review_status": "in_review"}]
    p = _write_plan(tmp_path)
    run(["plan-apply", "--file", str(p), "--confirm"])
    w = writes(calls)
    assert [c["path"] for c in w] == ["/campaigns", "/ad_groups", "/ads", "/ads", "/ad_groups", "/ads"]
    assert all(c["idempotency_key"] for c in w)
    assert w[1]["json"]["campaign_id"] == "cmpn_1" and w[2]["json"]["ad_group_id"] == "adgrp_A" and w[5]["json"]["ad_group_id"] == "adgrp_G"
    assert w[2]["json"]["creative"]["file_id"] == "file_9" and len(uploads) == 1, "shared image uploaded once"
    state = json.loads((tmp_path / "plan.state.json").read_text())
    assert state["created"]["campaign"] == "cmpn_1" and state["created"]["ad_groups"] == {"A": "adgrp_A", "G": "adgrp_G"}
    assert set(state["created"]["ads"]) == {"A/0", "A/1", "G/0"}
    # second run: everything exists → no writes
    calls.clear()
    run(["plan-apply", "--file", str(p), "--confirm"])
    assert not writes(calls)


def test_plan_apply_resumes_after_failure_reusing_key(fake_api, tmp_path, monkeypatch):
    calls, answers = fake_api
    monkeypatch.setattr("oaiads.commands.plan.upload_image", lambda url=None, path=None, purpose=None: {"file_id": "file_9"})
    answers["POST /campaigns"] = {"id": "cmpn_1"}
    answers["POST /ad_groups"] = [{"id": "adgrp_A"}, {"id": "adgrp_G"}]
    boom = {"n": 0}
    real_call = api._api_call

    def flaky(method, path, *a, **kw):
        if method == "POST" and path == "/ads":
            boom["n"] += 1
            calls.append({"method": method, "path": path, "params": None, "json": kw.get("json_body"),
                          "idempotency_key": kw.get("idempotency_key"), "idempotent": True, "soft": False, "data": None})
            if boom["n"] == 2:
                raise SystemExit(1)  # the CLI exits on an API error
            return {"id": f"ad_{boom['n']}"}
        return real_call(method, path, *a, **kw)

    monkeypatch.setattr(api, "_api_call", flaky)
    p = _write_plan(tmp_path)
    with pytest.raises(SystemExit):
        run(["plan-apply", "--file", str(p), "--confirm"])
    state = json.loads((tmp_path / "plan.state.json").read_text())
    assert state["created"]["ads"] == {"A/0": "ad_1"} and state["keys"]["ads"]["A/1"], "key for the failed ad was saved before the call"
    saved_key = state["keys"]["ads"]["A/1"]
    calls.clear()
    run(["plan-apply", "--file", str(p), "--confirm"])
    paths = [c["path"] for c in writes(calls)]
    assert paths == ["/ads", "/ad_groups", "/ads"], "campaign and group A are not recreated"
    assert writes(calls)[0]["idempotency_key"] == saved_key


def test_plan_apply_lint_blocks_and_attach_mode(fake_api, tmp_path, capsys):
    calls, answers = fake_api
    p = _write_plan(tmp_path, campaign={"id": "cmpn_existing"})
    answers["GET /campaigns/cmpn_existing"] = {"id": "cmpn_existing", "bidding_type": "impressions"}
    with pytest.raises(SystemExit):  # impressions campaign + max_bid → billing impression fine, but chat_card ads need file: shared image ok → why exit? title ok… make a real lint error:
        bad = json.loads(p.read_text(encoding="utf-8"))
        bad["ad_groups"][0]["ads"][0]["title"] = "x" * 51
        p.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
        run(["plan-apply", "--file", str(p), "--confirm"])
    assert not writes(calls)
    assert "3–50" in capsys.readouterr().err
    good = json.loads(p.read_text(encoding="utf-8"))
    good["ad_groups"][0]["ads"][0]["title"] = "Kurz práce s AI"
    p.write_text(json.dumps(good, ensure_ascii=False), encoding="utf-8")
    run(["plan-apply", "--file", str(p), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["plan"]["campaign"] == {"existing_id": "cmpn_existing"}
    assert out["plan"]["ad_groups"][0]["body"]["bidding_config"]["billing_event_type"] == "impression"


# ---------------------------------------------------------------------------
# Findings from live use 2026-09-07 (docs/api-notes.md → Poznámky z ostrého provozu)
# ---------------------------------------------------------------------------

def test_plan_apply_relative_path_writes_state_next_to_plan(fake_api, tmp_path, monkeypatch):
    """#1: a bare --file plan.json crashed before the campaign was created (state path had no dirname)."""
    calls, answers = fake_api
    monkeypatch.setattr("oaiads.commands.plan.upload_image", lambda url=None, path=None, purpose=None: {"file_id": "file_9"})
    answers["POST /campaigns"] = {"id": "cmpn_1", "name": "Podzim", "status": "paused"}
    answers["POST /ad_groups"] = [{"id": "adgrp_A"}, {"id": "adgrp_G"}]
    answers["POST /ads"] = [{"id": "ad_1"}, {"id": "ad_2"}, {"id": "ad_3"}]
    _write_plan(tmp_path)
    monkeypatch.chdir(tmp_path)
    run(["plan-apply", "--file", "plan.json", "--confirm"])
    assert [c["path"] for c in writes(calls)][:1] == ["/campaigns"]
    state = json.loads((tmp_path / "plan.state.json").read_text())
    assert state["created"]["campaign"] == "cmpn_1" and len(state["created"]["ads"]) == 3


def test_ad_review_in_review_with_expected_codes_is_waiting_not_problem(fake_api, capsys):
    """#3: freshly created (paused, in_review) ads carry ad_not_active + ad_in_review — not problems."""
    _, answers = fake_api
    answers["GET /ads"] = {"data": [
        {"id": "ad_1", "name": "fresh", "review_status": "in_review", "status": "paused",
         "serving_issues": [{"code": "ad_not_active"}, {"code": "ad_in_review"}]},
        {"id": "ad_2", "name": "ok", "review_status": "approved", "status": "paused",
         "serving_issues": [{"code": "ad_group_not_active"}]},
        {"id": "ad_3", "name": "bad", "review_status": "approved", "status": "active",
         "serving_issues": [{"code": "landing_page_crawl_issue"}]},
    ], "has_more": False}
    run(["ad-review"])
    out = capsys.readouterr().out
    assert "Problems (1)" in out and "ad_3" in out.split("Waiting")[0]
    assert "Waiting for review (1)" in out and "1 problem(s), 1 in review, 1 fine (1 not serving only because" in out
    run(["ad-review", "--json"])
    rows = json.loads(capsys.readouterr().out)
    assert {r["id"]: r["_attention"] for r in rows} == {"ad_3": "problem", "ad_1": "waiting"}


def _pulse_answers(answers, ads):
    answers["GET /ad_account"] = {"id": "adacct_1", "name": "Acme", "status": "active", "review": {"status": "approved"}}
    answers["GET /ad_account/spend_limit_windows"] = {"_error": {"status": 404, "message": "Invalid URL"}}
    answers["GET /ad_account/insights"] = {"data": []}
    answers["POST /conversions/insights"] = {"data": [{"entity_id": "adacct_1", "conversions": 2, "click_through_conversions": 2}]}
    answers["GET /ads"] = {"data": ads}
    answers["GET /conversions/event_settings"] = {"data": []}
    answers["GET /campaigns"] = {"data": []}


def test_pulse_ignores_paused_and_in_review_codes(fake_api, capsys):
    """#2: `ad_group_not_active` on a deliberately paused ad group produced a false alarm."""
    _, answers = fake_api
    _pulse_answers(answers, [
        {"id": "ad_1", "review_status": "approved", "status": "active", "serving_issues": [{"code": "ad_group_not_active"}]},
        {"id": "ad_2", "review_status": "in_review", "status": "paused", "serving_issues": [{"code": "ad_in_review"}, {"code": "ad_not_active"}]},
        {"id": "ad_9", "review_status": "approved", "status": "archived", "serving_issues": [{"code": "landing_page_crawl_issue"}]},
    ])
    run(["pulse"])
    out = capsys.readouterr().out
    assert "⚠" not in out.split("Conv")[1] if "Conv" in out else "⚠" not in out
    assert "No rejected ads, no serving issues (1 not serving only because" in out
    assert "1 ad(s) waiting for review" in out
    run(["pulse", "--json"])
    r = json.loads(capsys.readouterr().out)
    assert r["ads_needing_attention"] == [] and [a["id"] for a in r["ads_waiting_for_review"]] == ["ad_2"] and r["ads_paused_only"] == 1
    assert r["conversions"] == 2


def test_pulse_flags_real_problems(fake_api, capsys):
    _, answers = fake_api
    _pulse_answers(answers, [
        {"id": "ad_1", "review_status": "rejected", "status": "paused", "serving_issues": [{"code": "ad_not_active"}]},
        {"id": "ad_2", "review_status": "approved", "status": "active", "serving_issues": [{"code": "ad_account_brand_review_missing_favicon"}]},
    ])
    run(["pulse"])
    assert "⚠ 2 ad(s) rejected / with serving issues — run ad-review" in capsys.readouterr().out


def test_pulse_conversions_request_has_group_by_entity_false(fake_api):
    """#4: the server defaults group_by_entity=true and then demands entity_ids (400 on every pulse)."""
    calls, answers = fake_api
    _pulse_answers(answers, [])
    run(["pulse"])
    conv = next(c for c in calls if c["method"] == "POST" and c["path"] == "/conversions/insights")
    assert conv["json"]["group_by_entity"] is False and "entity_ids" not in conv["json"]
    assert all(isinstance(t, str) for t in conv["json"]["time_ranges"]), "time_ranges are JSON strings (verified live)"


def test_conversion_insights_total_vs_per_entity(fake_api, capsys):
    calls, answers = fake_api
    answers["POST /conversions/insights"] = {"data": [{"entity_id": "adacct_1", "conversions": 1}]}
    run(["conversion-insights", "--json"])
    body = calls[-1]["json"]
    assert body["group_by_entity"] is False and "entity_ids" not in body
    run(["conversion-insights", "--ids", "cmpn_1, cmpn_2", "--json"])
    body = calls[-1]["json"]
    assert body["group_by_entity"] is True and body["entity_ids"] == ["cmpn_1", "cmpn_2"]
    # --group-by-entity without --ids lists the level's non-archived objects
    answers["GET /campaigns"] = {"data": [{"id": "cmpn_1", "status": "active"}, {"id": "cmpn_old", "status": "archived"}], "has_more": False}
    run(["conversion-insights", "--level", "campaign", "--group-by-entity", "--json"])
    body = calls[-1]["json"]
    assert body["entity_ids"] == ["cmpn_1"] and body["group_by_entity"] is True
    assert body["time_ranges"] and all(isinstance(t, str) for t in body["time_ranges"])


def test_adgroup_id_alias(fake_api, capsys):
    """#8: commands are adgroup-*, the flag was only --ad-group-id."""
    _, answers = fake_api
    answers["GET /ad_groups/adgrp_1"] = {"id": "adgrp_1", "name": "G", "status": "paused", "bidding_config": {}}
    args = run(["adgroup-detail", "--adgroup-id", "adgrp_1", "--json"])
    assert args.ad_group_id == "adgrp_1"
    assert json.loads(capsys.readouterr().out)["id"] == "adgrp_1"
    args = build_parser().parse_args(["ad-create", "--adgroup-id", "adgrp_2", "--name", "x", "--title", "t", "--body", "b"])
    assert args.ad_group_id == "adgrp_2"


def test_adgroup_create_utm_levels_combine_warn_only_on_duplicate_keys(fake_api, capsys):
    """Docs 2026-09: templates on campaign/ad group/ad COMBINE; a duplicate key is taken from the more specific level."""
    _, answers = fake_api
    answers["GET /campaigns/cmpn_1"] = {"id": "cmpn_1", "bidding_type": "clicks",
                                        "landing_page_configuration": {"query_string_template": "utm_source=chatgpt&utm_content=x"}}
    run(["adgroup-create", "--campaign-id", "cmpn_1", "--name", "Group A", "--max-bid", "1",
         "--query-string-template", "utm_medium=cpc"])
    assert "UTM key" not in capsys.readouterr().err          # disjoint keys simply combine
    run(["adgroup-create", "--campaign-id", "cmpn_1", "--name", "Group A", "--max-bid", "1",
         "--query-string-template", "utm_content=A"])
    err = capsys.readouterr().err
    assert "['utm_content']" in err and "ad group value wins" in err


def test_plan_apply_warns_on_campaign_and_adgroup_templates(fake_api, tmp_path, capsys):
    p = _write_plan(tmp_path, campaign={"name": "Podzim", "bidding_type": "clicks", "daily_budget": 15, "end": "2099-01-01",
                                        "location_ids": ["1000055"], "conversion_event_setting_ids": ["ces_1"],
                                        "query_string_template": "utm_source=chatgpt&utm_content=campaign"})
    run(["plan-apply", "--file", str(p)])
    err = capsys.readouterr().err
    assert "['utm_content']" in err and "ad-group value wins" in err


def _live_tree(answers, hints_a, title_a0="Kurz práce s AI", file_id="file_9"):
    """Live details matching the plan written by _write_plan (after a first successful run)."""
    answers["GET /campaigns/cmpn_1"] = {"id": "cmpn_1", "name": "Podzim", "status": "active", "bidding_type": "clicks",
                                        "budget": {"daily_spend_limit_micros": 15_000_000, "lifetime_spend_limit_micros": None},
                                        "end_time": 4070908800, "conversion_event_setting_ids": ["ces_1"],
                                        "targeting": {"locations": {"include": [{"id": "1000055", "type": "country", "name": "Czechia"}]}}}
    answers["GET /ad_groups/adgrp_A"] = {"id": "adgrp_A", "name": "A situace", "status": "active", "context_hints": hints_a,
                                         "bidding_config": {"billing_event_type": "click", "max_bid_micros": 1_000_000, "strategy": "fixed_bid"},
                                         "landing_page_configuration": {"query_string_template": "utm_content=A"}}
    answers["GET /ad_groups/adgrp_G"] = {"id": "adgrp_G", "name": "G kontrola", "status": "paused", "context_hints": ["vibe coding", "kurz AI"],
                                         "bidding_config": {"billing_event_type": "click", "max_bid_micros": 1_000_000, "strategy": "fixed_bid"}}
    for aid, name, title, body in (("ad_1", "A1 čas", title_a0, "Postav si appku bez kódování."),
                                   ("ad_2", "A/1 · AI v praxi", "AI v praxi", "Praktický videokurz."),
                                   ("ad_3", "G1 čas", "Kurz práce s AI", "Postav si appku bez kódování.")):
        answers[f"GET /ads/{aid}"] = {"id": aid, "name": name, "status": "active", "review_status": "approved",
                                      "creative": {"type": "chat_card", "title": title, "body": body, "target_url": "https://www.example.com/",
                                                   "file_id": file_id, "image_url": "https://cdn/x.png"}}


def _first_run(fake_api, tmp_path, monkeypatch, capsys):
    calls, answers = fake_api
    monkeypatch.setattr("oaiads.commands.plan.upload_image", lambda url=None, path=None, purpose=None: {"file_id": "file_9"})
    answers["POST /campaigns"] = {"id": "cmpn_1", "name": "Podzim", "status": "paused"}
    answers["POST /ad_groups"] = [{"id": "adgrp_A"}, {"id": "adgrp_G"}]
    answers["POST /ads"] = [{"id": "ad_1"}, {"id": "ad_2"}, {"id": "ad_3"}]
    p = _write_plan(tmp_path)
    run(["plan-apply", "--file", str(p), "--confirm"])
    calls.clear()
    capsys.readouterr()  # drop the first run's output
    return p


def test_plan_apply_rerun_reports_nothing_to_do_when_live_matches(fake_api, tmp_path, capsys, monkeypatch):
    calls, answers = fake_api
    p = _first_run(fake_api, tmp_path, monkeypatch, capsys)
    _live_tree(answers, ["chce si automatizovat reporting", "marketér chce postavit appku bez kódu"])  # order differs: fine
    run(["plan-apply", "--file", str(p), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["plan"]["existing"] == 6 and out["plan"]["updates_pending"] == 0 and out["plan"]["writes_remaining"] == 0
    assert not writes(calls) and all(c["method"] == "GET" for c in calls)
    run(["plan-apply", "--file", str(p)])
    assert "Nothing to send: everything exists and matches the plan." in capsys.readouterr().out


def test_plan_apply_rerun_reports_diffs_and_never_syncs_without_flag(fake_api, tmp_path, capsys, monkeypatch):
    """#5: a re-run silently ignored plan edits. Now it reports them and only --update-existing applies them."""
    calls, answers = fake_api
    p = _first_run(fake_api, tmp_path, monkeypatch, capsys)
    _live_tree(answers, ["old hint only"], title_a0="Starý titulek")
    # dry-run: differences reported, nothing sent
    run(["plan-apply", "--file", str(p), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["plan"]["updates_pending"] == 2 and out["plan"]["writes_remaining"] == 0
    assert set(out["plan"]["sync"]["ad_groups"]["A"]) == {"context_hints"}
    assert set(out["plan"]["sync"]["ads"]["A/0"]) == {"creative"}
    assert not writes(calls)
    calls.clear()
    run(["plan-apply", "--file", str(p)])
    cap = capsys.readouterr()
    assert "↻ differs from plan: context_hints" in cap.out and "↻ differs from plan: creative" in cap.out
    assert "2 differ from the plan (↻) — add --update-existing" in cap.out and "will NOT be changed" in cap.err
    # confirm WITHOUT the flag: still no writes, explicit hint
    calls.clear()
    run(["plan-apply", "--file", str(p), "--confirm"])
    assert not writes(calls)
    assert "2 differ from the plan — re-run with --update-existing" in capsys.readouterr().out


def test_plan_apply_update_existing_syncs_changed_objects_only(fake_api, tmp_path, capsys, monkeypatch):
    calls, answers = fake_api
    p = _first_run(fake_api, tmp_path, monkeypatch, capsys)
    _live_tree(answers, ["old hint only"], title_a0="Starý titulek")
    answers["POST /ad_groups/adgrp_A"] = {"id": "adgrp_A"}
    answers["POST /ads/ad_1"] = {"id": "ad_1", "review_status": "in_review"}
    run(["plan-apply", "--file", str(p), "--confirm", "--update-existing", "--json"])
    w = writes(calls)
    assert [c["path"] for c in w] == ["/ad_groups/adgrp_A", "/ads/ad_1"], "only the two changed objects are written"
    assert w[0]["json"] == {"context_hints": ["marketér chce postavit appku bez kódu", "chce si automatizovat reporting"]}
    assert "status" not in w[0]["json"] and "status" not in w[1]["json"], "status is never synced"
    assert w[1]["json"]["creative"] == {"type": "chat_card", "title": "Kurz práce s AI", "body": "Postav si appku bez kódování.",
                                        "target_url": "https://www.example.com/", "file_id": "file_9"}, "merged creative keeps the live file_id"
    assert all(c["idempotent"] for c in w)
    out = json.loads(capsys.readouterr().out)
    assert out["updated"] == {"campaign": None, "ad_groups": {"A": "adgrp_A"}, "ads": {"A/0": "ad_1"}}
    assert out["updates_pending"] == 0


def test_plan_apply_update_existing_syncs_campaign_budget_and_bidding_merge(fake_api, tmp_path, capsys, monkeypatch):
    calls, answers = fake_api
    p = _first_run(fake_api, tmp_path, monkeypatch, capsys)
    plan = json.loads(p.read_text(encoding="utf-8"))
    plan["campaign"]["daily_budget"] = 20
    plan["campaign"]["status"] = "paused"          # live campaign is active — must NOT be re-paused
    plan["defaults"]["ad_group"]["max_bid"] = 2
    p.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    _live_tree(answers, ["marketér chce postavit appku bez kódu", "chce si automatizovat reporting"])
    answers["POST /campaigns/cmpn_1"] = {"id": "cmpn_1", "status": "active"}
    answers["POST /ad_groups/adgrp_A"] = {"id": "adgrp_A"}
    answers["POST /ad_groups/adgrp_G"] = {"id": "adgrp_G"}
    run(["plan-apply", "--file", str(p), "--confirm", "--update-existing"])
    w = writes(calls)
    assert [c["path"] for c in w] == ["/campaigns/cmpn_1", "/ad_groups/adgrp_A", "/ad_groups/adgrp_G"]
    assert w[0]["json"] == {"budget": {"daily_spend_limit_micros": 20_000_000}}, "only the changed campaign field, no status"
    assert w[1]["json"] == {"bidding_config": {"billing_event_type": "click", "max_bid_micros": 2_000_000, "strategy": "fixed_bid"}}, \
        "bidding_config sent whole: live strategy kept, plan bid applied"
    out = capsys.readouterr()
    assert "campaign updated cmpn_1 (budget)" in out.out and "updated 3" in out.out


def test_plan_apply_update_existing_new_image_is_uploaded(fake_api, tmp_path, capsys, monkeypatch):
    calls, answers = fake_api
    p = _first_run(fake_api, tmp_path, monkeypatch, capsys)
    uploads = []
    monkeypatch.setattr("oaiads.commands.plan.upload_image", lambda url=None, path=None, purpose=None: uploads.append(path) or {"file_id": "file_NEW"})
    (tmp_path / "card2.png").write_bytes(b"\x89PNG new")
    plan = json.loads(p.read_text(encoding="utf-8"))
    plan["image_file"] = "card2.png"
    p.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    _live_tree(answers, ["marketér chce postavit appku bez kódu", "chce si automatizovat reporting"])
    run(["plan-apply", "--file", str(p)])
    assert "3 differ from the plan" in capsys.readouterr().out and not uploads, "dry-run never uploads"
    answers["POST /ads/*"] = {"id": "x", "review_status": "in_review"}
    run(["plan-apply", "--file", str(p), "--confirm", "--update-existing"])
    w = writes(calls)
    assert [c["path"] for c in w] == ["/ads/ad_1", "/ads/ad_2", "/ads/ad_3"]
    assert len(uploads) == 1 and all(c["json"]["creative"]["file_id"] == "file_NEW" for c in w), "new image uploaded once, used by all ads"
    assert "review runs again" in capsys.readouterr().err


def test_plan_apply_rerun_unreadable_object_is_skipped_not_recreated(fake_api, tmp_path, capsys, monkeypatch):
    calls, answers = fake_api
    p = _first_run(fake_api, tmp_path, monkeypatch, capsys)
    _live_tree(answers, ["marketér chce postavit appku bez kódu", "chce si automatizovat reporting"])
    answers["GET /ad_groups/adgrp_G"] = {"_error": {"status": 404, "message": "Not found"}}
    run(["plan-apply", "--file", str(p), "--confirm", "--update-existing"])
    assert not writes(calls)
    assert "could not read 1 existing object(s) (G)" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Second batch of live findings 2026-09-07 (#9–#13)
# ---------------------------------------------------------------------------

def test_state_change_verify_retries_until_status_matches(fake_api, capsys):
    """#9: the immediate re-read after a pause still said `active` and 'Verified via detail' read as a failed write."""
    calls, answers = fake_api
    answers["POST /ad_groups/adgrp_1/pause"] = {"id": "adgrp_1"}
    answers["GET /ad_groups/adgrp_1"] = [{"id": "adgrp_1", "name": "G", "status": "active"},   # stale
                                         {"id": "adgrp_1", "name": "G", "status": "paused"}]   # fresh
    run(["adgroup-pause", "--ad-group-id", "adgrp_1", "--confirm"])
    gets = [c for c in calls if c["method"] == "GET" and c["path"] == "/ad_groups/adgrp_1"]
    assert len(gets) == 2, "re-read until the expected status shows up"
    out = capsys.readouterr().out
    assert "Verified via detail (status match)" in out and '"status": "paused"' in out


def test_state_change_verify_reports_stale_detail_honestly(fake_api, capsys):
    calls, answers = fake_api
    answers["POST /ad_groups/adgrp_1/pause"] = {"id": "adgrp_1"}
    answers["GET /ad_groups/adgrp_1"] = {"id": "adgrp_1", "name": "G", "status": "active"}   # never catches up
    run(["adgroup-pause", "--ad-group-id", "adgrp_1", "--confirm"])
    gets = [c for c in calls if c["method"] == "GET" and c["path"] == "/ad_groups/adgrp_1"]
    assert len(gets) == 3
    out = capsys.readouterr().out
    assert "Verified" not in out
    assert "⚠ Detail still shows the OLD state after 3 reads" in out and "eventually consistent" in out and "*-detail" in out
    run(["adgroup-pause", "--ad-group-id", "adgrp_1", "--confirm", "--json"])
    resp = json.loads(capsys.readouterr().out)
    assert resp["_verified_matches"] is False and resp["_verified_expect"] == {"status": "paused"}


def test_update_verify_uses_body_name_and_status(fake_api, capsys):
    _, answers = fake_api
    answers["POST /campaigns/cmpn_1"] = {"id": "cmpn_1"}
    answers["GET /campaigns/cmpn_1"] = [{"id": "cmpn_1", "name": "Old", "status": "paused"},
                                        {"id": "cmpn_1", "name": "New", "status": "paused"}]
    run(["campaign-update", "--campaign-id", "cmpn_1", "--name", "New", "--confirm", "--json"])
    resp = json.loads(capsys.readouterr().out)
    assert resp["_verified_matches"] is True and resp["_verified"]["name"] == "New"


def test_plan_apply_dry_run_summary_header_before_tree(fake_api, tmp_path, capsys):
    """#11: with hundreds of objects the counts came only after ~500 tree lines; no write count or run-time estimate at all."""
    p = _write_plan(tmp_path)
    run(["plan-apply", "--file", str(p)])
    out = capsys.readouterr().out
    assert out.index("create:") < out.index("tree (") < out.index("├─")
    assert "create:   1 campaign, 2 ad group(s), 3 ad(s) = 6 write(s) + 1 image upload(s)" in out
    assert "existing: 0\n" in out
    assert "writes:   6 total, rough run time ~4 s" in out
    run(["plan-apply", "--file", str(p), "--json"])
    plan = json.loads(capsys.readouterr().out)["plan"]
    assert plan["image_uploads_remaining"] == 1 and plan["estimated_run_time"] == "~4 s"


def test_plan_run_time_estimate_uses_pacing_for_big_plans():
    from oaiads.commands.plan import estimate_run_seconds, fmt_duration
    assert estimate_run_seconds(7, 3) == 3.5
    assert fmt_duration(estimate_run_seconds(600, 450)) == "~5 min"


def test_plan_apply_folds_length_warnings_unless_verbose(fake_api, tmp_path, capsys):
    p = _write_plan(tmp_path)
    plan = json.loads(p.read_text(encoding="utf-8"))
    for g in plan["ad_groups"]:
        for a in g["ads"]:
            a["title"] = "Dlouhý titulek reklamy 1234"   # 27 chars > recommended 16, < max 50
    p.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    run(["plan-apply", "--file", str(p)])
    err = capsys.readouterr().err
    assert "⚠ 3× creative.title is N chars — OpenAI recommends ~16" in err and "[N up to 27]" in err
    run(["plan-apply", "--file", str(p), "--verbose-lint"])
    err = capsys.readouterr().err
    assert err.count("creative.title is 27 chars") == 3 and "×" not in err


def test_list_limit_caps_rows_after_local_filters(fake_api, capsys):
    """#13: `ads --limit 5` was an argparse error; now a client-side cap (paging stays automatic)."""
    _, answers = fake_api
    answers["GET /ads"] = {"data": [{"id": f"ad_{i}", "status": "active", "creative": {}} for i in range(5)]
                           + [{"id": "ad_arch", "status": "archived", "creative": {}}], "has_more": False}
    run(["ads", "--limit", "2", "--json"])
    cap = capsys.readouterr()
    assert [r["id"] for r in json.loads(cap.out)] == ["ad_0", "ad_1"]
    assert "showing the first 2 of 5 rows" in cap.err
    answers["GET /campaigns"] = {"data": [{"id": "c1", "status": "active"}, {"id": "c2", "status": "active"}], "has_more": False}
    run(["campaigns", "--limit", "5", "--json"])
    cap = capsys.readouterr()
    assert len(json.loads(cap.out)) == 2 and "showing" not in cap.err
    args = build_parser().parse_args(["adgroups", "--limit", "3"])
    assert args.list_limit == 3
