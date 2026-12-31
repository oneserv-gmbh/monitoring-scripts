#!/usr/bin/env python3
"""check_3cx_api - Icinga2 check against the 3CX Configuration API (XAPI, 3CX v20).

Read-only: besides the token request only GET requests are sent. Modes:

  license  used vs. licensed user extensions, expiry of license and maintenance
  updates  pending updates the 3CX itself reports (PBX, SBC, phones, ...);
           alpha and beta releases are listed, but do not raise the state
  health   trunks registered, services running, age of the last backup

The API key is read from the environment variable CHECK_3CX_PASSWORD, so it does
not show up in the process list. Any answer that lacks an expected field is
UNKNOWN, never OK. Standard library only.
"""
import argparse
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

OK, WARNING, CRITICAL, UNKNOWN = range(4)
# we never install these; 3CX marks them only in the name ("New 20.0 Update 11 Alpha")
PRERELEASE = re.compile(r"\b(alpha|beta)\b", re.IGNORECASE)
NAMES = ("OK", "WARNING", "CRITICAL", "UNKNOWN")


class CheckError(Exception):
    pass


def request(url, data=None, token=None, timeout=20):
    req = urllib.request.Request(url, data=data)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    path = urllib.parse.urlsplit(url).path
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as err:
        raise CheckError("HTTP %s from %s" % (err.code, path))
    except (urllib.error.URLError, OSError, ValueError) as err:
        raise CheckError("request to %s failed: %s" % (path, getattr(err, "reason", err)))


def login(base, client_id, secret, timeout):
    body = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": secret,
        "grant_type": "client_credentials",
    }).encode()
    answer = request(base + "/connect/token", data=body, timeout=timeout)
    if not isinstance(answer, dict) or not answer.get("access_token"):
        raise CheckError("login returned no access token")
    return answer["access_token"]


def need(data, key):
    value = data.get(key) if isinstance(data, dict) else None
    if value is None:
        raise CheckError("field %s missing in API answer" % key)
    return value


def parse_time(value):
    # 3CX sends up to 7 fraction digits and either "Z" or an offset
    value = re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00")
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        raise CheckError("cannot read time value %r" % value)
    if parsed.tzinfo is None:
        raise CheckError("time value %r has no time zone" % value)
    return parsed


def check_license(status, args, now):
    used = int(need(status, "UserExtensions"))
    maximum = int(need(status, "MaxUserExtensions"))
    active = need(status, "LicenseActive")
    calls = int(need(status, "CallsActive"))
    max_calls = int(need(status, "MaxSimCalls"))
    free = maximum - used
    states, notes = [OK], []

    if not active:
        states.append(CRITICAL)
        notes.append("license is NOT active")

    text = "%d of %d user extensions used" % (used, maximum)
    if free <= args.users_crit_free:
        states.append(CRITICAL)
    elif free <= args.users_warn_free:
        states.append(WARNING)
    notes.append(text)

    for key, label in (("ExpirationDate", "license"), ("MaintenanceExpiresAt", "maintenance")):
        end = parse_time(need(status, key))
        days = (end - now).days
        if days < args.expiry_crit:
            states.append(CRITICAL)
        elif days < args.expiry_warn:
            states.append(WARNING)
        notes.append("%s until %s (%d days)" % (label, end.date().isoformat(), days))

    perf = "users=%d;%d;%d;0;%d calls=%d;;;0;%d" % (
        used, maximum - args.users_warn_free, maximum - args.users_crit_free, maximum,
        calls, max_calls)
    return max(states), ", ".join(notes), perf


