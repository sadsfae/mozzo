from unittest.mock import patch

import pytest
from test_helpers import make_mock_response
from test_main_dispatch import run_main

CSRF_BODY = "Error: Could not commit command - Invalid or missing CSRF cookie!"
ERROR_BODY = (
    "<DIV CLASS='errorMessage'>Sorry, but you are not authorized to "
    "commit the specified command</DIV>"
)


def test_post_success_does_not_count(client):
    with patch.object(
        client.session,
        "post",
        return_value=make_mock_response(text="Command successfully submitted"),
    ):
        client._post_cmd({"cmd_typ": 33, "host": "h1"})

    assert client.failed_commands == 0


def test_post_csrf_rejection_counts(client):
    with patch.object(
        client.session,
        "post",
        return_value=make_mock_response(text=CSRF_BODY),
    ):
        client._post_cmd({"cmd_typ": 33, "host": "h1"})

    assert client.failed_commands == 1


def test_post_error_page_counts(client):
    with patch.object(
        client.session, "post", return_value=make_mock_response(text=ERROR_BODY)
    ):
        client._post_cmd({"cmd_typ": 33, "host": "h1"})

    assert client.failed_commands == 1


def test_post_http_error_counts(client):
    import requests

    with patch.object(
        client.session,
        "post",
        side_effect=requests.exceptions.ConnectionError("refused"),
    ):
        client._post_cmd({"cmd_typ": 33, "host": "h1"})

    assert client.failed_commands == 1


def test_main_failed_command_exits_one(mock_config_file, monkeypatch, capsys):
    def _failing_post(url, **kwargs):
        return make_mock_response(text=ERROR_BODY)

    with pytest.raises(SystemExit) as exc:
        run_main(
            ["--disable-alerts", "--host", "host1.example.com", "--service", "HTTP"],
            mock_config_file,
            monkeypatch,
            post=_failing_post,
        )

    assert exc.value.code == 1
    assert "success message not found" in capsys.readouterr().out


def test_main_successful_command_exits_zero(mock_config_file, monkeypatch, capsys):
    def _post(url, **kwargs):
        return make_mock_response(text="Command successfully submitted")

    run_main(
        ["--disable-alerts", "--host", "host1.example.com", "--service", "HTTP"],
        mock_config_file,
        monkeypatch,
        post=_post,
    )

    assert "successfully submitted" in capsys.readouterr().out


def test_main_ack_all_partial_failure_exits_one(mock_config_file, monkeypatch, capsys):
    # host ack succeeds, the service ack fails: every command is still
    # attempted, and the process exits non-zero.
    calls = []
    outcomes = [
        make_mock_response(text="Command successfully submitted"),
        make_mock_response(text=ERROR_BODY),
    ]

    def _post(url, **kwargs):
        calls.append(kwargs.get("data", {}))
        return outcomes[len(calls) - 1]

    with pytest.raises(SystemExit) as exc:
        run_main(
            ["--ack", "--all"],
            mock_config_file,
            monkeypatch,
            post=_post,
        )

    assert exc.value.code == 1
    assert len(calls) == 2
    assert calls[0]["cmd_typ"] == 33
    assert calls[1]["cmd_typ"] == 34
    out = capsys.readouterr().out
    assert "Acknowledged 1 host(s)" in out
    assert "Acknowledged 1 service(s)" in out
