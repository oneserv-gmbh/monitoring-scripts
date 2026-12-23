#!/usr/bin/env python3

import json
import time
from datetime import datetime, timezone
from optparse import OptionParser

import requests

#    User Vars
XoApiUri = '/rest/v0'
# three calls in a row must stay below the 60 s check timeout of Icinga
Timeout = 15
# extra lookback on top of the critical threshold, so a run that started
# before the window but finished inside it is still found
LookbackMarginHours = 24
FinishedStates = ('success', 'failure', 'interrupted')
# day-of-month and month values that mean every day and every month
EveryValue = ('*', '*/1')


def exitUnknown(Text):
    print('UNKNOWN - ' + Text)
    exit(3)


# an unreachable API or a rejected token means the backups cannot be
# verified, which must alert like a failed backup
def exitCritical(Text):
    print('CRITICAL - ' + Text)
    exit(2)


def getData(ApiUri):
    try:
        # a redirect would carry the token cookie to another address
        req = requests.get(XoCompleteUrl + ApiUri, cookies=Cookies, timeout=Timeout, allow_redirects=False)
        if req.status_code != 200:
            raise requests.HTTPError('HTTP ' + str(req.status_code))
        return json.loads(req.text)
    except requests.HTTPError as ex:
        if req.status_code in (401, 403):
            exitCritical('API token rejected by ' + XoServerUrl + ' (HTTP ' + str(req.status_code) + ')')
        exitCritical('Error while getting Data: ' + str(ex))
    except requests.Timeout:
        exitCritical('Error while getting Data: Timeout')
    except (requests.RequestException, ValueError) as ex:
        exitCritical('Error while getting Data: ' + str(ex))


def parse_opts():
    parser = OptionParser()
    parser.add_option("--protocol", default='https')
    parser.add_option("--url")
    parser.add_option("--token")
    parser.add_option("--warning", type='float', default=26, help="hours since last finished run")
    parser.add_option("--critical", type='float', default=50, help="hours since last finished run")
    return parser.parse_args()


# cron day-of-week field as a set of 0-6 (7 = Sunday), with lists, ranges
# and steps; None when it cannot be read
def weekdays(Field):
    Days = set()
    try:
        for Part in Field.split(','):
            Step = 1
            if '/' in Part:
                Part, StepText = Part.split('/')
                Step = int(StepText)
            if Part == '*':
                First, Last = 0, 6
            elif '-' in Part:
                First, Last = (int(d) for d in Part.split('-'))
            else:
                First = Last = int(Part)
            Days.update(d % 7 for d in range(First, Last + 1, Step))
    except ValueError:
        return None
    return Days


# XO reports epoch milliseconds; end is missing on some aborted runs
def finished(Run):
    return (Run.get('end') or Run['start']) / 1000


def formatRun(Run, Now):
    Ts = finished(Run)
    Stamp = datetime.fromtimestamp(Ts, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    return Stamp + ' (' + str(int((Now - Ts) / 3600)) + 'h ago)'


def main():
    global XoServerUrl, XoCompleteUrl, Cookies
    (options, args) = parse_opts()
    if not options.url or not options.token:
        exitUnknown('--url and --token are required')

    XoServerUrl = options.url
    XoCompleteUrl = options.protocol + '://' + XoServerUrl + XoApiUri
    Cookies = {'authenticationToken': options.token}

    Now = time.time()

    # jobs carry no enabled flag: a job is active when at least one enabled
    # schedule points to it; schedules of deleted jobs are ignored
    Jobs = {j['id']: j['name'].strip() for j in getData('/backup-jobs?fields=id,name')}
    Schedules = [s for s in getData('/schedules?fields=jobId,enabled,cron')
                 if s.get('enabled') and s.get('jobId') in Jobs]
    ActiveJobIds = {s['jobId'] for s in Schedules}
    if not ActiveJobIds:
        exitCritical('no enabled scheduled backup job found on ' + XoServerUrl)

    # only a job whose schedules cover every day of the week must have a
    # recent run; one-off and weekly jobs are judged by the result of a run
    # inside the window, if there is one
    DaysByJob = {}
    for s in Schedules:
        Cron = (s.get('cron') or '').split()
        if len(Cron) == 5 and Cron[2] in EveryValue and Cron[3] in EveryValue:
            DaysByJob.setdefault(s['jobId'], set()).update(weekdays(Cron[4]) or ())
    DailyJobIds = {j for j, d in DaysByJob.items() if len(d) == 7}

    # the log list is sorted oldest first and ignores sort/limit semantics we
    # would need, so fetch the whole window and keep the newest finished run
    Since = int((Now - (options.critical + LookbackMarginHours) * 3600) * 1000)
    LastRun = {}
    for Run in getData('/backup-logs?filter=start:>' + str(Since) + '&fields=jobId,status,start,end'):
        if Run.get('jobId') in ActiveJobIds and Run.get('status') in FinishedStates:
            if Run['jobId'] not in LastRun or finished(Run) > finished(LastRun[Run['jobId']]):
                LastRun[Run['jobId']] = Run

    Crit = []
    Warn = []
    for JobId in sorted(ActiveJobIds, key=lambda i: Jobs[i]):
        Name = Jobs[JobId]
        Daily = JobId in DailyJobIds
        Run = LastRun.get(JobId)
        if Run is None:
            if Daily:
                Crit.append(Name + ': no finished run in the last ' + str(int(options.critical + LookbackMarginHours)) + 'h')
            continue
        AgeHours = (Now - finished(Run)) / 3600
        Detail = Name + ': last run ' + Run['status'] + ' at ' + formatRun(Run, Now)
        if Run['status'] == 'failure' or (Daily and AgeHours > options.critical):
            Crit.append(Detail)
        elif Run['status'] == 'interrupted' or (Daily and AgeHours > options.warning):
            Warn.append(Detail)

    Total = len(ActiveJobIds)
    PerfData = ' | jobs=' + str(Total) + ' daily=' + str(len(DailyJobIds)) + ' critical=' + str(len(Crit)) + ';;0 warning=' + str(len(Warn)) + ';0'
    Problems = Crit + Warn
    if Crit:
        State, ExitCode = 'CRITICAL', 2
    elif Warn:
        State, ExitCode = 'WARNING', 1
    else:
        print('OK - ' + str(Total) + ' backup jobs (' + str(len(DailyJobIds)) + ' daily), last runs successful and recent' + PerfData)
        exit(0)

    print(State + ' - ' + str(len(Problems)) + ' of ' + str(Total) + ' backup jobs not OK: '
          + ', '.join(p.split(':')[0] for p in Problems) + PerfData)
    for Line in Problems:
        print(Line)
    exit(ExitCode)


if __name__ == '__main__':
    # an answer the script cannot read must not end as a traceback, which
    # Icinga would show as WARNING
    try:
        main()
    except Exception as ex:
        exitUnknown('unexpected data from the XO API: ' + type(ex).__name__ + ': ' + str(ex))
