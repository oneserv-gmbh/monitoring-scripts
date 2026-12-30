#!/usr/bin/env python3
"""Expiry of client secrets and certificates of all app registrations of one Microsoft 365 tenant.

Read only, needs the Graph application permission Application.Read.All.
The client secret comes from CHECK_M365_CLIENT_SECRET.
Every client secret counts. Of the certificates only the newest one per app
counts, older ones are left over after a renewal.
"""
import argparse
import datetime
import os
import sys

# Graph login and paging are shared with the storage check in the same directory
sys.dont_write_bytecode = True
from check_m365_storage import CRITICAL, GRAPH, NAMES, OK, UNKNOWN, WARNING, CheckError, login, pages

MAX_LINES = 20


def parse_date(text):
    """Graph end dates are UTC, fractions of a second are not needed"""
    try:
        return datetime.datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        raise CheckError("app registration without a readable end date")


def credentials(token, timeout):
    """list of (end date, app name, kind)"""
    found = []
    url = GRAPH + "/applications?$select=displayName,passwordCredentials,keyCredentials&$top=100"
    for app in pages(url, token, timeout):
        name = (app.get("displayName") or "(ohne Namen)").replace("|", "/")
        found += [(parse_date(c.get("endDateTime")), name, "Secret") for c in app.get("passwordCredentials") or []]
        certificates = [parse_date(c.get("endDateTime")) for c in app.get("keyCredentials") or []]
        if certificates:
            found.append((max(certificates), name, "Zertifikat"))
    return sorted(found)


def run(args, secret):
    token = login(args.tenant_id, args.client_id, secret, args.timeout)
    found = credentials(token, args.timeout)
    now = datetime.datetime.now(datetime.timezone.utc)
    lines, expired, expiring = [], 0, 0
    state = OK
    for end, name, kind in found:
        days = (end - now).total_seconds() / 86400.0
        if days > args.warning_days and days > args.critical_days:
            continue
        level = CRITICAL if days <= args.critical_days else WARNING
        state = max(state, level)
        if days <= 0:
            expired += 1
            text = "abgelaufen am %s" % end.strftime("%d.%m.%Y")
        else:
            expiring += 1
            text = "läuft am %s ab (noch %d Tage)" % (end.strftime("%d.%m.%Y"), int(days))
        lines.append("  %s: %s (%s) %s" % (NAMES[level], name, kind, text))

    checked = "%d Secrets, %d Zertifikate geprüft" % (
        sum(1 for c in found if c[2] == "Secret"), sum(1 for c in found if c[2] == "Zertifikat"))
    if state == OK:
        summary = "alles gültig"
        if found:
            summary += ", nächster Ablauf %s (%s)" % (found[0][0].strftime("%d.%m.%Y"), found[0][1])
    else:
        summary = "%d abgelaufen, %d laufen bald ab" % (expired, expiring)
    perf = "expired=%d expiring=%d" % (expired, expiring)
    if found:
        perf += " next_expiry_days=%d;%d;%d" % (
            (found[0][0] - now).days, args.warning_days, args.critical_days)
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES] + ["  (%d weitere)" % (len(lines) - MAX_LINES)]
    print("\n".join(["%s - %s (%s)" % (NAMES[state], summary, checked)] + lines) + " | " + perf)
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--warning-days", type=int, default=30, help="warn this many days ahead (default 30)")
    parser.add_argument("--critical-days", type=int, default=0, help="critical this many days ahead (default 0: expired)")
    parser.add_argument("--timeout", type=int, default=30, help="seconds per request")
    args = parser.parse_args()

    secret = os.environ.get("CHECK_M365_CLIENT_SECRET")
    if not secret:
        print("UNKNOWN - environment variable CHECK_M365_CLIENT_SECRET is empty")
        return UNKNOWN
    try:
        return run(args, secret)
    except CheckError as err:
        print("UNKNOWN - %s" % err)
    except Exception as err:  # a plugin must not end with a traceback
        print("UNKNOWN - unexpected error: %s" % type(err).__name__)
    return UNKNOWN


if __name__ == "__main__":
    sys.exit(main())
