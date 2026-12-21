# mozzo

A lightweight CLI for acknowledging and managing [Nagios Core](https://www.nagios.org/projects/nagios-core/) alerts and reporting via its native CGI scripts.

[![Flake8 Lint](https://github.com/sadsfae/mozzo/actions/workflows/flake8.yml/badge.svg)](https://github.com/sadsfae/mozzo/actions/workflows/flake8.yml)
[![Run Tests](https://github.com/sadsfae/mozzo/actions/workflows/pytest.yml/badge.svg)](https://github.com/sadsfae/mozzo/actions/workflows/pytest.yml)
[![PyPI version](https://badge.fury.io/py/mozzo.svg)](https://badge.fury.io/py/mozzo)

## About

Mozzo interacts with Nagios Core (4.x) via `cmd.cgi` and `statusjson.cgi` using standard HTTPS requests. It allows you to acknowledge alerts, schedule downtime, generate service/host uptime reporting and view statuses without needing to install specialized Nagios libraries or scrape HTML.

> [!NOTE]
> This is compatible with Nagios Core 4.4.x. Nagios Core 4.5.12+ rejects all external
> cmd.cgi clients (CVE-2026-48548): mozzo detects the rejection. On 4.5.13+ setting
> `cgi_cookie_fail_open=1` in `cgi.cfg` restores command submission but re-opens that CVE
> (prefer a fixed upstream release); running <= 4.5.11 also avoids the rejection but remains
> vulnerable.

## Table of Contents

- [Installation](#installation)
  - [Option 1: Run from Source (Standalone)](#option-1-run-from-source-standalone)
  - [Option 2: Install via pip](#option-2-install-via-pip)
  - [Option 3: Install via Pypi](#option-3-install-via-pypi)
- [Configuration](#configuration)
- [Usage](#usage)
  - [View Nagios Process Status](#view-nagios-process-status)
  - [List Unhandled or Alerting Problems](#list-unhandled-or-alerting-problems)
  - [List Service Issues](#list-service-issues)
  - [Acknowledge a Specific Service](#acknowledge-a-specific-service)
  - [Acknowledge a Host and all its Services](#acknowledge-a-host-and-all-its-services)
  - [Acknowledge All Alerting Problems](#acknowledge-all-alerting-problems)
  - [List Acknowledgement History for a Service](#list-acknowledgement-history-for-a-service)
  - [List Acknowledgement History for a Host](#list-acknowledgement-history-for-a-host)
  - [List Acknowledgement History for a Custom Timeframe](#list-acknowledgement-history-for-a-custom-timeframe)
  - [Set Downtime for a Specific Host](#set-downtime-for-a-specific-host)
  - [Set Downtime for a Host and all its Services](#set-downtime-for-a-host-and-all-its-services)
  - [Set Downtime for a Specific Service](#set-downtime-for-a-specific-service)
  - [Disable Alerting for a Specific Service](#disable-alerting-for-a-specific-service)
  - [Disable Alerting for all Services on a Host](#disable-alerting-for-all-services-on-a-host)
  - [Enable Alerting for all Services on a Host](#enable-alerting-for-all-services-on-a-host)
  - [Enable Alerting for a Specific Service](#enable-alerting-for-a-specific-service)
  - [Toggle Global Alerts](#toggle-global-alerts)
  - [Setting Ack or Downtime with a Custom Message](#setting-ack-or-downtime-with-a-custom-message)
  - [Acknowledging all Unhandled Issues](#acknowledging-all-unhandled-issues)
  - [Listing all Services by Host](#listing-all-services-by-host)
  - [Listing Service Details by Host](#listing-service-details-by-host)
  - [Listing Service Details on All Hosts](#listing-service-details-on-all-hosts)
  - [Listing Service Details with Output](#listing-service-details-with-output)
  - [Listing Service Details with Filter](#listing-service-details-with-filter)
  - [Viewing Nagios Logs](#viewing-nagios-logs)
- [Service Reporting and Uptime](#service-reporting-and-uptime)
  - [Uptime Reporting](#uptime-reporting)
    - [Report Uptime by Service](#report-uptime-by-service)
    - [Report Uptime by Host](#report-uptime-by-host)
  - [Exporting Report Data](#exporting-report-data)
- [Contributing](#contributing)

## Installation

### Option 1: Run from Source (Standalone)

You can clone the repository and run the script directly:

> [!NOTE]
> python3-requests and python3-pyyaml are required on your system

```bash
git clone https://github.com/sadsfae/mozzo.git
cd mozzo
chmod +x mozzo.py
./mozzo.py --help
```

### Option 2: Install via pip

Install in a virtual environment to make the `mozzo` command available anywhere:

```bash
git clone https://github.com/sadsfae/mozzo.git
cd mozzo
python -m venv .venv
source .venv/bin/activate
pip install .
mozzo --help
```

### Option 3: Install via Pypi

```bash
python -m venv mozzo
. !$/bin/activate
pip install mozzo
```

## Configuration

Mozzo requires a configuration file named `config.yml`. It will search for this file in the following order:

1. `~/.config/mozzo/config.yml`
2. `./config.yml` (Current directory)
3. `/etc/mozzo/config.yml`

> [!TIP]
> Copy the example `config.yml` and edit it first.

```bash
mkdir -p ~/.config/mozzo
curl -s -o ~/.config/mozzo/config.yml https://raw.githubusercontent.com/sadsfae/mozzo/refs/heads/main/config.yml
vim ~/.config/mozzo/config.yml
```

Your `config.yml` needs the following structure:

```yaml
nagios_server: https://nagios.example.com
nagios_cgi_path: /nagios/cgi-bin
nagios_username: nagiosadmin
nagios_password: mysecurepassword
default_downtime: 120 # in minutes
default_reporting_days: 365 # in days
verify_ssl: false
date_format: "%m-%d-%Y %H:%M:%S"
```

An optional `proxy` setting routes all requests through an HTTP(S) or SOCKS proxy, for example an SSH dynamic forward:

```yaml
proxy: socks5h://127.0.0.1:1080
```

Supported schemes: `http`, `https`, `socks4`, `socks4a`, `socks5`, `socks5h`. SOCKS schemes need the `PySocks` package (`python3-pysocks` on Fedora; otherwise `pip install PySocks`; installed automatically when mozzo is installed with pip). Leave the setting out or empty to go direct.

## Usage

> [!IMPORTANT]
> You can run `mozzo` (if installed) or `./mozzo.py` or `python mozzo.py` (if running from source).

### View Nagios Process Status

```bash
mozzo --status
```

### List Unhandled or Alerting Problems

Lists unhandled host problems (DOWN/UNREACHABLE) and unhandled WARNING, CRITICAL, and UNKNOWN
services: issues that are not already acknowledged, in downtime, or silenced.

```bash
mozzo --unhandled
```

### List Service Issues

```bash
mozzo --service-issues [ --host host.example.com ]
```

> [!NOTE]
> Mutating commands (`--ack`, `--set-downtime`, `--disable-alerts`, `--enable-alerts`) resolve
> `--host` against the Nagios host list first: a short hostname matching exactly one host is
> submitted as that host's canonical name, and an unknown or ambiguous hostname exits non-zero
> without submitting anything.

> [!NOTE]
> A command that fails to commit (cmd.cgi rejection or connection error) exits non-zero.
> Batch commands (`--ack --all`, `--ack --all-services`) still attempt every remaining
> command first.

> [!NOTE]
> Acknowledgements are sticky and persistent: they survive a Nagios restart and stay in the
> acknowledgement history after the problem recovers (until removed manually), and an
> acknowledgement notification is sent to the configured contacts.

### Acknowledge a Specific Service

```bash
mozzo --ack --host host01.example.com --service "HTTP"
```

### Acknowledge a Host and all its Services

```bash
mozzo --ack --host host01.example.com --all-services
```

> [!TIP]
> You can pass `--days` including a float value for downtime, otherwise the value in `config.yml` is used.

### Acknowledge All Alerting Problems

Acknowledge all DOWN/UNREACHABLE hosts and all WARNING, CRITICAL, and UNKNOWN services across all
hosts that are not already acknowledged, in downtime, or have notifications disabled.

```bash
mozzo --ack --all
```

### List Acknowledgement History for a Service

```bash
mozzo --host host01.example.com --service "HTTP" --ack-history
```

### List Acknowledgement History for a Host

```bash
mozzo --host host01.example.com --ack-history
```

### List Acknowledgement History for a Custom Timeframe

```bash
mozzo --host host01.example.com --ack-history --days 30
```

### Set Downtime for a Specific Host

```bash
mozzo --set-downtime --host host01.example.com
mozzo --set-downtime --host host01.example.com --days 0.5
```

### Set Downtime for a Host and all its Services

```bash
mozzo --set-downtime --host host01.example.com --all-services
```

### Set Downtime for a Specific Service

```bash
mozzo --set-downtime --host host01.example.com --service "HTTP"
mozzo --set-downtime --host host01.example.com --service "HTTP" --days 2
```

### Disable Alerting for a Specific Service

```bash
mozzo --disable-alerts --host host01.example.com --service "HTTP"
```

### Disable Alerting for all Services on a Host

```bash
mozzo --disable-alerts --host host01.example.com --all-services
```

### Enable Alerting for all Services on a Host

```bash
mozzo --enable-alerts --host host01.example.com --all-services
```

### Enable Alerting for a Specific Service

```bash
mozzo --enable-alerts --host host01.example.com --service "HTTP"
```

### Toggle Global Alerts

```bash
mozzo --disable-alerts
mozzo --enable-alerts
```

### Setting Ack or Downtime with a Custom Message

```bash
mozzo --ack --host host01.example.com --message "Acknowledged per ticket INC-12345"
mozzo --set-downtime --host host01.example.com --all-services -m "Patching window"
```

### Acknowledging all Unhandled Issues

- `mozzo --ack --all` acknowledges every unhandled host and service problem in one swoop, see
  [Acknowledge All Alerting Problems](#acknowledge-all-alerting-problems).

### Listing all Services by Host

```bash
mozzo --status --host host01.example.com
```

### Listing Service Details by Host

```bash
mozzo --status --host host01.example.com --service "DNS"
```

### Listing Service Details on All Hosts

```bash
mozzo --status --service "DNS"
```

### Listing Service Details with Output

To show DNS results for all hosts that have the service:

```bash
mozzo --status --service "DNS" --show-output
```

To show DNS results for a specific host that has the service:

```bash
mozzo --status --host host01.example.com --service "DNS" --show-output
```

### Listing Service Details with Filter

- You can filter results by passing a human-readable status to `--output-filter`.
- Valid options are: `PENDING`, `OK`, `WARNING`, `UNKNOWN`, and `CRITICAL`. (Filters are case-insensitive).

To show DNS results for all hosts that have the service in a CRITICAL state:

```bash
mozzo --status --service "DNS" --output-filter CRITICAL
```

To show DNS results for a specific host that has the service in a CRITICAL state, while also showing the plugin output:

```bash
mozzo --status --host host01.example.com --service "DNS" --show-output --output-filter critical
```

> [!TIP]
> Use `--show-output` to see the Nagios plugin's full details

Further, you can combine them all to show full plugin output for **all** DNS failures:

```bash
mozzo --status --service "DNS" --output-filter CRITICAL --show-output
```

### Viewing Nagios Logs

View Nagios alert logs from the last 24 hours:

```bash
mozzo --log
```

View logs for a custom time range:

```bash
mozzo --log --days 7
```

View logs for the last 12 hours:

```bash
mozzo --log --days 0.5
```

View raw log including state dumps (for debugging):

```bash
mozzo --log --full
```

> [!NOTE]
> On busy servers, `--log` may take 1-2 minutes as it downloads the full log file. Use shell pipes to limit output: `mozzo --log | head -n 100`

## Service Reporting and Uptime

- We also support reporting for uptime per host and per service based on Nagios `archivejson.cgi`

### Uptime Reporting

> [!NOTE]
> Default uptime reporting uses `default_reporting_days` from `config.yml`
>
> Default is 365 days unless you specify `--days`

#### Report Uptime by Service

```bash
mozzo --status --host host01.example.com --service "DNS" --uptime --days 180
```

#### Report Uptime by Host

```bash
mozzo --status --host host01.example.com --uptime
```

### Exporting Report Data

- You can export in both JSON and CSV

```bash
mozzo --status --host host01.example.com --service "DNS" --uptime --format json > /tmp/host01_dns.json
```

```bash
mozzo --status --host host01.example.com --service "HTTP" --uptime --format csv > /tmp/host01_http.csv
```

## Contributing

- Please open pull requests against the [development](https://github.com/sadsfae/mozzo/tree/development) branch.
- I maintain an Ansible playbook to [install Nagios Core here](https://github.com/sadsfae/ansible-nagios) and clients.
