import hashlib
import hmac
import json
import os
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
import boto3
from boto3.dynamodb.conditions import Key

dynamodb = boto3.resource("dynamodb")
ses = boto3.client("ses")
sns = boto3.client("sns")
sfn = boto3.client("stepfunctions")

REQUESTS_TABLE = os.environ["REQUESTS_TABLE"]
BALANCES_TABLE = os.environ["BALANCES_TABLE"]
CONFIG_TABLE = os.environ["CONFIG_TABLE"]
SENDER_EMAIL = os.environ["SENDER_EMAIL"]
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]
STATE_MACHINE_ARN = os.environ["STATE_MACHINE_ARN"]
API_BASE_URL = os.environ.get("API_BASE_URL", "")
TOKEN_SECRET = os.environ.get("TOKEN_SECRET", "dev-secret-change-me")


def to_decimal(val):
    return Decimal(str(val))


def parse_iso_date(d_str):
    return date.fromisoformat(d_str)


def dates_overlap(start_a, end_a, start_b, end_b):
    return parse_iso_date(start_a) <= parse_iso_date(end_b) and parse_iso_date(end_a) >= parse_iso_date(start_b)


def sign_token(payload_dict):
    raw = json.dumps(payload_dict, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = hmac.new(TOKEN_SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return f"{json.dumps(payload_dict)}.{sig}"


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


def json_response(status_code, payload):
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"},
        "body": json.dumps(payload),
    }


def lambda_handler(event, context):
    try:
        body = json.loads(event.get("body") or "{}") if isinstance(event, dict) and "body" in event else event

        employee_id = body["employee_id"].strip()
        leave_type = body["leave_type"].strip().lower()
        from_date = body["from_date"].strip()
        to_date = body["to_date"].strip()
        days = to_decimal(body["days"])
        reason = body.get("reason", "").strip()

        start_d = parse_iso_date(from_date)
        end_d = parse_iso_date(to_date)
        today_d = date.today()

        if end_d < start_d:
            return json_response(400, {"error": "'to_date' cannot be earlier than 'from_date'"})

        if start_d < today_d or end_d < today_d:
            return json_response(400, {"error": "Past leave dates are not allowed"})

        req_table = dynamodb.Table(REQUESTS_TABLE)
        bal_table = dynamodb.Table(BALANCES_TABLE)
        cfg_table = dynamodb.Table(CONFIG_TABLE)

        year = start_d.year
        type_year = f"{leave_type}#{year}"

        cfg_item = cfg_table.get_item(Key={"leave_type": leave_type}).get("Item")
        if not cfg_item:
            return json_response(400, {"error": f"Unknown leave_type '{leave_type}'"})

        bal_item = bal_table.get_item(Key={"employee_id": employee_id, "type_year": type_year}).get("Item", {})
        employee_email = body.get("employee_email") or bal_item.get("employee_email") or SENDER_EMAIL
        manager_email = body.get("manager_email") or bal_item.get("manager_email") or SENDER_EMAIL
        hr_email = body.get("hr_email") or bal_item.get("hr_email") or SENDER_EMAIL

        request_id = f"LR-{uuid.uuid4().hex[:8].upper()}"
        now_iso = datetime.now(timezone.utc).isoformat()

        # 1. Check overlapping approved leaves for same employee
        existing_reqs = req_table.query(KeyConditionExpression=Key("employee_id").eq(employee_id)).get("Items", [])
        conflict = next(
            (
                r for r in existing_reqs
                if r.get("status") == "APPROVED" and dates_overlap(from_date, to_date, r["from_date"], r["to_date"])
            ),
            None,
        )

        # 2. Check leave quota if finite
        annual_quota = cfg_item.get("annual_quota")
        carry_forward = to_decimal(bal_item.get("carry_forward", 0))
        used = to_decimal(bal_item.get("used", 0))

        insufficient_balance = False
        available = None
        if annual_quota is not None:
            available = to_decimal(annual_quota) + carry_forward - used
            if days > available:
                insufficient_balance = True

        if conflict or insufficient_balance:
            reasons = []
            if conflict:
                reasons.append(f"Overlaps approved leave {conflict['request_id']} ({conflict['from_date']} to {conflict['to_date']})")
            if insufficient_balance:
                reasons.append(f"Insufficient {leave_type} balance: requested {days} day(s), available {available} day(s)")
            reject_reason = "; ".join(reasons)

            item = {
                "employee_id": employee_id,
                "request_id": request_id,
                "leave_type": leave_type,
                "from_date": from_date,
                "to_date": to_date,
                "days": days,
                "reason": reason,
                "status": "AUTO_REJECTED",
                "rejection_reason": reject_reason,
                "created_at": now_iso,
            }
            req_table.put_item(Item=item)

            send_ses_email(
                employee_email,
                f"Leave Request {request_id} Auto-Rejected",
                f"Hi {employee_id},\n\nYour leave request {request_id} ({leave_type}, {from_date} to {to_date}, {days} day(s)) was auto-rejected.\nReason: {reject_reason}",
            )

            return json_response(200, {"request_id": request_id, "status": "AUTO_REJECTED", "reason": reject_reason})

        # 3. Write PENDING_HR request (do NOT decrement used balance yet)
        item = {
            "employee_id": employee_id,
            "request_id": request_id,
            "leave_type": leave_type,
            "from_date": from_date,
            "to_date": to_date,
            "days": days,
            "reason": reason,
            "status": "PENDING_HR",
            "employee_email": employee_email,
            "manager_email": manager_email,
            "hr_email": hr_email,
            "created_at": now_iso,
        }
        req_table.put_item(Item=item)

        send_ses_email(
            employee_email,
            f"Leave Request {request_id} Submitted",
            f"Hi {employee_id},\n\nYour leave request {request_id} ({leave_type}, {from_date} to {to_date}, {days} day(s)) has been submitted and is pending HR/manager approval.",
        )

        # 4. Start Step Functions execution
        sfn_input = {
            "request_id": request_id,
            "employee_id": employee_id,
            "leave_type": leave_type,
            "from_date": from_date,
            "to_date": to_date,
            "days": float(days),
            "reason": reason,
            "employee_email": employee_email,
            "manager_email": manager_email,
            "hr_email": hr_email,
            "requires_hr_above_days": float(cfg_item.get("requires_hr_above_days", 5)),
        }
        exec_resp = sfn.start_execution(
            stateMachineArn=STATE_MACHINE_ARN,
            name=f"{request_id}-{int(time.time())}",
            input=json.dumps(sfn_input),
        )

        # 5. Build signed approval/rejection links & publish to SNS
        exp_ts = int(time.time()) + 72 * 3600
        approve_token = sign_token({"request_id": request_id, "employee_id": employee_id, "role": "manager", "decision": "APPROVED", "exp": exp_ts})
        reject_token = sign_token({"request_id": request_id, "employee_id": employee_id, "role": "manager", "decision": "REJECTED", "exp": exp_ts})

        approve_url = f"{API_BASE_URL}/leaves/decision?token={approve_token}"
        reject_url = f"{API_BASE_URL}/leaves/decision?token={reject_token}"

        sns_message = (
            f"New leave request {request_id} from {employee_id}\n"
            f"Type: {leave_type} | Dates: {from_date} to {to_date} | Days: {days}\n"
            f"Reason: {reason or 'N/A'}\n\n"
            f"Approve: {approve_url}\n"
            f"Reject:  {reject_url}\n"
        )
        sns.publish(TopicArn=SNS_TOPIC_ARN, Subject=f"Leave Approval Needed: {request_id}", Message=sns_message)

        return json_response(201, {
            "request_id": request_id,
            "status": "PENDING_HR",
            "execution_arn": exec_resp["executionArn"],
        })
    except Exception as exc:
        return json_response(500, {"error": str(exc)})