#!/usr/bin/env python3
"""Ordinary IM database regression through the real native SQLite public ABI.

Nothing builds implicitly. Run after rebuilding the supplied ia32 driver/library:
  python3 MessagingFiles/analysis/im_ordinary_database_regression.py --synthetic-only \
    --runner NativeBuild/validation/im_native_validation \
    --native-sqlite NativeIntegration/lib/tup_sqlite_logic_api.so \
    --dependency-dir NativeIntegration/lib/runtime \
    --kmc-seed /absolute/PURE-SYNTHETIC/KMC-root --output /tmp/im-ordinary-new

Uses the existing isolated harness, a copied synthetic KMC seed, and new databases.
No live profile, network, implicit build, SQL write shortcut, or frontend mock.
Contracts were observed through ordinary 7.59.1 tup_sqlite_logic_api.dll: 156
returns sorted/distinct requested IDs including zero counts; 166 ignores input id;
167 preserves input order; 168 deletes only scalar ALL/AUTOID/MSGID matches;
169 accepts selectors 0–6 and returns null/result=0 when empty and at most 512
rows/result=1 otherwise. DelayMessageTab and its unique MSGID index belong to
user.db. Native readiness/SQL errors must remain errors, not the original
provider's misleading empty successes before private init. Unsupported deletion
selectors must reject without removing matching or nonmatching sentinel rows.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from im_native_validation import Fixture, Harness, Script, json_write, require


DELAY_EMPTY = {
    "chatContentType": 0, "chatType": 0, "content": "", "groupId": "", "id": 0,
    "msgExt": "", "msgId": "", "receiverAccount": "", "reminderTime": "",
    "sendTime": "", "senderAccount": "", "solidContent": "", "state": 0,
    "updateTime": "",
}


def delay(msg_id: str, **values) -> dict:
    return {**DELAY_EMPTY, "msgId": msg_id, **values}


def multi(operation: int, value, key: int | None = None) -> dict:
    return {"_multimatchinfo": {"operationtype": operation, "datalen": 1,
            "datalist": [{"keytype": operation if key is None else key, "match_value": value}]}}


def match(key: int, value="") -> dict:
    return {"_matchinfo": {"keytype": key, "match_value": value}}


class OrdinaryScript(Script):
    def __init__(self, fixture: Fixture, logs: Path, initialize: bool = True):
        super().__init__(fixture, logs)
        self.lists: dict[int, dict] = {}
        self.errors: dict[int, list[str]] = {}
        if initialize:
            self.initialize(fixture)

    def query(self, command: int, param: dict, field: str, rows: list,
              result: int, columns: tuple[str, ...] | None = None) -> None:
        sno = self.rpc(command, param, result)
        self.lists[sno] = {"field": field, "rows": rows, "columns": columns}

    def groups(self, param: dict, rows: list[dict]) -> None:
        self.query(31, param, "_groupinfolist", rows, 1, ("groupid", "name", "grouptype"))

    def counts(self, ids: list, counts: dict[str, int]) -> None:
        rows = [{"groupId": key, "groupMemberCount": counts[key]} for key in sorted(counts)]
        self.query(156, {"groupIdList": ids}, "groupMemberCountList", rows, 1)

    def delays(self, key: int, value, rows: list[dict]) -> None:
        self.query(169, match(key, value), "_delaymessageinfolist", rows, int(bool(rows)))

    def error(self, command: int, param: dict, result: int, fields: list[str]) -> None:
        self.errors[self.rpc(command, param, result)] = fields


def run_script(h: Harness, name: str, script: OrdinaryScript) -> dict:
    script.close()
    json_write(h.artifacts / f"{name}.ordinary-expectations.json", {
        "lists": script.lists, "errors": script.errors})
    checked = h.checked_script(name, script)
    for sno, spec in script.lists.items():
        reply = checked["replies"][sno]
        param = reply.get("param")
        field, expected = spec["field"], spec["rows"]
        require(isinstance(param, dict) and field in param,
                f"cmd{reply['rsp']} lacks the original consumer-visible {field}: {reply!r}")
        actual = param[field]
        if field != "groupMemberCountList":
            require(type(param.get("_retlen")) is int and param["_retlen"] == len(expected),
                    f"cmd{reply['rsp']} has an incorrect typed _retlen: {reply!r}")
        if not expected:
            require(actual is None, f"cmd{reply['rsp']} must preserve the explicit empty null list")
            continue
        require(isinstance(actual, list), f"cmd{reply['rsp']} returned noniterable list data")
        if spec["columns"]:
            actual = [{key: row[key] for key in spec["columns"]} for row in actual]
        require(actual == expected, f"cmd{reply['rsp']} rows differ; see {name}.events.json sno={sno}")
        for actual_row, expected_row in zip(actual, expected):
            require(all(type(actual_row[key]) is type(value) for key, value in expected_row.items()),
                    f"cmd{reply['rsp']} changed a field's JSON type")
    for sno, fields in script.errors.items():
        reply = checked["replies"][sno]
        require(reply["result"] < 0, f"failed query reported success: {reply!r}")
        param = reply.get("param")
        require(not isinstance(param, dict) or not any(key in param for key in fields),
                f"failed query manufactured list data: {reply!r}")
        if reply["result"] == -14:
            require(isinstance(param, dict) and isinstance(param.get("reason"), str) and param["reason"],
                    f"unavailable private database lost its diagnostic: {reply!r}")
    return {"artifact": name, "callbacks": len(checked["replies"]),
            "consumer_queries": len(script.lists), "errors": len(script.errors)}


def unavailable(script: OrdinaryScript) -> None:
    script.error(31, multi(16, ""), -14, ["_groupinfolist"])
    script.error(156, {"groupIdList": ["g00"]}, -14, ["groupMemberCountList"])
    script.error(169, match(0), -14, ["_delaymessageinfolist"])


def seed(h: Harness, fixture: Fixture) -> tuple[dict, list[dict], list[dict]]:
    script = OrdinaryScript(fixture, h.artifacts / "ordinary-seed.logs", False)
    unavailable(script)
    script.rpc(1, {"_useraccount": "public", "_dbpath": str(fixture.kmc) + os.sep}, 0)
    unavailable(script)  # Public readiness does not imply a private account is ready.
    script.initialize(fixture, wait=False)
    script.groups(multi(16, ""), [])  # FIFO must finish private init before this query.
    script.counts([], {})
    script.counts(["missing"], {"missing": 0})
    script.delays(0, "", [])
    groups = [{"groupid": f"g{i:02d}", "name": f"fixture group {i:02d}", "grouptype": i % 2}
              for i in range(17)]
    script.rpc(29, {"_groupinfolist": groups, "_arraylen": len(groups)})
    script.groups(multi(16, ""), groups)
    script.groups(multi(16, ["g00", "g16"], 31), [groups[0], groups[16]])
    script.groups(multi(1, "g00"), [groups[0]])
    script.groups(multi(1, "not-present"), [])
    script.groups(multi(8, "1"), [row for row in groups if row["grouptype"] == 1])
    script.groups(multi(17, ["fixture", "00"]), [groups[0]])
    members = [{"groupid": "g00", "account": f"member-{i}", "showaccount": f"member-{i}",
                "flag": i, "membertype": i, "markstate": i % 2} for i in range(3)]
    members.append({"groupid": "g16", "account": "last", "showaccount": "last", "flag": -1})
    script.rpc(38, {"_memberinfolist": members, "_arraylen": len(members)})
    script.counts(["g16", "g00", "missing", "g00"], {"g00": 3, "g16": 1, "missing": 0})
    script.counts(["g00", 7, None, {}, "", ""], {"": 0, "g00": 3})
    script.error(156, {}, -1, ["groupMemberCountList"])
    script.error(156, {"groupIdList": "g00"}, -1, ["groupMemberCountList"])
    rows = [delay("msg-'%_汉", id=1, chatType=1, receiverAccount="receiver", groupId="g00",
                  senderAccount="sender", chatContentType=2, content="原始内容", solidContent="solid",
                  sendTime="101", state=1, updateTime="102", msgExt='{"test":true}', reminderTime="103"),
            delay("msg-b", id=2, chatType=2, receiverAccount="receiver-b", groupId="g16",
                  senderAccount="sender-b", content="second")]
    script.rpc(166, {"_delaymessageinfo": {**rows[0], "id": 999}}, 1)
    script.rpc(167, {"_delaymessageinfolist": [{**rows[1], "id": 888}], "_arraylen": 1})
    script.delays(0, "", rows)
    for key, value, expected in ((1, "1", [rows[0]]), (2, rows[0]["msgId"], [rows[0]]),
                                 (3, "g16", [rows[1]]), (4, "receiver", [rows[0]]),
                                 (5, "sender-b", [rows[1]]), (6, "2", [rows[1]]),
                                 (2, "' OR 1=1 --", [])):
        script.delays(key, value, expected)
    script.rpc(167, {"_delaymessageinfolist": [], "_arraylen": 0}, 0)
    for command in (168, 169):
        script.error(command, match(2, [rows[0]["msgId"]]), -1, ["_delaymessageinfolist"])
        script.error(command, {"_matchinfo": {"keytype": 0}}, -1, ["_delaymessageinfolist"])
        script.error(command, match(99), -1, ["_delaymessageinfolist"])
    script.error(167, {"_delaymessageinfolist": [{"msgId": "must-rollback"}, 7], "_arraylen": 2},
                 -1, ["_delaymessageinfolist"])
    script.delays(2, "must-rollback", [])
    script.delays(0, "", rows)
    # Ordinary replacement ignores input id and resets unspecified fields.
    script.rpc(166, {"_delaymessageinfo": {"id": 1, "msgId": rows[0]["msgId"], "content": "replaced"}}, 3)
    rows = [rows[1], delay(rows[0]["msgId"], id=3, content="replaced")]
    script.delays(0, "", rows)
    script.error(9999, {}, -1, ["_groupinfolist", "groupMemberCountList", "_delaymessageinfolist"])
    return run_script(h, "ordinary-seed", script), groups, rows


def reopen_and_delete(h: Harness, fixture: Fixture, groups: list, rows: list) -> dict:
    script = OrdinaryScript(fixture, h.artifacts / "ordinary-reopen.logs")
    script.groups(multi(16, ""), groups)
    script.counts(["g16", "g00"], {"g00": 3, "g16": 1})
    script.delays(0, "", rows)
    script.rpc(39, {"_multimatchinfo": {
        "operationtype": 3, "datalen": 2,
        "datalist": [{"keytype": 1, "match_value": "g00"}, {"keytype": 3, "match_value": "member-1"}]}})
    script.counts(["g00"], {"g00": 2})
    script.rpc(168, match(2, rows[1]["msgId"]))
    script.delays(0, "", [rows[0]])
    script.rpc(168, match(1, str(rows[0]["id"])))
    script.delays(0, "", [])
    for index, (key, field, value, other) in enumerate((
        (3, "groupId", "group", "other-group"),
        (4, "receiverAccount", "receiver", "other-receiver"),
        (5, "senderAccount", "sender", "other-sender"),
        (6, "chatType", 2, 1),
    )):
        base = {"groupId": "group", "receiverAccount": "receiver", "senderAccount": "sender", "chatType": 2}
        matching = delay(f"delete-{key}", id=4 + index * 2, **{**base, field: value})
        sentinel = delay(f"survive-{key}", id=5 + index * 2, **{**base, field: other})
        script.rpc(167, {"_delaymessageinfolist": [matching, sentinel], "_arraylen": 2})
        script.delays(0, "", [matching, sentinel])
        # The original returns false and keeps both rows. Native rejects this
        # unsupported mutation explicitly; it must not infer support from query.
        script.error(168, match(key, str(value)), -1, ["_delaymessageinfolist"])
        script.delays(0, "", [matching, sentinel])
        script.rpc(168, match(2, matching["msgId"]))
        script.delays(0, "", [sentinel])
        script.rpc(168, match(2, sentinel["msgId"]))
        script.delays(0, "", [])
    script.rpc(168, match(2, "nonexistent"))
    # 167 must preserve sequence even when caller IDs are mixed positive/negative.
    bulk = [{"msgId": f"cap-{i:04d}", "id": 10000 if i % 2 else -1} for i in range(620)]
    script.rpc(167, {"_delaymessageinfolist": bulk, "_arraylen": len(bulk)})
    script.delays(0, "", [delay(f"cap-{i:04d}", id=i + 12) for i in range(512)])
    script.rpc(168, match(0))
    script.delays(0, "", [])
    script.rpc(128, {}, 0)
    unavailable(script)
    return run_script(h, "ordinary-reopen", script)


def regression(h: Harness) -> dict:
    fixture = h.fresh("ordinary-database-fixture", h.args.kmc_seed)
    first, groups, rows = seed(h, fixture)
    phases = [first, reopen_and_delete(h, fixture, groups, rows)]
    final = OrdinaryScript(fixture, h.artifacts / "ordinary-final.logs")
    final.groups(multi(16, ""), groups)
    final.counts(["g00", "g16"], {"g00": 2, "g16": 1})
    final.delays(0, "", [])
    phases.append(run_script(h, "ordinary-final", final))
    # Damage ONLY a disposable clone: failed private initialization is not empty data.
    broken = h.clone(fixture, "ordinary-missing-private-key")
    (broken.private / "config_private.db").unlink()
    failed = OrdinaryScript(broken, h.artifacts / "ordinary-failed-init.logs", False)
    failed.rpc(1, {"_useraccount": "fixture-user", "_dbpath": str(broken.private) + os.sep}, 1)
    unavailable(failed)
    phases.append(run_script(h, "ordinary-failed-init", failed))
    return {"phases": phases, "public_abi_only": True, "profiles_used": False,
            "consumer_queries": sum(phase["consumer_queries"] for phase in phases)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--synthetic-only", action="store_true", required=True)
    parser.add_argument("--runner", type=Path, required=True)
    parser.add_argument("--native-sqlite", type=Path, required=True)
    parser.add_argument("--dependency-dir", type=Path, action="append", default=[])
    parser.add_argument("--kmc-seed", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=90)
    parser.set_defaults(application_seed=None)
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    os.umask(0o077)
    try:
        harness = Harness(args)
    except OSError as error:
        print(f"output prerequisite: {error}", file=sys.stderr)
        return 2
    harness.case("ordinary_database_public_abi_regression", lambda: regression(harness))
    return 1 if any(row["status"] == "fail" for row in harness.results) else 2 if any(
        row["status"] == "blocked" for row in harness.results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
