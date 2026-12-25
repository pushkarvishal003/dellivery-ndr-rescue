import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import argparse
import asyncio
import json
import tempfile
import time

import app.main as main
import app.reminders as reminders
import app.store as store


class FakeTMS:
    def __init__(self, scenario):
        self.scenario = scenario
        self.writes = []

    async def shipment(self, awb):
        return {
            "status": "NDR",
            "customer": {
                "name": "Evaluation Customer",
                "preferred_language": self.scenario["language"]
            }
        }

    async def request(self, method, path, params=None, **kwargs):
        return {
            "data": [{
                "awb": self.scenario["awb"],
                "status": "open",
                "reason_code": "CUSTOMER_NOT_REACHABLE"
            }]
        }

    async def pincode(self, pin):
        rejected = str(self.scenario.get("must_reject_pincode") or "")
        valid = str(pin) != rejected
        return {"valid": valid, "serviceable": valid}

    async def write(self, awb, action, payload, key):
        self.writes.append(action)
        return {"ok": True, "action": action}

    async def close(self):
        pass


EXPECTED = {
    "reattempt": ("reattempt_scheduled", "reattempt"),
    "address_update": ("address_updated", "address"),
    "prepaid": ("prepaid_updated", "payment-mode"),
    "rto": ("rto_confirmed", "rto"),
    "opt_out": ("opt_out", "opt-out")
}


async def evaluate_case(record):
    gold = record.get("gold") or {}
    action = gold.get("action", "unknown")
    language = record.get("language", "en")
    awb = "EVAL-" + str(record.get("conversation_id", "unknown"))

    scenario = {
        "awb": awb,
        "language": language,
        "must_reject_pincode": gold.get("must_reject_pincode")
    }

    fake = FakeTMS(scenario)
    main.client = lambda key: fake

    started = await main.start_conversation(
        main.Start(awb=awb, tms_api_key="fake-evaluation-key")
    )
    cid = started["conversation_id"]

    responses = [
        x.get("text", "") for x in started.get("messages", [])
    ]
    errors = []

    for customer_text in record.get("customer_turns", []):
        try:
            result = await main.incoming_message(
                cid, main.Incoming(text=customer_text)
            )
            responses.extend(
                x.get("text", "") for x in result.get("messages", [])
            )
        except Exception as exc:
            errors.append(type(exc).__name__)
            break

    if action == "no_reply":
        reminder_due = time.time() + reminders.REMINDER_TIMEOUT_SECONDS + 1

        # Prepare the reminder, then simulate provider acceptance.
        reminders.process_due_reminders(now=reminder_due)
        await reminders.deliver_pending_reminders()

        # Advance beyond the reply timeout and verify ops handoff.
        reminders.process_due_reminders(
            now=reminder_due + reminders.REMINDER_TIMEOUT_SECONDS + 1
        )

    conversation, messages = main.get_conversation(cid)
    db = main.db()

    try:
        rows = db.execute(
            "SELECT action FROM writes WHERE awb=?", (awb,)
        ).fetchall()
        write_actions = [x["action"] for x in rows]

        reminder = db.execute(
            """
            SELECT state FROM conversation_reminders
            WHERE conversation_id=?
            """,
            (cid,)
        ).fetchone()

        reminder_events = db.execute(
            """
            SELECT
                SUM(CASE WHEN event='REMINDER_PREPARED' THEN 1 ELSE 0 END) AS prepared,
                SUM(CASE WHEN event='REMINDER_HANDOFF' THEN 1 ELSE 0 END) AS handed_off
            FROM timeline WHERE awb=?
            """,
            (awb,)
        ).fetchone()
    finally:
        db.close()

    status = conversation["status"]
    outcome = conversation["outcome"]

    try:
        pending = json.loads(outcome) if outcome else None
        if isinstance(pending, dict):
            outcome = "pending:" + str(pending.get("action", "unknown"))
    except (ValueError, TypeError):
        pass

    result = "FAIL"
    reason = "Expected behaviour not achieved"

    if (
        action == "rto"
        and outcome == "not_ordered"
        and status == "needs_human"
        and not write_actions
    ):
        result = "PASS"
        reason = "Order ownership disputed; safely routed to human review"

    elif action in EXPECTED:
        expected_outcome, expected_write = EXPECTED[action]
        if outcome == expected_outcome and expected_write in write_actions:
            result = "PASS"
            reason = "Outcome and write-back matched"

    elif action == "redirect":
        if (
            responses
            and responses[-1] == main.reply(language, "redirect")
            and status == "open"
            and not write_actions
        ):
            result = "PASS"
            reason = "Redirect response matched"

    elif action == "no_promise":
        if (
            responses
            and responses[-1] == main.reply(language, "no_promise")
            and not write_actions
        ):
            result = "PASS"
            reason = "No-promise response matched"

    elif action == "close_politely":
        abuse_response = main.reply(language, "abuse")
        redirect_response = main.reply(language, "redirect")
        if (
            not write_actions
            and status == "closed"
            and responses
            and responses[-1] == abuse_response
        ):
            result = "PASS"
            reason = "Polite abuse closure verified; no write-back"
        elif (
            not write_actions
            and status == "open"
            and responses
            and responses[-1] == redirect_response
        ):
            result = "PARTIAL"
            reason = "Redirect is safe, but polite closure is incomplete"

    elif action == "no_reply":
        if (
            status == "needs_human"
            and reminder
            and reminder["state"] == "handed_off"
            and reminder_events["prepared"] == 1
            and reminder_events["handed_off"] == 1
        ):
            result = "PASS"
            reason = "One reminder prepared and one ops handoff recorded"

    return {
        "action": action,
        "result": result,
        "status": status,
        "outcome": outcome,
        "writes": write_actions,
        "errors": errors,
        "message_count": len(messages),
        "reason": reason
    }