def check_updates(updates):
    entries = updates.get("Entries") if isinstance(updates, dict) else None
    if not isinstance(entries, list):
        raise CheckError("field Entries missing in API answer")
    pending, skipped = [], []
    for e in entries:
        if not e.get("OutOfDate") or e.get("Ignore"):
            continue
        item = "%s %s -> %s (%s)" % (e.get("Category") or "?", e.get("LocalVersion") or "?",
                                     e.get("ServerVersion") or "?", e.get("Name") or "?")
        (skipped if PRERELEASE.search(e.get("Name") or "") else pending).append(item)
    perf = "updates=%d;1;;0" % len(pending)
    note = "; alpha/beta not counted: %s" % "; ".join(skipped) if skipped else ""
    if not pending:
        return OK, "no 3CX updates pending" + note, perf
    return WARNING, "%d update(s) pending: %s%s" % (len(pending), "; ".join(pending), note), perf


def check_health(status, args, now):
    registered = int(need(status, "TrunksRegistered"))
    total = int(need(status, "TrunksTotal"))
    services_down = need(status, "HasNotRunningServices")
    states, notes = [OK], []

    if registered < total:
        states.append(CRITICAL)
    notes.append("%d of %d trunks registered" % (registered, total))

    if services_down:
        states.append(CRITICAL)
        notes.append("NOT all services are running")
    else:
        notes.append("all services running")

    last = status.get("LastBackupDateTime")
    if not last:
        states.append(WARNING)
        notes.append("NO backup recorded")
        age = None
    else:
        age = (now - parse_time(last)).total_seconds() / 3600
        if age >= args.backup_max_age:
            states.append(WARNING)
        notes.append("last backup %.0f h ago" % age)

    perf = "trunks_registered=%d;;;0;%d" % (registered, total)
    if age is not None:
        perf += " backup_age_h=%.1f;%d;;0" % (age, args.backup_max_age)
    return max(states), ", ".join(notes), perf


def main():
    parser = argparse.ArgumentParser(description="check a 3CX v20 via its Configuration API")
    parser.add_argument("--host", required=True, help="FQDN of the 3CX")
    parser.add_argument("--client-id", required=True, help="client id of the API application")
    parser.add_argument("--mode", required=True, choices=("license", "updates", "health"))
    parser.add_argument("--users-warn-free", type=int, default=2,
                        help="WARNING at this many free user extensions or fewer")
    parser.add_argument("--users-crit-free", type=int, default=0,
                        help="CRITICAL at this many free user extensions or fewer")
    parser.add_argument("--expiry-warn", type=int, default=30, help="days before expiry")
    parser.add_argument("--expiry-crit", type=int, default=7, help="days before expiry")
    parser.add_argument("--backup-max-age", type=int, default=26, help="hours")
    parser.add_argument("--timeout", type=int, default=20, help="seconds per request")
    args = parser.parse_args()

    secret = os.environ.get("CHECK_3CX_PASSWORD", "").strip()
    if not secret:
        raise CheckError("environment variable CHECK_3CX_PASSWORD is empty")

    base = "https://" + args.host
    token = login(base, args.client_id, secret, args.timeout)
    now = datetime.datetime.now(datetime.timezone.utc)

    if args.mode == "updates":
        result = check_updates(request(base + "/xapi/v1/GetUpdates()", token=token,
                                       timeout=args.timeout))
    else:
        status = request(base + "/xapi/v1/SystemStatus", token=token, timeout=args.timeout)
        check = check_license if args.mode == "license" else check_health
        result = check(status, args, now)
    return result


if __name__ == "__main__":
    try:
        state, message, perfdata = main()
    except CheckError as error:
        state, message, perfdata = UNKNOWN, str(error), ""
    except SystemExit as stop:
        sys.exit(OK if stop.code == 0 else UNKNOWN)
    except Exception as error:  # never let a traceback look like a WARNING (exit 1)
        state, message, perfdata = UNKNOWN, "plugin error: %s" % type(error).__name__, ""
    # "|" separates perfdata, so it must not come from the API into the message
    message = message.replace("|", "/")
    print("3CX %s: %s%s" % (NAMES[state], message, " | " + perfdata if perfdata else ""))
    sys.exit(state)
