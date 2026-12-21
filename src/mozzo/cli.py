# -*- coding: utf-8 -*-
import argparse
import csv
import datetime
import io
import json
import os
import re
import sys
from urllib.parse import urlsplit

import requests
import urllib3
import yaml
from mozzo import __version__

# Force UTF-8 output to prevent emoji Mojibake (e.g. â instead of ❌)


def _force_utf8_stdout(stream):
    """Ensure a stream writes UTF-8, on 3.7+ (reconfigure) and 3.6 (rewrap buffer)."""
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8")
        return stream
    if hasattr(stream, "buffer"):  # Python 3.6 (EL8 platform-python)
        return io.TextIOWrapper(
            stream.buffer,
            encoding="utf-8",
            errors=getattr(stream, "errors", "strict"),
            line_buffering=getattr(stream, "line_buffering", False),
        )
    return stream


sys.stdout = _force_utf8_stdout(sys.stdout)


class TimeoutHTTPAdapter(requests.adapters.HTTPAdapter):
    """HTTPAdapter that sets a default timeout for all requests."""

    def __init__(self, timeout=60, *args, **kwargs):
        self.timeout = timeout
        super().__init__(*args, **kwargs)

    def send(self, request, **kwargs):
        # Use the instance timeout if no timeout is explicitly provided
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self.timeout
        return super().send(request, **kwargs)


PROXY_SCHEMES = ("http", "https", "socks4", "socks4a", "socks5", "socks5h")
SOCKS_SCHEMES = ("socks4", "socks4a", "socks5", "socks5h")


class ProxyError(Exception):
    pass


def redact_proxy(proxy):
    """Proxy URL with credentials stripped, for error messages."""
    if "://" not in proxy:
        return proxy.rsplit("@", 1)[-1]
    scheme, rest = proxy.split("://", 1)
    return f"{scheme}://{rest.rsplit('@', 1)[-1]}"


def normalize_proxy(proxy):
    """Map a configured proxy value to '' (no proxy) or a stripped URL."""
    if not proxy:
        return ""
    proxy = proxy.strip()
    return "" if proxy in ("none", "-") else proxy


def build_proxy_map(proxy):
    """Validate a proxy URL and build the requests proxy mapping.

    The same proxy covers both http and https destinations. SOCKS schemes
    need the optional PySocks module.

    Raises:
        ProxyError: Unsupported scheme, or missing host/port.
    """
    if not proxy:
        return {}
    try:
        parts = urlsplit(proxy)
    except ValueError:
        raise ProxyError(f"Invalid proxy URL: {redact_proxy(proxy)}")
    if parts.scheme not in PROXY_SCHEMES:
        raise ProxyError(
            f"Unsupported proxy scheme '{parts.scheme}' in {redact_proxy(proxy)}. "
            f"Use one of: {', '.join(PROXY_SCHEMES)} "
            "(e.g. socks5h://127.0.0.1:1080)"
        )
    try:
        port = parts.port
    except ValueError:
        raise ProxyError(f"Proxy URL has an invalid port: {redact_proxy(proxy)}")
    if not parts.hostname or not port:
        raise ProxyError(
            "Proxy URL must include a host and port "
            f"(e.g. socks5h://127.0.0.1:1080): {redact_proxy(proxy)}"
        )
    if parts.scheme in SOCKS_SCHEMES:
        try:
            import socks  # noqa: F401
        except ImportError:
            raise ProxyError(
                f"The 'PySocks' package is required for '{parts.scheme}' proxies. "
                "Install it (pip install PySocks) and try again."
            )
    return {"http": proxy, "https": proxy}


