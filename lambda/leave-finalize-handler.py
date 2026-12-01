import json
import os
from datetime import date, datetime, timezone
from decimal import Decimal
import boto3

dynamodb = boto3.resource("dynamodb")
ses = boto3.client("ses")

REQUESTS_TABLE = os.environ["REQUESTS_TABLE"]
BALANCES_TABLE = os.environ["BALANCES_TABLE"]
SENDER_EMAIL = os.environ["SENDER_EMAIL"]


def send_ses_email(to_addr, subject, body_text):
    if not to_addr:
        return
    ses.send_email(
        Source=SENDER_EMAIL,
        Destination={"ToAddresses": [to_addr]},
        Message={
            "Subject": {"Data": subject, "Charset": "UTF-8"},
            "Body": {"Text": {"Data": body_text, "Charset": "UTF-8"}},
        },
    )


def lambda_handler(event, context):
    data = event or {}
    action = data.get("action", "FINALIZE")
    employee_id = data["employee_id"]
    request_id = data["request_id"]

    req_table = dynamodb.Table(REQUESTS_TABLE)
    bal_table = dynamodb.Table(BALANCES_TABLE)
    now_iso = datetime.now(timezone.utc).isoformat()

    if action in ("REGISTER_HR_WAIT", "REGISTER_MANAGER_WAIT"):
        task_token = data.get("task_token", "")
        req_table.update_item(
            Key={"employee_id": employee_id, "request_id": request_id},
            UpdateExpression="SET task_token = :tt, updated_at = :now",
            ExpressionAttributeValues={":tt": task_token, ":now": now_iso},
        )
        return {"ok": True, "action": action, "request_id": request_id}

    if action == "ESCALATE_TO_MANAGER":
        req_table.update_item(
            Key={"employee_id": employee_id, "request_id": request_id},
            UpdateExpression="SET #st = :st, escalated_at = :now, updated_at = :now REMOVE task_token",
            ExpressionAttributeNames={"#st": "status"},
            ExpressionAttributeValues={":st": "PENDING_MANAGER", ":now": now_iso},
        )
        return {"ok": True, "action": action, "request_id": request_id, "status": "PENDING_MANAGER"}

    final_status = data.get("final_status", "REJECTED")
    reason_note = data.get("reason_note", "")

    item = req_table.get_item(Key={"employee_id": employee_id, "request_id": request_id}).get("Item", {})
    leave_type = data.get("leave_type") or item.get("leave_type", "earned")
    from_date = data.get("from_date") or item.get("from_date", "")
    to_date = data.get("to_date") or item.get("to_date", "")
    days = Decimal(str(data.get("days") if data.get("days") is not None else item.get("days", 0)))
    employee_email = data.get("employee_email") or item.get("employee_email") or SENDER_EMAIL

    if final_status == "APPROVED":
        year = date.fromisoformat(from_date).year if from_date else datetime.now(timezone.utc).year
        type_year = f"{leave_type}#{year}"
        bal_table.update_item(
            Key={"employee_id": employee_id, "type_year": type_year},
            UpdateExpression="SET used = if_not_exists(used, :zero) + :d, updated_at = :now",
            ExpressionAttributeValues={":d": days, ":zero": Decimal("0"), ":now": now_iso},
        )

    req_table.update_item(
        Key={"employee_id": employee_id, "request_id": request_id},
        UpdateExpression="SET #st = :st, updated_at = :now, decision_note = :note REMOVE task_token",
        ExpressionAttributeNames={"#st": "status"},
        ExpressionAttributeValues={":st": final_status, ":now": now_iso, ":note": reason_note},
    )

    send_ses_email(
        employee_email,
        f"Leave Request {request_id}: {final_status}",
        (
            f"Hi {employee_id},\n\n"
            f"Your leave request {request_id} ({leave_type}, {from_date} to {to_date}, {days} day(s)) "
            f"is now {final_status}.\n"
            f"{'Note: ' + reason_note if reason_note else ''}"
        ),
    )

    return {
        "request_id": request_id,
        "employee_id": employee_id,
        "final_status": final_status,
    }
