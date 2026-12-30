#!/usr/bin/env python3
"""check_m365_storage - Icinga2 check for the SharePoint storage pool of a Microsoft 365 tenant.

Read-only: besides the token request only GET requests are sent to Microsoft Graph.

  used   getSharePointSiteUsageStorage usage report (daily value, about a day old)
  limit  computed from the licenses: 1024 GB + 10 GB per SharePoint user license
         + the units of the extra storage add-on (Graph has no endpoint for it)
  top N  recycle bin size per site (drive quota "deleted"), needs Sites.Read.All;
         without that permission the check still works and says so

Application permissions: Reports.Read.All, Directory.Read.All (or
Organization.Read.All), optionally Sites.Read.All.

The client secret is read from the environment variable CHECK_M365_CLIENT_SECRET,
so it does not show up in the process list. Any answer that lacks an expected
field is UNKNOWN, never OK. Standard library only.
"""
import argparse
import collections
import concurrent.futures
import csv
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

OK, WARNING, CRITICAL, UNKNOWN = range(4)
NAMES = ("OK", "WARNING", "CRITICAL", "UNKNOWN")

GRAPH = "https://graph.microsoft.com/v1.0"
GIB = 2.0 ** 30
BASE_GB = 1024
GB_PER_LICENSE = 10
USER_PLANS = ("SHAREPOINTSTANDARD", "SHAREPOINTENTERPRISE")
STORAGE_SKU = "SHAREPOINTSTORAGE"
# only site collections carry their own quota, subsites would be counted twice
SITE_COLLECTION = re.compile(r"^https://[^/]+(/(sites|teams)/[^/]+)?/?$")


class CheckError(Exception):
    pass


class Forbidden(CheckError):
    pass


def fetch(url, token=None, data=None, timeout=30, retries=2):
    path = urllib.parse.urlsplit(url).path
    req = urllib.request.Request(url, data=data)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return response.read().decode("utf-8-sig")
        except urllib.error.HTTPError as err:
            if err.code in (429, 503) and attempt < retries:
                time.sleep(min(int(err.headers.get("Retry-After") or 5), 30))
                continue
            if err.code == 403:
                raise Forbidden("HTTP 403 from %s" % path)
            detail = err.read().decode("utf-8", "replace")
            code = re.search(r"AADSTS\d+", detail)
            raise CheckError("HTTP %s from %s%s" % (err.code, path, " (%s)" % code.group(0) if code else ""))
        except (urllib.error.URLError, OSError) as err:
            raise CheckError("request to %s failed: %s" % (path, getattr(err, "reason", err)))


def fetch_json(url, token=None, data=None, timeout=30):
    try:
        return json.loads(fetch(url, token, data, timeout))
    except ValueError:
        raise CheckError("no JSON from %s" % urllib.parse.urlsplit(url).path)


def pages(url, token, timeout):
    while url:
        answer = fetch_json(url, token, timeout=timeout)
        if not isinstance(answer.get("value"), list):
            raise CheckError("field value missing from %s" % urllib.parse.urlsplit(url).path)
        yield from answer["value"]
        url = answer.get("@odata.nextLink")


def login(tenant_id, client_id, secret, timeout):
    body = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": secret,
        "grant_type": "client_credentials",
        "scope": "https://graph.microsoft.com/.default",
    }).encode()
    url = "https://login.microsoftonline.com/%s/oauth2/v2.0/token" % urllib.parse.quote(tenant_id)
    answer = fetch_json(url, data=body, timeout=timeout)
    if not answer.get("access_token"):
        raise CheckError("login returned no access token")
    return answer["access_token"]


def used_bytes(token, timeout):
    """newest day of the tenant wide usage report: (bytes, report date)"""
    text = fetch(GRAPH + "/reports/getSharePointSiteUsageStorage(period='D7')", token, timeout=timeout)
    try:
        rows = [row for row in csv.DictReader(io.StringIO(text)) if row["Site Type"] == "All"]
        newest = max(rows, key=lambda row: row["Report Date"])
        return int(newest["Storage Used (Byte)"]), newest["Report Date"]
    except (KeyError, ValueError):
        raise CheckError("usage report has no readable data")