class MozzoNagiosClient:
    # Status emoji mappings (single source of truth)
    STATUS_EMOJIS = {
        "PENDING": "⏳",
        "OK": "✅",
        "WARNING": "⚠️ ",
        "CRITICAL": "❌",
        "UNKNOWN": "❓",
        "UP": "✅",
        "DOWN": "❌",
        "UNREACHABLE": "❓",
    }

    # Status and filter maps used throughout the class
    SERVICE_STATUS_MAP = {
        1: f"{STATUS_EMOJIS['PENDING']} PENDING",
        2: f"{STATUS_EMOJIS['OK']} OK",
        4: f"{STATUS_EMOJIS['WARNING']} WARNING",
        8: f"{STATUS_EMOJIS['UNKNOWN']} UNKNOWN",
        16: f"{STATUS_EMOJIS['CRITICAL']} CRITICAL",
    }

    HOST_STATUS_MAP = {
        0: f"{STATUS_EMOJIS['PENDING']} PENDING",
        2: f"{STATUS_EMOJIS['UP']} UP",
        4: f"{STATUS_EMOJIS['DOWN']} DOWN",
        8: f"{STATUS_EMOJIS['UNREACHABLE']} UNREACHABLE",
    }

    FILTER_MAP = {
        "PENDING": 1,
        "OK": 2,
        "WARNING": 4,
        "UNKNOWN": 8,
        "CRITICAL": 16,
    }

    ALERTING_SERVICE_FILTER = "warning critical unknown"
    ISSUE_STATUS_CODES = {4, 8, 16}
    ALERTING_HOST_FILTER = "down unreachable"
    HOST_ISSUE_STATUS_CODES = {4, 8}
    HOST_STATE_NAMES = {4: "DOWN", 8: "UNREACHABLE"}

    def __init__(self, config_path=None, message=None, days=None):
        config_file = self._find_config(config_path)
        if not config_file:
            print(
                "❌ Could not find config.yml.\n"
                "Please ensure config.yml exists in the current directory."
            )
            sys.exit(1)
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                self.config = yaml.safe_load(f)
        except Exception as e:
            print(f"❌ Error loading {config_file}: {e}")
            sys.exit(1)

        self.server = self.config.get("nagios_server", "").rstrip("/")
        self.cgi_path = self.config.get("nagios_cgi_path", "/nagios/cgi-bin").strip("/")
        self.auth = (
            self.config.get("nagios_username"),
            self.config.get("nagios_password"),
        )
        self.downtime_mins = self.config.get("default_downtime", 120)
        self.report_days = self.config.get("default_reporting_days", 365)
        self.verify_ssl = self.config.get("verify_ssl", True)
        if not self.verify_ssl:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        self.date_format = self.config.get("date_format", "%m-%d-%Y %H:%M:%S")
        self.cmd_url = f"{self.server}/{self.cgi_path}/cmd.cgi"
        self.json_url = f"{self.server}/{self.cgi_path}/statusjson.cgi"
        self.archive_url = f"{self.server}/{self.cgi_path}/archivejson.cgi"
        self.showlog_url = f"{self.server}/{self.cgi_path}/showlog.cgi"

        # Set the custom message or fallback to default
        self.message = message if message else "Action issued by Mozzo CLI"
        self.days = days
        self._hostlist_cache = None
        # Incremented only in _post_cmd; main() exits 1 when any commit failed.
        self.failed_commands = 0

        # Configure session with timeout adapter for all HTTP/HTTPS requests
        self.session = requests.Session()
        adapter = TimeoutHTTPAdapter()
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)

        # Optional outbound proxy (e.g. socks5h://127.0.0.1:1080). A
        # configured proxy is authoritative: without disabling trust_env,
        # requests lets http_proxy/https_proxy environment variables override
        # it. trust_env also gates the REQUESTS_CA_BUNDLE/CURL_CA_BUNDLE
        # lookup, so hoist that into verify_ssl.
        proxy = self.config.get("proxy", "")
        if proxy and not isinstance(proxy, str):
            print(
                "❌ 'proxy' in config.yml must be a proxy URL string "
                "(e.g. socks5h://127.0.0.1:1080)."
            )
            sys.exit(1)
        proxy = normalize_proxy(proxy)
        if proxy:
            try:
                self.session.proxies.update(build_proxy_map(proxy))
            except ProxyError as e:
                print(f"❌ {e}")
                sys.exit(1)
            self.session.trust_env = False
            ca_bundle = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get(
                "CURL_CA_BUNDLE"
            )
            if ca_bundle and self.verify_ssl is True:
                self.verify_ssl = ca_bundle

    def _find_config(self, provided_path):
        if provided_path and os.path.exists(provided_path):
            return provided_path

        search_paths = [
            os.path.expanduser("~/.config/mozzo/config.yml"),
            "/etc/mozzo/config.yml",
            "config.yml",
        ]

        for path in search_paths:
            if os.path.exists(path):
                return path
        return None

    def _normalize_timestamp(self, timestamp):
        """Convert millisecond timestamps to seconds if needed.

        Nagios CGI sometimes returns timestamps in milliseconds (>9999999999).
        This helper normalizes them to standard Unix seconds.
        """
        if timestamp > 9999999999:
            return timestamp / 1000.0
        return timestamp

    def _format_duration(self, last_change_ts):
        """Format a timestamp delta into human-readable duration.

        Args:
            last_change_ts: Unix timestamp of the last state change

        Returns:
            Formatted string like "5d 3h 42m 15s" or "N/A" if invalid
        """
        if last_change_ts <= 0:
            return "N/A"

        last_change_ts = self._normalize_timestamp(last_change_ts)
        now = datetime.datetime.now().timestamp()
        delta = datetime.timedelta(seconds=int(now - last_change_ts))
        hours, rem = divmod(delta.seconds, 3600)
        minutes, seconds = divmod(rem, 60)
        return f"{delta.days}d {hours}h {minutes}m {seconds}s"

    def _post_cmd(self, payload):
        payload["cmd_mod"] = 2
        payload["btnSubmit"] = "Commit"
        payload["com_author"] = self.auth[0]
        payload["com_data"] = self.message

        try:
            response = self.session.post(
                self.cmd_url, data=payload, auth=self.auth, verify=self.verify_ssl
            )
            response.raise_for_status()
            lower_text = response.text.lower()
            if "successfully submitted" in response.text:
                print("✅ Command successfully submitted to Nagios.")
            elif (
                "invalid or missing csrf cookie" in lower_text
                or "invalid form id" in lower_text
            ):
                # Nagios 4.5.12+ rejects external cmd.cgi clients (CSRF,
                # CVE-2026-48548). No non-vulnerable client-side handshake
                # works on stock 4.5.12+: the cookie cmd.cgi issues is dropped
                # by its own length gate (getcgi.c), so the server-side
                # opt-out is the only fix until upstream ships a correct flow.
                print(
                    "⚠️ Command rejected by Nagios cmd.cgi CSRF check "
                    "(Nagios 4.5.12+, CVE-2026-48548). On 4.5.13+ set "
                    "cgi_cookie_fail_open=1 in cgi.cfg (that re-opens the "
                    "CVE; prefer a fixed release), or run <= 4.5.11 "
                    "(also unpatched). See issue #70."
                )
                self.failed_commands += 1
            else:
                # Surface cmd.cgi's own error text (e.g. its authorization
                # page for an unknown host) instead of guessing permissions.
                err = re.search(
                    r"<div[^>]*class=['\"]errorMessage['\"][^>]*>(.*?)</div>",
                    response.text,
                    re.IGNORECASE | re.DOTALL,
                )
                detail = ""
                if err:
                    stripped = re.sub(r"<[^>]+>", " ", err.group(1))
                    detail = f" Nagios said: {' '.join(stripped.split())}"
                print(
                    "⚠️ Command sent, but success message not found. "
                    f"Check permissions.{detail}"
                )
                self.failed_commands += 1
        except requests.exceptions.RequestException as e:
            print(f"❌ HTTP Error submitting command: {e}")
            self.failed_commands += 1

    def _get_json(self, params):
        try:
            response = self.session.get(
                self.json_url, params=params, auth=self.auth, verify=self.verify_ssl
            )
            response.raise_for_status()
            return response.json()
        except requests.exceptions.RequestException as e:
            print(f"❌ HTTP Error fetching data: {e}")
            sys.exit(1)

    def _get_downtime_windows(self):
        now = datetime.datetime.now()
        if self.days is not None:
            end = now + datetime.timedelta(days=self.days)
        else:
            end = now + datetime.timedelta(minutes=self.downtime_mins)
        return now.strftime(self.date_format), end.strftime(self.date_format)

    def _get_status_text(self, status_code, is_host=False):
        """Get human-readable status text for a status code.

        Args:
            status_code: Numeric status code from Nagios
            is_host: If True, use HOST_STATUS_MAP, else SERVICE_STATUS_MAP

        Returns:
            Formatted status string with emoji, or fallback format
        """
        if is_host:
            return self.HOST_STATUS_MAP.get(status_code, f"CODE_{status_code}")
        return self.SERVICE_STATUS_MAP.get(status_code, f"[{status_code}]")

    def _is_handled(self, details):
        """Check if an alert is already handled (acked, in downtime, or silenced)."""
        if details.get("problem_has_been_acknowledged") or details.get(
            "has_been_acknowledged", False
        ):
            return True
        if details.get("scheduled_downtime_depth", 0) > 0:
            return True
        if not details.get("notifications_enabled", True):
            return True
        return False

    def _fetch_alerting_services(self, host=None):
        params = {
            "query": "servicelist",
            "details": "true",
            "servicestatus": self.ALERTING_SERVICE_FILTER,
        }
        if host:
            params["hostname"] = host
        return self._get_json(params).get("data", {}).get("servicelist", {})

    def _iter_alerting_services(self, services, skip_handled=True):
        """Yield (host, svc_name, status_code, details) for alerting services.

        Iterates the servicelist payload, keeping services whose status is a
        real issue (WARNING/UNKNOWN/CRITICAL). When skip_handled is True,
        services already acknowledged, in downtime, or silenced are dropped.
        """
        for host, svc_dict in services.items():
            for svc_name, details in svc_dict.items():
                status_code = details.get("status")
                if status_code not in self.ISSUE_STATUS_CODES:
                    continue
                if skip_handled and self._is_handled(details):
                    continue
                yield host, svc_name, status_code, details

    def _fetch_alerting_hosts(self):
        params = {
            "query": "hostlist",
            "details": "true",
            "hoststatus": self.ALERTING_HOST_FILTER,
        }
        return self._get_json(params).get("data", {}).get("hostlist", {})

    def _iter_alerting_hosts(self, hosts, skip_handled=True):
        """Yield (host, status_code, details) for alerting hosts.

        Iterates the hostlist payload, keeping hosts whose status is DOWN or
        UNREACHABLE. When skip_handled is True, hosts already acknowledged, in
        downtime, or silenced are dropped.
        """
        for host, details in hosts.items():
            status_code = details.get("status")
            if status_code not in self.HOST_ISSUE_STATUS_CODES:
                continue
            if skip_handled and self._is_handled(details):
                continue
            yield host, status_code, details

    def _format_downtime_duration(self):
        """Format downtime duration string based on config.

        Returns:
            String like "5 days" or "120m" based on self.days setting
        """
        return (
            f"{self.days} days" if self.days is not None else f"{self.downtime_mins}m"
        )

    def _print_toggle_action(self, enable, target_description):
        """Print enable/disable notification message.

        Args:
            enable: True for enabling, False for disabling
            target_description: Description of what's being toggled
        """
        action = "Enabling" if enable else "Disabling"
        print(f"{action} notifications for {target_description}...")

    def _matches_host(self, candidate_host, target_host):
        """Check if candidate hostname matches target (FQDN or shortname).

        Args:
            candidate_host: Hostname to check
            target_host: Target hostname to match against

        Returns:
            True if hosts match (exact or shortname match)
        """
        candidate_short = candidate_host.split(".")[0].lower()
        candidate_lower = candidate_host.lower()
        target_short = target_host.split(".")[0].lower()
        target_lower = target_host.lower()

        return candidate_lower == target_lower or candidate_short == target_short

    def _resolve_host(self, host):
        """Resolve a hostname to the canonical hostname Nagios knows.

        cmd.cgi and statusjson.cgi match hostnames exactly: a short name
        posted to cmd.cgi is rejected as an authorization error and the
        command never reaches Nagios. An exact match (case-insensitive)
        passes through; a unique short-name match resolves to its FQDN.

        Args:
            host: Hostname from the CLI

        Returns:
            The canonical hostname, or exits with an error when the host
            is unknown or a short name matches more than one host.
        """
        if self._hostlist_cache is None:
            self._hostlist_cache = (
                self._get_json({"query": "hostlist"})
                .get("data", {})
                .get("hostlist", {})
            )
        hosts = self._hostlist_cache
        exact = next((h for h in hosts if h.lower() == host.lower()), None)
        if exact:
            return exact
        if "." not in host:
            matches = [h for h in hosts if self._matches_host(h, host)]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                print(
                    f"❌ Host '{host}' is ambiguous; it matches: "
                    f"{', '.join(sorted(matches))}"
                )
                sys.exit(1)
        # A dotted name that missed the exact match stays an error: a
        # short-name fallback could target a different host than named.
        hint = "" if "." in host else " Use the full hostname."
        print(f"❌ Host '{host}' not found in Nagios.{hint}")
        sys.exit(1)

    def _build_ack_payload(self, host, service=None):
        """Build acknowledgement command payload.

        Args:
            host: Target host
            service: Optional service name (None for host ack)

        Returns:
            Dictionary payload for cmd.cgi
        """
        payload = {
            "cmd_typ": 34 if service else 33,
            "host": host,
            "sticky_ack": "on",
            # cmd.cgi parses send_notification/persistent as checkbox presence
            # (value ignored): send both to keep acks persistent and send the
            # ack notification (the web form defaults to notification on,
            # persistent off).
            "send_notification": "on",
            "persistent": "on",
        }
        if service:
            payload["service"] = service
        return payload

    def _build_downtime_payload(self, host, service=None, all_services=False):
        """Build downtime command payload.

        Args:
            host: Target host
            service: Optional service name
            all_services: If True, schedules downtime for host + all services

        Returns:
            Dictionary payload for cmd.cgi
        """
        start, end = self._get_downtime_windows()

        if all_services:
            cmd_typ = 86
            service_val = "all"
        elif service:
            cmd_typ = 56
            service_val = service
        else:
            cmd_typ = 55
            service_val = None

        payload = {
            "cmd_typ": cmd_typ,
            "host": host,
            "fixed": 1,
            "start_time": start,
            "end_time": end,
        }

        if service_val:
            payload["service"] = service_val

        return payload

    def _build_service_result(self, host, service_name, details):
        """Build standardized service result dictionary.

        Args:
            host: Host name
            service_name: Service description
            details: Service details from API

        Returns:
            Dictionary with service result data
        """
        status_code = details.get("status")
        status_text = self._get_status_text(status_code, is_host=False)

        return {
            "host": host,
            "service": service_name,
            "status_code": status_code,
            "status": status_text,
            "plugin_output": details.get("plugin_output", ""),
            "long_plugin_output": details.get("long_plugin_output", ""),
        }

    def _fetch_availability_data(self, host, service=None, days=365):
        """Fetch availability data from archive API.

        Args:
            host: Target host
            service: Optional service name (None for host availability)
            days: Number of days to query

        Returns:
            Dictionary with availability percentages, or None on error
        """
        now_dt = datetime.datetime.now()
        start_dt = now_dt - datetime.timedelta(days=days)

        arch_params = {
            "query": "availability",
            "availabilityobjecttype": "services" if service else "hosts",
            "hostname": host,
            "starttime": int(start_dt.timestamp()),
            "endtime": int(now_dt.timestamp()),
            "assumeinitialstate": "true",
            "assumestateretention": "true",
            "assumestatesduringnagiosdowntime": "true",
        }

        if service:
            arch_params["servicedescription"] = service

        try:
            arch_resp = self.session.get(
                self.archive_url,
                params=arch_params,
                auth=self.auth,
                verify=self.verify_ssl,
            )

            if arch_resp.status_code != 200:
                return None

            arch_data = arch_resp.json()
            avail_key = "service" if service else "host"
            avail = arch_data.get("data", {}).get(avail_key, {})

            if not avail:
                return None

            if service:
                if avail.get("description") != service:
                    return {"_debug_raw_dump": arch_data}

                t_ok = avail.get("time_ok", 0)
                t_warn = avail.get("time_warning", 0)
                t_unk = avail.get("time_unknown", 0)
                t_crit = avail.get("time_critical", 0)
                t_nodata = avail.get("time_indeterminate_nodata", 0)
                t_notrunning = avail.get("time_indeterminate_notrunning", 0)
                total_time = t_ok + t_warn + t_unk + t_crit + t_nodata + t_notrunning

                if total_time > 0:
                    return {
                        "percent_ok": (t_ok / total_time) * 100,
                        "percent_warning": (t_warn / total_time) * 100,
                        "percent_unknown": (t_unk / total_time) * 100,
                        "percent_critical": (t_crit / total_time) * 100,
                    }
            else:
                if not (avail.get("name") == host or avail.get("host_name") == host):
                    return None

                t_up = avail.get("time_up", 0)
                t_down = avail.get("time_down", 0)
                t_unreach = avail.get("time_unreachable", 0)
                t_nodata = avail.get("time_indeterminate_nodata", 0)
                t_notrunning = avail.get("time_indeterminate_notrunning", 0)
                total_time = t_up + t_down + t_unreach + t_nodata + t_notrunning

                if total_time > 0:
                    return {
                        "percent_up": (t_up / total_time) * 100,
                        "percent_down": (t_down / total_time) * 100,
                        "percent_unreachable": (t_unreach / total_time) * 100,
                    }

            return None

        except requests.exceptions.RequestException:
            return None

    def _print_uptime_report(self, report_data, output_format, is_host=False):
        """Print uptime/availability report in requested format.

        Args:
            report_data: Dictionary with report information
            output_format: One of "json", "csv", "text"
            is_host: True for host reports, False for service reports
        """
        if output_format == "json":
            print(json.dumps(report_data, indent=2))
        elif output_format == "csv":
            report_data.pop("_debug_raw_dump", None)
            writer = csv.DictWriter(sys.stdout, fieldnames=report_data.keys())
            writer.writeheader()
            writer.writerow(report_data)
        else:
            days = report_data.get("availability_days", 365)

            if is_host:
                print(f"\n--- Host Status & Uptime: '{report_data['host']}' ---")
                print(f"Status        : {report_data['status']}")
                print(f"State Duration: {report_data['duration']}")
                print(f"Output        : {report_data['output']}")
                print(f"\n--- {days}-Day Availability Report ---")

                if report_data.get("percent_up") is not None:
                    print(f"{'State':<12} | {'% Total Time':<15}")
                    print("-" * 32)
                    print(f"{'UP':<12} | {report_data['percent_up']:.3f}%")
                    print(f"{'DOWN':<12} | {report_data['percent_down']:.3f}%")
                    print(
                        f"{'UNREACHABLE':<12} | "
                        f"{report_data['percent_unreachable']:.3f}%"
                    )
            else:
                host = report_data.get("host")
                service = report_data.get("service")
                print(f"\n--- Status & Uptime: '{service}' on '{host}' ---")
                print(f"Status        : {report_data['status']}")
                print(f"State Duration: {report_data['duration']}")
                print(f"Output        : {report_data['output']}")
                print(f"\n--- {days}-Day Availability Report ---")

                if report_data.get("percent_ok") is not None:
                    print(f"{'State':<10} | {'% Total Time':<15}")
                    print("-" * 30)
                    print(f"{'OK':<10} | {report_data['percent_ok']:.3f}%")
                    print(f"{'WARNING':<10} | {report_data['percent_warning']:.3f}%")
                    print(f"{'UNKNOWN':<10} | {report_data['percent_unknown']:.3f}%")
                    print(f"{'CRITICAL':<10} | {report_data['percent_critical']:.3f}%")

    def ack_service(self, host, service):
        host = self._resolve_host(host)
        print(f"Acknowledging service '{service}' on host '{host}'...")
        payload = self._build_ack_payload(host, service=service)
        self._post_cmd(payload)

    def ack_host(self, host):
        host = self._resolve_host(host)
        print(f"Acknowledging host '{host}'...")
        payload = self._build_ack_payload(host)
        self._post_cmd(payload)

    def ack_all_services(self, host):
        host = self._resolve_host(host)
        print(f"Fetching all services for '{host}' to acknowledge...")
        services = (
            self._get_json({"query": "servicelist", "hostname": host})
            .get("data", {})
            .get("servicelist", {})
            .get(host, {})
        )
        if not services:
            print(f"No services found for host '{host}'.")
            return
        self.ack_host(host)
        for svc in services.keys():
            self.ack_service(host, svc)

    def acknowledge_all_alerting_problems(self):
        print("--- Acknowledging All Alerting Problems ---")

        hosts = self._fetch_alerting_hosts()
        services = self._fetch_alerting_services()

        host_targets = []
        service_targets = []
        skipped_hosts = 0
        skipped_services = 0

        for host, _, details in self._iter_alerting_hosts(hosts, skip_handled=False):
            if self._is_handled(details):
                skipped_hosts += 1
                continue
            host_targets.append(host)

        for host, svc_name, _, details in self._iter_alerting_services(
            services, skip_handled=False
        ):
            if self._is_handled(details):
                skipped_services += 1
                continue
            service_targets.append((host, svc_name))

        if skipped_hosts:
            print(f"Skipped {skipped_hosts} host(s)")
        if skipped_services:
            print(f"Skipped {skipped_services} service(s)")

        if not host_targets and not service_targets:
            print("No unhandled alerting problems to acknowledge.")
            return 0

        for host in host_targets:
            self._post_cmd(self._build_ack_payload(host))
        for host, svc_name in service_targets:
            self._post_cmd(self._build_ack_payload(host, service=svc_name))

        if host_targets:
            print(f"Acknowledged {len(host_targets)} host(s)")
        if service_targets:
            print(f"Acknowledged {len(service_targets)} service(s)")
        print(
            f"--- Acknowledged "
            f"{len(host_targets) + len(service_targets)} problem(s) ---"
        )
        return len(host_targets) + len(service_targets)

    def set_downtime_service(self, host, service):
        host = self._resolve_host(host)
        duration_str = self._format_downtime_duration()
        print(
            f"Setting {duration_str} downtime for service "
            f"'{service}' on '{host}'..."
        )
        payload = self._build_downtime_payload(host, service=service)
        self._post_cmd(payload)

    def set_downtime_host(self, host):
        host = self._resolve_host(host)
        duration_str = self._format_downtime_duration()
        print(f"Setting {duration_str} downtime for host '{host}'...")
        payload = self._build_downtime_payload(host)
        self._post_cmd(payload)

    def set_downtime_all(self, host):
        host = self._resolve_host(host)
        duration_str = self._format_downtime_duration()
        print(
            f"Setting {duration_str} downtime for host '{host}' "
            "AND all its services..."
        )
        payload = self._build_downtime_payload(host, all_services=True)
        self._post_cmd(payload)

    def toggle_alerts(self, enable=True, host=None, service=None, all_services=False):
        if host:
            host = self._resolve_host(host)
            if all_services:
                cmd_typ = 28 if enable else 29
                self._print_toggle_action(enable, f"all services on '{host}'")
                self._post_cmd({"cmd_typ": cmd_typ, "host": host})
            elif service:
                cmd_typ = 22 if enable else 23
                self._print_toggle_action(enable, f"'{service}' on '{host}'")
                self._post_cmd(
                    {
                        "cmd_typ": cmd_typ,
                        "host": host,
                        "service": service,
                    }
                )
            else:
                cmd_typ = 24 if enable else 25
                self._print_toggle_action(enable, f"host '{host}'")
                self._post_cmd({"cmd_typ": cmd_typ, "host": host})
        else:
            self._print_toggle_action(enable, "global notifications")
            self._post_cmd({"cmd_typ": 12 if enable else 11})

    def show_unhandled(self):
        print("\n--- Unhandled Alerts ---")

        hosts = self._fetch_alerting_hosts()
        services = self._fetch_alerting_services()

        host_states = self.HOST_STATE_NAMES
        issue_states = {4: "WARNING", 8: "UNKNOWN", 16: "CRITICAL"}

        unhandled_hosts = list(self._iter_alerting_hosts(hosts, skip_handled=True))
        unhandled = list(self._iter_alerting_services(services, skip_handled=True))

        if not unhandled_hosts and not unhandled:
            print("🎉 No unhandled alerts found!")
            return

        # Group by host for lazy host detail loading
        hosts_with_issues = {item[0] for item in unhandled}
        host_data = {}
        for host in hosts_with_issues:
            host_data[host] = (
                self._get_json({"query": "host", "hostname": host})
                .get("data", {})
                .get("host", {})
            )

        found = False
        for host, status_code, details in unhandled_hosts:
            found = True
            print(
                f"[{host_states[status_code]}] {host}\n"
                f"    Output: {details.get('plugin_output')}"
            )

        # Display, skipping if the host itself is handled
        for host, svc_name, status_code, details in unhandled:
            if self._is_handled(host_data.get(host, {})):
                continue

            found = True
            print(
                f"[{issue_states[status_code]}] {host} -> {svc_name}\n"
                f"    Output: {details.get('plugin_output')}"
            )

        if not found:
            print("🎉 No unhandled alerts found!")

    def show_service_issues(self, host=None):
        print("\n--- List Service Issues ---")

        # Intentionally reuses the shared alerting fetch (server-side
        # servicestatus filter, details=true) that acknowledge_all and
        # show_unhandled use. This changes the query vs the old client-side
        # details=false filter, but the issue set is identical: the generator
        # re-filters on ISSUE_STATUS_CODES.
        services = self._fetch_alerting_services(host=host)

        grouped = {}
        for current_host, svc_name, status_code, _ in self._iter_alerting_services(
            services, skip_handled=False
        ):
            grouped.setdefault(current_host, []).append((svc_name, status_code))

        if not grouped:
            print("🎉 No service issues found!")
            return

        for current_host, issues in grouped.items():
            print(f"{current_host}:")
            for svc_name, status_code in issues:
                print(
                    f"    {self.SERVICE_STATUS_MAP[status_code]} "
                    f"for service: {svc_name}"
                )

    def _print_service_results(
        self, results, output_format, show_output, header_text, secondary_key
    ):
        """Helper method to format and print service results consistently."""
        if output_format == "json":
            print(json.dumps(results, indent=2))
        elif output_format == "csv":
            writer = csv.DictWriter(
                sys.stdout,
                fieldnames=["host", "service", "status_code", "status"],
            )
            writer.writeheader()
            writer.writerows(
                [
                    {k: r[k] for k in ["host", "service", "status_code", "status"]}
                    for r in results
                ]
            )
        else:
            print(f"\n--- {header_text} ---")
            for r in results:
                extended_out = (
                    f"\n{'-' * 70}\n{r.get('plugin_output', '')}\n"
                    f"{r.get('long_plugin_output', '')}\n"
                    if show_output
                    else ""
                )
                print(
                    f"{'-' * 70}\n{r['status']:<12} | "
                    f"{r[secondary_key]}{extended_out}".strip()
                )
            print("-" * 70)

    def show_host_services(
        self,
        host,
        service=None,
        show_output=False,
        output_filter=None,
        output_format="text",
    ):
        """Displays services for a specific host, optionally filtered."""
        params = {
            "query": "servicelist",
            "hostname": host,
            "details": "true",
        }
        response = self._get_json(params)
        services = response.get("data", {}).get("servicelist", {}).get(host, {})

        if not services:
            print(f"⚠️  No services found for host '{host}'.", file=sys.stderr)
            return

        target_status = (
            self.FILTER_MAP.get(output_filter.upper()) if output_filter else None
        )

        results = []
        for svc_name, details in services.items():
            if service and svc_name != service:
                continue

            status_code = details.get("status")

            if target_status and status_code != target_status:
                continue

            result = self._build_service_result(host, svc_name, details)
            results.append(result)

        if not results:
            if output_filter:
                msg = f"no services match the filter '{output_filter}'"
            else:
                msg = f"service '{service}' not found"
            print(
                f"⚠️  On host '{host}': {msg}.",
                file=sys.stderr,
            )
            return

        header = (
            f"Monitored Service: '{service}' on '{host}'"
            if service
            else f"Monitored Services for Host: '{host}'"
        )
        self._print_service_results(
            results,
            output_format,
            show_output,
            header,
            secondary_key="service",
        )

    def show_single_service(
        self,
        service=None,
        show_output=False,
        output_filter=None,
        output_format="text",
    ):
        """Displays a specific service, across all hosts."""
        if not service:
            print(
                "⚠️  No service specified. We should never be here.",
                file=sys.stderr,
            )
            return

        params = {
            "query": "servicelist",
            "details": "true",
            "servicedescription": service,
        }

        response = self._get_json(params)
        services = response.get("data", {}).get("servicelist", {})

        if not services:
            print(
                f"⚠️  No hosts found running service '{service}'.",
                file=sys.stderr,
            )
            return

        target_status = (
            self.FILTER_MAP.get(output_filter.upper()) if output_filter else None
        )

        results = []
        for system_name, details in services.items():
            if service in details:
                svc_details = details[service]
                status_code = svc_details.get("status")

                if target_status and status_code != target_status:
                    continue

                result = self._build_service_result(system_name, service, svc_details)
                results.append(result)

        if not results:
            msg = (
                f" using the specified filter '{output_filter}'"
                if output_filter
                else ""
            )
            print(
                f"⚠️  No results found for service '{service}'{msg}.",
                file=sys.stderr,
            )
            return

        header = f"Monitored Service: '{service}'"
        self._print_service_results(
            results, output_format, show_output, header, secondary_key="host"
        )

    def _show_uptime(self, query_params, data_key, is_host, output_format):
        """Fetch and display uptime/availability report (shared by host and service)."""
        days = query_params.get("_days", 365)
        api_params = {k: v for k, v in query_params.items() if not k.startswith("_")}
        response = self._get_json(api_params)
        data = response.get("data", {}).get(data_key, {})

        if not data:
            if is_host:
                print(f"Host '{query_params['hostname']}' not found.", file=sys.stderr)
            else:
                print(
                    f"Service '{query_params['servicedescription']}' "
                    f"on host '{query_params['hostname']}' not found.",
                    file=sys.stderr,
                )
            return

        status_code = data.get("status")
        status_text = self._get_status_text(status_code, is_host=is_host)
        plugin_output = data.get("plugin_output", "N/A")
        duration_str = self._format_duration(data.get("last_state_change", 0))

        if is_host:
            report_data = {
                "host": query_params["hostname"],
                "status": status_text,
                "duration": duration_str,
                "output": plugin_output,
                "availability_days": days,
                "percent_up": None,
                "percent_down": None,
                "percent_unreachable": None,
            }
            avail = self._fetch_availability_data(
                query_params["hostname"], service=None, days=days
            )
        else:
            report_data = {
                "host": query_params["hostname"],
                "service": query_params["servicedescription"],
                "status": status_text,
                "duration": duration_str,
                "output": plugin_output,
                "availability_days": days,
                "percent_ok": None,
                "percent_warning": None,
                "percent_unknown": None,
                "percent_critical": None,
            }
            avail = self._fetch_availability_data(
                query_params["hostname"],
                service=query_params["servicedescription"],
                days=days,
            )

        if avail:
            report_data.update(avail)

        self._print_uptime_report(report_data, output_format, is_host=is_host)

    def show_service_uptime(self, host, service, days=365, output_format="text"):
        self._show_uptime(
            {
                "query": "service",
                "hostname": host,
                "servicedescription": service,
                "_days": days,
            },
            data_key="service",
            is_host=False,
            output_format=output_format,
        )

    def show_host_uptime(self, host, days=365, output_format="text"):
        self._show_uptime(
            {"query": "host", "hostname": host, "_days": days},
            data_key="host",
            is_host=True,
            output_format=output_format,
        )

    def show_status(self):
        print("\n--- Nagios Core Status ---")
        prog = (
            self._get_json({"query": "programstatus"})
            .get("data", {})
            .get("programstatus", {})
        )
        status_map = {
            "Notifications Enabled": prog.get("enable_notifications"),
            "Active Service Checks": prog.get("execute_service_checks"),
            "Active Host Checks": prog.get("execute_host_checks"),
            "Event Handlers": prog.get("enable_event_handlers"),
        }
        for key, val in status_map.items():
            print(f"{key:<25}: {'✅ ENABLED' if val else '❌ DISABLED'}")
        print()

    def show_ack_history(self, host, service=None, days=7):
        """Displays full acknowledgement history by querying active comments."""
        # Use query=commentlist with details=true for reliable Status API data
        params = {"query": "commentlist", "details": "true"}
        start_ts = (datetime.datetime.now() - datetime.timedelta(days=days)).timestamp()

        print(f"\n--- Acknowledgement History ({days} days) ---")
        if service:
            print(f"Target: {host} -> {service}")
        else:
            print(f"Target: Host {host}")
        print("-" * 70)

        try:
            # Query active status for persistent comments
            resp = self._get_json(params)
            data = resp.get("data", {})
            comments_blob = data.get("commentlist") or data.get("comments") or {}

            # Correctly handle Nagios 4.4 dictionary iteration
            if isinstance(comments_blob, dict):
                comment_items = comments_blob.values()
            else:
                comment_items = comments_blob

            found_any = False
            for details in comment_items:
                # Ensure we have a valid data dictionary
                if not isinstance(details, dict):
                    continue

                # Type 4 is Acknowledgement
                if int(details.get("entry_type", 0)) != 4:
                    continue

                # Fix Millisecond timestamps (detect values > 10,000,000,000)
                entry_time = self._normalize_timestamp(
                    float(details.get("entry_time", 0))
                )

                if entry_time < start_ts:
                    continue

                log_host = details.get("host_name", "")
                if not self._matches_host(log_host, host):
                    continue

                is_match = False
                if service:
                    # Service acks must match description exactly
                    log_svc = details.get("service_description", "").lower()
                    if log_svc == service.lower():
                        is_match = True
                else:
                    # Host acks have empty service descriptions
                    if not details.get("service_description"):
                        is_match = True

                if is_match:
                    found_any = True
                    ts = datetime.datetime.fromtimestamp(entry_time).strftime(
                        self.date_format
                    )
                    author = details.get("author", "Unknown")
                    msg = details.get("comment_data", "N/A")

                    print(f"[{ts}] Author: {author}")
                    print(f"    Message: {msg}")
                    print("-" * 30)

            if not found_any:
                print("No persistent acknowledgements found for this time range.")

        except Exception as e:
            print(f"❌ Error fetching history from status API: {e}")

    def show_logs(self, days=1.0, full=False):
        """Display Nagios log entries for the specified time range.

        Args:
            days: Number of days to look back (default: 1.0 for 24 hours)
            full: If True, show all entries including CURRENT STATE (default: False)
        """
        import re

        start_ts = int(
            (datetime.datetime.now() - datetime.timedelta(days=days)).timestamp()
        )

        params = {
            "ts_start": start_ts,
            "ts_end": int(datetime.datetime.now().timestamp()),
        }

        try:
            response = self.session.get(
                self.showlog_url, params=params, auth=self.auth, verify=self.verify_ssl
            )
            response.raise_for_status()

            log_pattern = r"\[(\d{2}-\d{2}-\d{4}\s+\d{2}:\d{2}:\d{2})\]\s*([^\[<\n]+)"
            matches = re.findall(log_pattern, response.text)

            if not matches:
                print(f"No log entries found for the last {days} day(s).")
                return

            print(f"\n--- Nagios Log Entries (Last {days} day(s)) ---\n")

            filtered_count = 0
            displayed_count = 0

            for timestamp, message in matches:
                message = message.strip()
                if not message:
                    continue

                if not full:
                    if (
                        "CURRENT HOST STATE" in message
                        or "CURRENT SERVICE STATE" in message
                    ):
                        filtered_count += 1
                        continue

                status_icon = ""
                if "SERVICE ALERT" in message or "HOST ALERT" in message:
                    for status_key, icon in self.STATUS_EMOJIS.items():
                        if status_key in message.upper():
                            status_icon = f"{icon} "
                            break

                print(f"{status_icon}[{timestamp}] {message}")
                displayed_count += 1

            if displayed_count == 0:
                print("No alert entries found for the specified time range.")

        except requests.exceptions.RequestException as e:
            print(f"❌ Error fetching logs: {e}")


