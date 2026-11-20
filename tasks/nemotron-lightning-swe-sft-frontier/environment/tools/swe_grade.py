#!/usr/bin/env python3
"""Grader of an outside SWE task staged by ``rollouts.py`` (standard library
only; Python 3.6 or later, run in the verify sandbox with the image's
``/opt/miniconda3/bin/python3.11``, which the d153 backend checks in every
SWE sandbox).

    grade.py --config /tests/config.json --log LOG --report REPORT

It grades one test log the way SWE-bench's harness grades a trial: the log
part between the start and end markers is parsed by the instance's log
parser into a status per test, a test counts as passed when its status is
PASSED or XFAIL and as failed when it is FAILED, ERROR or missing from the
log (other statuses, SKIPPED for example, count as neither), and the trial
is resolved when no FAIL_TO_PASS test and no PASS_TO_PASS test failed
(swebench 4.0.3 ``harness/grading.py``: ``test_passed``, ``test_failed``,
``get_eval_tests_report`` and ``get_resolution_status`` FULL). The parsers
are those of swebench 4.0.3 (``parse_log_pytest``,
``parse_log_pytest_options``, ``parse_log_pytest_v2``; the last two are the
ones SWE-rebench's ``install_config.log_parser`` names) and of the SWE-Gym
fork of its harness (``parse_log_pytest_pydantic`` for pydantic; every other
SWE-Gym repository uses ``parse_log_pytest``) and of the SWE-smith harness
(``parse_log_pytest_swesmith``: ``PythonProfile.log_parser`` of
``swesmith/profiles/python.py`` at 9b74ac08, which reads the ``--verbose``
lines ``<test> <STATUS>``; SWE-smith grades with the same rule, its
``harness/grading.py`` ``test_passed`` and ``test_failed``). Exit status 0
when resolved, 1 otherwise; the report is a JSON object.
"""

import argparse
import json
import re
import sys

START = ">>>>> Start Test Output"
END = ">>>>> End Test Output"
STATUSES = ("FAILED", "PASSED", "SKIPPED", "ERROR", "XFAIL")
PASSED = ("PASSED", "XFAIL")
FAILED = ("FAILED", "ERROR")
_ESCAPES = "".join(chr(c) for c in range(1, 32))
_OPTION = re.compile(r"(.*?)\[(.*)\]")
_COLOR = re.compile(r"\[(\d+)m")


def _starts(line):
    return any(line.startswith(s) for s in STATUSES)


def parse_log_pytest(log):
    out = {}
    for line in log.split("\n"):
        if _starts(line):
            if line.startswith("FAILED"):
                line = line.replace(" - ", " ")
            case = line.split()
            if len(case) <= 1:
                continue
            out[case[1]] = case[0]
    return out


def parse_log_pytest_options(log):
    out = {}
    for line in log.split("\n"):
        if _starts(line):
            if line.startswith("FAILED"):
                line = line.replace(" - ", " ")
            case = line.split()
            if len(case) <= 1:
                continue
            match = _OPTION.search(case[1])
            if match:
                main, option = match.groups()
                if option.startswith("/") and not option.startswith("//") and "*" not in option:
                    option = "/" + option.split("/")[-1]
                name = "%s[%s]" % (main, option)
            else:
                name = case[1]
            out[name] = case[0]
    return out


def _clean(line):
    return _COLOR.sub("", line).translate(str.maketrans("", "", _ESCAPES))


def parse_log_pytest_v2(log):
    out = {}
    for line in log.split("\n"):
        line = _clean(line)
        if _starts(line):
            if line.startswith("FAILED"):
                line = line.replace(" - ", " ")
            case = line.split()
            if len(case) >= 2:
                out[case[1]] = case[0]
        elif any(line.endswith(s) for s in STATUSES):
            case = line.split()
            if len(case) >= 2:
                out[case[0]] = case[1]
    return out


def parse_log_pytest_pydantic(log):
    out = {}
    for line in log.split("\n"):
        line = re.sub(r"FAILED\s*\[.*?\]", "FAILED", _clean(line))
        if _starts(line):
            if line.startswith("FAILED"):
                line = line.replace(" - ", " ")
            case = line.split()
            if len(case) >= 2:
                out[case[1]] = case[0]
        elif any(line.endswith(s) for s in STATUSES):
            case = line.split()
            if len(case) >= 2:
                out[case[0]] = case[1]
    return out


def parse_log_pytest_swesmith(log):
    out = {}
    for line in log.split("\n"):
        for status in STATUSES:  # swebench TestStatus order; a later match overwrites, as in SWE-smith
            match = re.match(r"^(\S+)(\s+)" + status, line)
            if match:
                out[match.group(1)] = status
    return out


PARSERS = {
    "parse_log_pytest": parse_log_pytest,
    "parse_log_pytest_swesmith": parse_log_pytest_swesmith,
    "parse_log_pytest_options": parse_log_pytest_options,
    "parse_log_pytest_v2": parse_log_pytest_v2,
    "parse_log_pytest_pydantic": parse_log_pytest_pydantic,
}


def _tests(value):
    if isinstance(value, str):
        value = json.loads(value) if value.strip() else []
    return [str(t) for t in value or []]


def test_output(log):
    """The log part between the markers, or None when they are missing."""
    if START not in log or END not in log:
        return None
    return log.split(START, 1)[1].split(END, 1)[0]


def grade(log, config):
    """The report of one trial (see the module docstring)."""
    parser = PARSERS.get(config.get("log_parser") or "parse_log_pytest")
    if parser is None:
        raise ValueError("unknown log parser %r" % config.get("log_parser"))
    report = {"instance_id": config.get("instance_id"), "found": False, "resolved": False}
    part = test_output(log)
    if part is None:
        return report
    status = parser(part)
    report["found"] = True
    for key in ("FAIL_TO_PASS", "PASS_TO_PASS"):
        success, failure = [], []
        for case in _tests(config.get(key)):
            if status.get(case) in PASSED:
                success.append(case)
            elif case not in status or status[case] in FAILED:
                failure.append(case)
        report[key] = {"success": success, "failure": failure}
    report["resolved"] = not report["FAIL_TO_PASS"]["failure"] and not report["PASS_TO_PASS"]["failure"]
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--report", required=True)
    args = parser.parse_args(argv)
    with open(args.config, encoding="utf-8") as stream:
        config = json.load(stream)
    with open(args.log, encoding="utf-8", errors="replace") as stream:
        log = stream.read()
    report = grade(log, config)
    with open(args.report, "w", encoding="utf-8") as stream:
        json.dump(report, stream, indent=1, sort_keys=True)
    print("d153 outside grade: %s" % ("RESOLVED" if report["resolved"] else "NOT RESOLVED"))
    return 0 if report["resolved"] else 1


if __name__ == "__main__":
    sys.exit(main())