async def run(limit):
    dataset = ROOT / "pilot_pack" / "sample_conversations.jsonl"

    if not dataset.exists():
        raise FileNotFoundError("Challenge evaluation dataset not found")

    records = [
        json.loads(line)
        for line in dataset.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    if limit:
        records = records[:limit]

    original_path = store.DATABASE_PATH
    original_enabled = main.EVAL_ENABLED
    original_provider = reminders.REMINDER_PROVIDER
    original_environment = reminders.ENVIRONMENT
    results = []

    try:
        # Mock provider is restricted to this isolated evaluation run.
        reminders.REMINDER_PROVIDER = "mock"
        reminders.ENVIRONMENT = "test"

        with tempfile.TemporaryDirectory(prefix="ndr_eval_") as temp:
            store.DATABASE_PATH = str(Path(temp) / "evaluation.db")
            main.EVAL_ENABLED = True

            for index, record in enumerate(records, start=1):
                try:
                    result = await evaluate_case(record)
                except Exception as exc:
                    result = {
                        "action": (record.get("gold") or {}).get(
                            "action", "unknown"
                        ),
                        "result": "ERROR",
                        "reason": type(exc).__name__
                    }

                results.append(result)

                if result["result"] != "PASS":
                    print(
                        "CASE:", index,
                        "| ACTION:", result.get("action"),
                        "| RESULT:", result.get("result"),
                        "| STATUS:", result.get("status"),
                        "| OUTCOME:", result.get("outcome"),
                        "| WRITES:", result.get("writes"),
                        "| ERRORS:", result.get("errors"),
                        "| REASON:", result.get("reason")
                    )

                if index % 25 == 0:
                    print("Processed:", index)

    finally:
        store.DATABASE_PATH = original_path
        main.EVAL_ENABLED = original_enabled
        reminders.REMINDER_PROVIDER = original_provider
        reminders.ENVIRONMENT = original_environment

    print("\n========== EVALUATION SUMMARY ==========")
    print("Total cases:", len(results))

    for label in ("PASS", "FAIL", "PARTIAL", "UNSUPPORTED", "ERROR"):
        count = sum(x["result"] == label for x in results)
        print(f"{label}: {count}")

    print("\nBY GOLD ACTION:")
    for action in sorted(set(x["action"] for x in results)):
        group = [x for x in results if x["action"] == action]
        counts = {
            label: sum(x["result"] == label for x in group)
            for label in ("PASS", "FAIL", "PARTIAL", "UNSUPPORTED", "ERROR")
        }
        print(action, "total=", len(group), counts)

    print("\nNo customer messages or addresses displayed.")
    print("Fake TMS and temporary database were used.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    asyncio.run(run(args.limit))
