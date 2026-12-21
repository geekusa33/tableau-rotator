"""Tableau REST request shapes, checked with `responses`."""

from __future__ import annotations

import json

import pytest
import responses
from responses import matchers

from tableau_rotator.destinations.tableau.client import TableauApiError, TableauClient

S = "https://tab.example.invalid"
SITE = "11111111-2222-4333-8444-555555555555"
API = f"{S}/api/3.22"


def signed_in() -> TableauClient:
    responses.add(
        responses.POST,
        f"{API}/auth/signin",
        json={"credentials": {"token": "tok", "site": {"id": SITE, "contentUrl": "mysite"}, "user": {"id": "u"}}},
    )
    c = TableauClient(S, "3.22", sleep=lambda s: None)
    c.sign_in_pat("name", "pat-secret-123", "mysite")
    return c


@responses.activate
def test_sign_in_sends_pat_json() -> None:
    c = signed_in()
    body = json.loads(responses.calls[0].request.body)
    assert body == {
        "credentials": {
            "personalAccessTokenName": "name",
            "personalAccessTokenSecret": "pat-secret-123",
            "site": {"contentUrl": "mysite"},
        }
    }
    assert responses.calls[0].request.headers["Accept"] == "application/json"
    assert c.site_id == SITE


@responses.activate
def test_update_connection_request() -> None:
    c = signed_in()
    responses.add(
        responses.PUT,
        f"{API}/sites/{SITE}/datasources/ds1/connections/c1",
        json={"connection": {"id": "c1", "userName": "SVC"}},
        match=[
            matchers.json_params_matcher(
                {"connection": {"password": "pw", "embedPassword": "true", "userName": "SVC"}}
            ),
            matchers.header_matcher({"X-Tableau-Auth": "tok", "Content-Type": "application/json"}),
        ],
    )
    out = c.update_connection("datasource", "ds1", "c1", {"password": "pw", "embedPassword": "true", "userName": "SVC"})
    assert out["userName"] == "SVC"


@responses.activate
def test_workbook_connection_path() -> None:
    c = signed_in()
    responses.add(responses.PUT, f"{API}/sites/{SITE}/workbooks/wb1/connections/c9", json={"connection": {}})
    c.update_connection("workbook", "wb1", "c9", {"password": "x"})
    assert responses.calls[-1].request.method == "PUT"


@responses.activate
def test_pagination_reads_all_pages() -> None:
    c = signed_in()
    responses.add(
        responses.GET,
        f"{API}/sites/{SITE}/datasources",
        match=[matchers.query_param_matcher({"pageSize": "100", "pageNumber": "1"})],
        json={
            "pagination": {"totalAvailable": "101"},
            "datasources": {"datasource": [{"id": f"d{i}"} for i in range(100)]},
        },
    )
    responses.add(
        responses.GET,
        f"{API}/sites/{SITE}/datasources",
        match=[matchers.query_param_matcher({"pageSize": "100", "pageNumber": "2"})],
        json={"pagination": {"totalAvailable": "101"}, "datasources": {"datasource": [{"id": "d100"}]}},
    )
    assert len(list(c.iter_content("datasource"))) == 101


@responses.activate
def test_errors_are_parsed_and_scrubbed() -> None:
    c = signed_in()
    c.add_redaction("hunter2-secret")
    responses.add(
        responses.PUT,
        f"{API}/sites/{SITE}/datasources/d/connections/c",
        status=403,
        json={
            "error": {
                "code": "403023",
                "summary": "Update forbidden",
                "detail": "bad value hunter2-secret / pat-secret-123",
            }
        },
    )
    with pytest.raises(TableauApiError) as exc:
        c.update_connection("datasource", "d", "c", {"password": "hunter2-secret"})
    assert exc.value.status == 403 and exc.value.code == "403023"
    assert "hunter2-secret" not in str(exc.value) and "pat-secret-123" not in str(exc.value)


@responses.activate
def test_retries_on_503_then_succeeds() -> None:
    c = signed_in()
    url = f"{API}/sites/{SITE}/datasources/d/connections"
    responses.add(responses.GET, url, status=503)
    responses.add(responses.GET, url, json={"connections": {"connection": [{"id": "c"}]}})
    assert c.list_connections("datasource", "d") == [{"id": "c"}]


@responses.activate
def test_redirect_is_refused() -> None:
    responses.add(responses.POST, f"{API}/auth/signin", status=302, headers={"Location": "https://elsewhere"})
    c = TableauClient(S, "3.22", sleep=lambda s: None)
    with pytest.raises(TableauApiError, match="redirect"):
        c.sign_in_pat("n", "s", "")


@responses.activate
def test_refresh_and_job() -> None:
    c = signed_in()
    responses.add(
        responses.POST,
        f"{API}/sites/{SITE}/datasources/d/refresh",
        status=202,
        json={"job": {"id": "j1", "mode": "Asynchronous", "type": "RefreshExtract"}},
    )
    responses.add(
        responses.GET,
        f"{API}/sites/{SITE}/jobs/j1",
        json={"job": {"id": "j1", "completedAt": "2026-01-01T00:00:00Z", "finishCode": "0"}},
    )
    assert c.refresh("datasource", "d") == "j1"
    assert c.get_job("j1")["finishCode"] == "0"


@responses.activate
def test_plural_update_connections_request() -> None:
    c = signed_in()
    fields = {"password": "pw", "embedPassword": "true"}
    responses.add(
        responses.PUT,
        f"{API}/sites/{SITE}/datasources/ds1/connections/",
        json={"connection": {"id": "c1"}},
        match=[matchers.json_params_matcher({"connectionLuids": ["c1", "c2"], "connection": fields})],
    )
    responses.add(
        responses.PUT,
        f"{API}/sites/{SITE}/workbooks/wb1/connections",
        json={"connection": {"id": "c3"}},
        match=[matchers.json_params_matcher({"connectionLuids": ["c3"], "connection": fields})],
    )
    c.update_connections("datasource", "ds1", ["c1", "c2"], fields)
    c.update_connections("workbook", "wb1", ["c3"], fields)
    assert len(responses.calls) == 3
