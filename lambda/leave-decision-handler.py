import hashlib
import hmac
import json
import os
import time
import boto3
from boto3.dynamodb.conditions import Attr

dynamodb = boto3.resource("dynamodb")
sfn = boto3.client("stepfunctions")
lambda_client = boto3.client("lambda")

REQUESTS_TABLE = os.environ["REQUESTS_TABLE"]
TOKEN_SECRET = os.environ.get("TOKEN_SECRET", "dev-secret-change-me")
FINALIZE_FUNCTION_NAME = os.environ.get("FINALIZE_FUNCTION_NAME", "")

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
}


def verify_token(token_str):
    if not token_str or "." not in token_str:
        raise ValueError("Malformed token")
    payload_raw, sig = token_str.rsplit(".", 1)
    expected_sig = hmac.new(TOKEN_SECRET.encode("utf-8"), payload_raw.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        raise ValueError("Invalid token signature")
    payload = json.loads(payload_raw)
    if int(payload.get("exp", 0)) < int(time.time()):
        raise ValueError("Token expired")
    return payload


def html_response(status_code, title, message):
    body = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>body{{font-family:system-ui,sans-serif;background:#f5f7fb;display:grid;place-items:center;height:100vh;margin:0}}
.box{{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:28px;max-width:420px;text-align:center}}</style></head>
<body><div class="box"><h2>{title}</h2><p>{message}</p></div></body></html>"""
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "text/html; charset=utf-8"},
        "body": body,
    }


def get_http_method(event):
    if not isinstance(event, dict):
        return ""
    return (
        event.get("httpMethod")
        or (((event.get("requestContext") or {}).get("http") or {}).get("method"))
        or ""
    ).upper()


def find_request_item(req_table, employee_id, request_id):
    if employee_id:
        return req_table.get_item(Key={"employee_id": employee_id, "request_id": request_id}).get("Item")
    resp = req_table.scan(FilterExpression=Attr("request_id").eq(request_id))
    items = resp.get("Items", [])
    return items[0] if items else None


def apply_decision(req_table, item, employee_id, request_id, decision, approver_role):
    task_token = item.get("task_token")
    if task_token:
        sfn.send_task_success(
            taskToken=task_token,
            output=json.dumps({
                "decision": decision,
                "role": approver_role,
                "employee_id": employee_id,
                "request_id": request_id,
            }),
        )
        return

    req_table.update_item(
        Key={"employee_id": employee_id, "request_id": request_id},
        UpdateExpression="SET #st = :st, decided_by = :r",
        ExpressionAttributeNames={"#st": "status"},
        ExpressionAttributeValues={":st": decision, ":r": approver_role},
    )

    if FINALIZE_FUNCTION_NAME:
        lambda_client.invoke(
            FunctionName=FINALIZE_FUNCTION_NAME,
            InvocationType="Event",
            Payload=json.dumps({
                "employee_id": employee_id,
                "request_id": request_id,
                "final_status": decision,
                "reason_note": f"Decided by {approver_role}",
            }),
        )


def lambda_handler(event, context):
    method = get_http_method(event)
    if method == "OPTIONS":
        return {"statusCode": 200, "headers": CORS_HEADERS, "body": ""}

    params = (event or {}).get("queryStringParameters") or {}
    has_body = bool((event or {}).get("body"))
    if method == "POST" or (has_body and not params.get("token")):
        return handle_dashboard_decision(event)

    try:
        token_str = params.get("token", "")
        claims = verify_token(token_str)

        employee_id = claims["employee_id"]
        request_id = claims["request_id"]
        decision = claims["decision"]
        approver_role = claims.get("role", "manager")

        req_table = dynamodb.Table(REQUESTS_TABLE)
        item = req_table.get_item(Key={"employee_id": employee_id, "request_id": request_id}).get("Item")
        if not item:
            return html_response(404, "Not Found", f"Leave request {request_id} was not found.")

        apply_decision(req_table, item, employee_id, request_id, decision, approver_role)

        return html_response(
            200,
            f"Recorded: {decision}",
            f"Request <b>{request_id}</b> for <b>{employee_id}</b> has been marked as <b>{decision}</b> by {approver_role}.",
        )
    except Exception as exc:
        return html_response(400, "Decision Failed", str(exc))


def handle_dashboard_decision(event):
    try:
        raw_body = event.get("body") or "{}"
        body = json.loads(raw_body) if isinstance(raw_body, str) else raw_body

        request_id = body.get("request_id")
        employee_id = body.get("employee_id")
        decision = body.get("decision")
        role = body.get("role", "hr")

        if not request_id:
            return {"statusCode": 400, "headers": CORS_HEADERS, "body": json.dumps({"error": "Missing request_id"})}
        if decision not in ("APPROVED", "REJECTED"):
            return {"statusCode": 400, "headers": CORS_HEADERS, "body": json.dumps({"error": "Invalid decision"})}

        req_table = dynamodb.Table(REQUESTS_TABLE)
        item = find_request_item(req_table, employee_id, request_id)
        if not item:
            return {"statusCode": 404, "headers": CORS_HEADERS, "body": json.dumps({"error": "Request not found"})}

        resolved_emp_id = item["employee_id"]
        apply_decision(req_table, item, resolved_emp_id, request_id, decision, role)

        return {
            "statusCode": 200,
            "headers": CORS_HEADERS,
            "body": json.dumps({"ok": True, "request_id": request_id, "status": decision}),
        }
    except Exception as exc:
        return {"statusCode": 400, "headers": CORS_HEADERS, "body": json.dumps({"error": str(exc)})}