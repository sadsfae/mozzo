from unittest.mock import patch

import pytest
from test_helpers import make_mock_response, make_service_entry


def hostlist_response(hosts):
    return make_mock_response(json_data={"data": {"hostlist": {h: {} for h in hosts}}})


def test_short_host_resolves_to_fqdn(client):
    hosts = hostlist_response(["host01.example.com", "other.example.com"])
    cmd = make_mock_response(text="Your command request was successfully submitted")

    with patch.object(client.session, "get", return_value=hosts), patch.object(
        client.session, "post", return_value=cmd
    ) as mock_post:
        client.toggle_alerts(enable=False, host="host01", service="HTTP")

    payload = mock_post.call_args.kwargs["data"]
    assert payload["host"] == "host01.example.com"
    assert payload["service"] == "HTTP"
    assert payload["cmd_typ"] == 23


def test_exact_fqdn_passes_through_with_canonical_case(client):
    hosts = hostlist_response(["host01.example.com"])
    cmd = make_mock_response(text="Your command request was successfully submitted")

    with patch.object(client.session, "get", return_value=hosts), patch.object(
        client.session, "post", return_value=cmd
    ) as mock_post:
        client.toggle_alerts(enable=False, host="HOST01.EXAMPLE.COM", service="HTTP")

    payload = mock_post.call_args.kwargs["data"]
    assert payload["host"] == "host01.example.com"


def test_unknown_host_exits_without_posting(client, capsys):
    hosts = hostlist_response(["host01.example.com"])

    with pytest.raises(SystemExit) as exc, patch.object(
        client.session, "get", return_value=hosts
    ), patch.object(client.session, "post") as mock_post:
        client.ack_host("missing.example.com")

    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "not found" in out
    # A dotted input already carries the full hostname: no hint needed.
    assert "Use the full hostname" not in out
    mock_post.assert_not_called()


def test_ambiguous_short_host_lists_candidates(client, capsys):
    hosts = hostlist_response(["host01.rdu2.example.com", "host01.rdu3.example.com"])

    with pytest.raises(SystemExit) as exc, patch.object(
        client.session, "get", return_value=hosts
    ), patch.object(client.session, "post") as mock_post:
        client.set_downtime_host("host01")

    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "ambiguous" in out
    assert "host01.rdu2.example.com" in out
    assert "host01.rdu3.example.com" in out
    mock_post.assert_not_called()


def test_dotted_host_never_short_matches(client, capsys):
    # An FQDN missing from Nagios must not resolve to a same-label host:
    # that would silently target a different machine than the one named.
    hosts = hostlist_response(["host01.labs.example.com"])

    with pytest.raises(SystemExit) as exc, patch.object(
        client.session, "get", return_value=hosts
    ), patch.object(client.session, "post") as mock_post:
        client.toggle_alerts(
            enable=False, host="host01.other.example.com", service="HTTP"
        )

    assert exc.value.code == 1
    assert "not found" in capsys.readouterr().out
    mock_post.assert_not_called()


def test_ack_all_services_resolves_short_host(client, capsys):
    hosts = hostlist_response(["host01.example.com"])
    servicelist = make_mock_response(
        json_data={
            "data": {
                "servicelist": {
                    "host01.example.com": {
                        "HTTP": make_service_entry(status=16),
                    }
                }
            }
        }
    )
    cmd = make_mock_response(text="Your command request was successfully submitted")

    def _get(url, params=None, **kwargs):
        params = params or {}
        if params.get("query") == "hostlist":
            return hosts
        return servicelist

    with patch.object(client.session, "get", side_effect=_get), patch.object(
        client.session, "post", return_value=cmd
    ) as mock_post:
        client.ack_all_services("host01")

    assert mock_post.call_count == 2
    posted = [c.kwargs["data"] for c in mock_post.call_args_list]
    assert all(p["host"] == "host01.example.com" for p in posted)
    assert posted[0]["cmd_typ"] == 33
    assert posted[1]["cmd_typ"] == 34


def test_resolve_host_fetches_hostlist_once(client):
    hosts = hostlist_response(["host01.example.com"])

    with patch.object(client.session, "get", return_value=hosts) as mock_get:
        assert client._resolve_host("host01") == "host01.example.com"
        assert client._resolve_host("host01.example.com") == "host01.example.com"

    assert mock_get.call_count == 1


def test_post_failure_surfaces_nagios_error_message(client, capsys):
    body = (
        "<DIV CLASS='errorMessage'>Sorry, but you are not authorized to "
        "commit the specified command<BR>for command #23</DIV>"
    )

    with patch.object(
        client.session, "post", return_value=make_mock_response(text=body)
    ):
        client._post_cmd({"cmd_typ": 23, "host": "h1", "service": "HTTP"})

    out = capsys.readouterr().out
    assert "success message not found" in out
    assert "not authorized to commit the specified command for command #23" in out


def test_post_failure_without_error_div_keeps_plain_warning(client, capsys):
    with patch.object(
        client.session,
        "post",
        return_value=make_mock_response(text="<p>Some other error</p>"),
    ):
        client._post_cmd({"cmd_typ": 23, "host": "h1", "service": "HTTP"})

    out = capsys.readouterr().out
    assert "success message not found" in out
    assert "Nagios said" not in out