def pool_limit(token, timeout):
    """(limit in GB, user licenses, extra storage in GB, extra storage units not active)"""
    licenses, extra, inactive, found = 0, 0, 0, False
    for sku in pages(GRAPH + "/subscribedSkus", token, timeout):
        try:
            units = sku["prepaidUnits"]
            # "warning" is the grace period after expiry, the capacity still counts there
            active = units["enabled"] + units.get("warning", 0)
            plans = [plan["servicePlanName"] for plan in sku["servicePlans"]]
            number = sku["skuPartNumber"]
        except (KeyError, TypeError):
            raise CheckError("license list has an unexpected format")
        if number == STORAGE_SKU:
            extra += active
            inactive += units.get("suspended", 0) + units.get("warning", 0)
        elif any(plan in USER_PLANS for plan in plans):
            licenses += active
            found = True
    if not found:
        raise CheckError("no license with SharePoint storage found, cannot compute the limit")
    return BASE_GB + GB_PER_LICENSE * licenses + extra, licenses, extra, inactive


def recycle_bins(token, timeout):
    """(list of (bytes, site name) sorted by size, number of sites not readable)"""
    sites = [site for site in pages(GRAPH + "/sites/getAllSites?$select=id,displayName,name,webUrl,isPersonalSite",
                                    token, timeout)
             if not site.get("isPersonalSite") and SITE_COLLECTION.match(site.get("webUrl") or "")
             and "-my.sharepoint.com" not in site["webUrl"]]

    def label(site):
        return site.get("displayName") or site.get("name") or site["webUrl"].rstrip("/").rsplit("/", 1)[-1]

    # names like "Teamwebsite" repeat within a tenant, those also get their path
    names = collections.Counter(label(site) for site in sites)

    def one(site):
        try:
            drive = fetch_json("%s/sites/%s/drive?$select=quota" % (GRAPH, urllib.parse.quote(site["id"], safe=",.")),
                               token, timeout=timeout)
            name = label(site)
            if names[name] > 1:
                name += " (%s)" % (urllib.parse.urlsplit(site["webUrl"]).path.rstrip("/") or "/")
            return int(drive["quota"]["deleted"]), name
        except (CheckError, KeyError, TypeError, ValueError):
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(one, sites))
    good = sorted((r for r in results if r is not None), reverse=True)
    return good, len(results) - len(good)


def size(value):
    gb = value / GIB
    return "%.0f GB" % gb if gb >= 10 else "%.1f GB" % gb


def run(args, secret):
    token = login(args.tenant_id, args.client_id, secret, args.timeout)
    used, report_date = used_bytes(token, args.timeout)
    if args.limit_gb:
        limit, detail = args.limit_gb, "Limit fest vorgegeben"
        inactive = 0
    else:
        limit, licenses, extra, inactive = pool_limit(token, args.timeout)
        detail = "Limit aus Lizenzen: %d GB + %d x %d GB + %d GB Zusatzspeicher" % (
            BASE_GB, licenses, GB_PER_LICENSE, extra)

    used_gb = used / GIB
    percent = 100.0 * used_gb / limit
    state = CRITICAL if percent >= args.critical else WARNING if percent >= args.warning else OK

    lines = [detail]
    if inactive:
        lines.append("Achtung: %d GB Zusatzspeicher in Kulanzzeit oder ausgesetzt" % inactive)

    bin_perf = ""
    try:
        bins, unreadable = recycle_bins(token, args.timeout)
        total = sum(value for value, _ in bins)
        lines.append("Papierkörbe zusammen %s, Top %d:" % (size(total), args.top))
        lines += ["  %9s  %s" % (size(value), name.replace("|", "/")) for value, name in bins[:args.top]]
        if unreadable:
            lines.append("  (%d Sites nicht lesbar)" % unreadable)
        bin_perf = " recycle_bin=%.1fGB" % (total / GIB)
    except Forbidden:
        lines.append("Papierkörbe: Recht Sites.Read.All fehlt der App")
    except CheckError as err:
        # the storage result stays valid if only the recycle bin part fails
        lines.append("Papierkörbe nicht lesbar: %s" % err)

    first = "%s - SharePoint %.0f GB von %d GB (%s %%), Stand %s" % (
        NAMES[state], used_gb, limit, ("%.1f" % percent).replace(".", ","), report_date)
    perf = "used=%.1fGB;%.1f;%.1f;0;%d used_percent=%.1f%%;%g;%g;0;100%s" % (
        used_gb, limit * args.warning / 100.0, limit * args.critical / 100.0, limit,
        percent, args.warning, args.critical, bin_perf)
    print(first + "\n" + "\n".join(lines) + " | " + perf)
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--client-id", required=True)
    parser.add_argument("--warning", type=float, default=85, help="used percent (default 85)")
    parser.add_argument("--critical", type=float, default=95, help="used percent (default 95)")
    parser.add_argument("--top", type=int, default=5, help="recycle bins listed (default 5)")
    parser.add_argument("--limit-gb", type=int, help="override the computed limit")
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