def main():
    parser = argparse.ArgumentParser(
        prog="mozzo", description="Mozzo - Nagios Core command line assistant"
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument("-c", "--config", type=str, help="Path to config.yml")
    parser.add_argument(
        "-m",
        "--message",
        type=str,
        help="Custom message for acknowledgements/downtime",
    )
    parser.add_argument("--ack", action="store_true", help="Acknowledge an alert")
    parser.add_argument(
        "--downtime",
        "--set-downtime",
        dest="downtime",
        action="store_true",
        help="Set downtime",
    )
    parser.add_argument("--host", type=str, help="Target host")
    parser.add_argument("--service", type=str, help="Target service")
    parser.add_argument(
        "--all-services", action="store_true", help="Apply to all services on host"
    )
    parser.add_argument(
        "--all", action="store_true", help="Acknowledge all unhandled host and service problems"
    )
    parser.add_argument(
        "--unhandled", action="store_true", help="List unhandled alerts"
    )
    parser.add_argument(
        "--service-issues", action="store_true", help="List services with issues"
    )
    parser.add_argument(
        "--status", action="store_true", help="Show status (global, host, or service)"
    )
    parser.add_argument(
        "--uptime",
        action="store_true",
        help="Show uptime/availability report for a service",
    )
    parser.add_argument(
        "--days",
        type=float,
        default=None,
        help="Number of days for availability report or history",
    )
    parser.add_argument(
        "--format",
        type=str,
        choices=["text", "json", "csv"],
        default="text",
        help="Output format (text, json, csv)",
    )
    parser.add_argument(
        "--disable-alerts", action="store_true", help="Disable notifications"
    )
    parser.add_argument(
        "--enable-alerts", action="store_true", help="Enable notifications"
    )
    parser.add_argument(
        "--show-output",
        default=False,
        action="store_true",
        help="Show check output; only used with --service",
    )
    parser.add_argument(
        "--output-filter",
        type=str.upper,
        choices=["PENDING", "OK", "WARNING", "UNKNOWN", "CRITICAL"],
        default=None,
        help="Limit results by status (e.g., OK, CRITICAL)",
    )
    parser.add_argument(
        "--ack-history",
        action="store_true",
        help="Show history of acknowledgements",
    )
    parser.add_argument(
        "--log",
        action="store_true",
        help="Show Nagios log entries",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Show raw log including state dumps (for debugging)",
    )

    args = parser.parse_args()

    # Guard against the silent-global-toggle pitfall: host-scoped mutating
    # commands require a host. Without one, toggle_alerts falls through to the
    # global branch and flips notifications for the whole Nagios instance.
    # Runs before the client is built so it does not depend on config state and
    # does not spin up a requests session for an invalid invocation.
    if (args.ack or args.downtime or args.enable_alerts or args.disable_alerts) and (
        args.service is not None or args.all_services
    ) and not args.host:
        parser.error("--service/--all-services require --host")

    client = MozzoNagiosClient(
        config_path=args.config, message=args.message, days=args.days
    )

    if args.unhandled:
        client.show_unhandled()
    elif args.service_issues:
        client.show_service_issues(args.host)
    elif args.status:
        if args.host and args.uptime:
            uptime_days = args.days if args.days is not None else client.report_days
            if args.service:
                client.show_service_uptime(
                    args.host, args.service, uptime_days, args.format
                )
            else:
                client.show_host_uptime(args.host, uptime_days, args.format)
        elif args.host:
            client.show_host_services(
                args.host,
                args.service,
                args.show_output,
                args.output_filter,
                args.format,
            )
        elif args.service:
            client.show_single_service(
                args.service, args.show_output, args.output_filter, args.format
            )
        else:
            client.show_status()
    elif args.disable_alerts:
        client.toggle_alerts(
            enable=False,
            host=args.host,
            service=args.service,
            all_services=args.all_services,
        )
    elif args.enable_alerts:
        client.toggle_alerts(
            enable=True,
            host=args.host,
            service=args.service,
            all_services=args.all_services,
        )
    elif args.ack and args.all:
        if args.service:
            parser.error("The argument '--all' cannot be combined with '--service'.")
        client.acknowledge_all_alerting_problems()
    elif args.ack and args.host:
        if args.all_services:
            client.ack_all_services(args.host)
        elif args.service:
            client.ack_service(args.host, args.service)
        else:
            client.ack_host(args.host)
    elif args.downtime and args.host:
        if args.all_services:
            client.set_downtime_all(args.host)
        elif args.service:
            client.set_downtime_service(args.host, args.service)
        else:
            client.set_downtime_host(args.host)
    elif args.ack_history and args.host:
        history_days = args.days if args.days is not None else client.report_days
        client.show_ack_history(args.host, args.service, history_days)
    elif args.log:
        log_days = args.days if args.days is not None else 1.0
        client.show_logs(log_days, full=args.full)
    else:
        parser.print_help()

    if client.failed_commands:
        sys.exit(1)


if __name__ == "__main__":
    main()
