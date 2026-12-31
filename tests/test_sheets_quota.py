"""Sheets quota errors (HTTP 429) are waited out; everything else is raised."""
import gspread
import pytest

from src import sheets


def _error(status):
    class Resp:
        status_code = status
        text = "x"

        def json(self):
            return {"error": {"code": status, "message": "x", "status": "x"}}

    return gspread.exceptions.APIError(Resp())


@pytest.fixture
def client(monkeypatch):
    calls, waits = [], []
    outcomes = []

    def request(self, *args, **kwargs):
        calls.append(args)
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(gspread.HTTPClient, "request", request)
    monkeypatch.setattr(sheets.time, "sleep", waits.append)
    c = sheets.QuotaRetryHTTPClient.__new__(sheets.QuotaRetryHTTPClient)
    return c, outcomes, calls, waits


def test_quota_error_is_retried_until_it_clears(client):
    c, outcomes, calls, waits = client
    outcomes += [_error(429), _error(429), "ok"]
    assert c.request("get", "url") == "ok"
    assert len(calls) == 3 and waits == [5, 10]


def test_waits_cover_the_one_minute_quota_window_then_give_up(client):
    c, outcomes, calls, waits = client
    outcomes += [_error(429)] * 5
    with pytest.raises(gspread.exceptions.APIError):
        c.request("get", "url")
    assert len(calls) == 5 and sum(waits) >= 60


def test_other_errors_are_not_retried(client):
    c, outcomes, calls, waits = client
    outcomes += [_error(500)]
    with pytest.raises(gspread.exceptions.APIError):
        c.request("post", "url")
    assert len(calls) == 1 and waits == []
