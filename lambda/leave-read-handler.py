import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import boto3
from boto3.dynamodb.conditions import Key

dynamodb = boto3.resource("dynamodb")

REQUESTS_TABLE = os.environ["REQUESTS_TABLE"]
BALANCES_TABLE = os.environ["BALANCES_TABLE"]
CONFIG_TABLE = os.environ.get("CONFIG_TABLE", "")


def to_num(val, default=0):
    if val is None:
        return default
    d = Decimal(str(val))
    return int(d) if d % 1 == 0 else float(d)


def json_default(obj):
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def respond(status_code, payload):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
        },
        "body": json.dumps(payload, default=json_default),
    }


def get_path(event):
    if not isinstance(event, dict):
        return ""
    return (
        event.get("rawPath")
        or event.get("path")
        or ((event.get("requestContext") or {}).get("http") or {}).get("path")
        or ""
    )


def lambda_handler(event, context):
    try:
        params = (event or {}).get("queryStringParameters") or {}
        employee_id = (params.get("employee_id") or "emp-001").strip()
        path = get_path(event)

        if path.endswith("/leaves"):
            req_table = dynamodb.Table(REQUESTS_TABLE)
            res = req_table.query(KeyConditionExpression=Key("employee_id").eq(employee_id))
            items = res.get("Items", [])
            return respond(200, {"employee_id": employee_id, "leaves": items, "items": items})

        if path.endswith("/approvals"):
            req_table = dynamodb.Table(REQUESTS_TABLE)
            items, kwargs = [], {}
            while True:
                res = req_table.scan(**kwargs)
                items += res.get("Items", [])
                if "LastEvaluatedKey" not in res:
                    break
                kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]
            def card(r, ts_key, ts):
                return {
                    "id": r["request_id"], "employee_id": r["employee_id"],
                    "emp": r["employee_id"], "type": r.get("leave_type"),
                    "days": r.get("days"), "from": r.get("from_date"),
                    "to": r.get("to_date"), "reason": r.get("reason", ""),
                    ts_key: ts,
                }
            week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
            return respond(200, {
                "pendingHR": [card(r, "pendingSince", r.get("created_at"))
                              for r in items if r.get("status") == "PENDING_HR"],
                "pendingManager": [card(r, "escalatedAt", r.get("escalated_at") or r.get("created_at"))
                                   for r in items if r.get("status") == "PENDING_MANAGER"],
                "leaves": [{"emp": r["employee_id"], "type": r.get("leave_type"),
                            "from": r.get("from_date"), "to": r.get("to_date")}
                           for r in items if r.get("status") == "APPROVED"],
                "approvedThisWeek": sum(1 for r in items if r.get("status") == "APPROVED"
                                        and (r.get("updated_at") or "") >= week_ago),
            })

        if path.endswith("/balances"):
            bal_table = dynamodb.Table(BALANCES_TABLE)
            res = bal_table.query(KeyConditionExpression=Key("employee_id").eq(employee_id))
            rows = res.get("Items", [])

            configs = {}
            if CONFIG_TABLE:
                cfg_table = dynamodb.Table(CONFIG_TABLE)
                for c in cfg_table.scan().get("Items", []):
                    if "leave_type" in c:
                        configs[c["leave_type"].lower()] = c

            current_year = str(datetime.now(timezone.utc).year)
            balances = {}

            for r in rows:
                type_year = r.get("type_year", "")
                if "#" in type_year:
                    l_type, yr = type_year.split("#", 1)
                else:
                    l_type = (r.get("leave_type") or type_year).lower()
                    yr = str(r.get("year") or current_year)

                l_type = l_type.lower()
                # Prefer current year if multiple years exist for the same leave type
                if l_type in balances and yr != current_year:
                    continue

                used = Decimal(str(r.get("used", 0)))
                cf = Decimal(str(r.get("carry_forward", 0)))
                cfg = configs.get(l_type, {})
                quota_raw = r.get("quota") if r.get("quota") is not None else cfg.get("annual_quota")

                if quota_raw is None:
                    balances[l_type] = {
                        "used": to_num(used),
                        "carry_forward": to_num(cf),
                        "unlimited": True,
                    }
                else:
                    quota_dec = Decimal(str(quota_raw))
                    remaining = quota_dec + cf - used
                    balances[l_type] = {
                        "quota": to_num(quota_dec),
                        "carry_forward": to_num(cf),
                        "used": to_num(used),
                        "remaining": to_num(remaining),
                        "available": to_num(remaining),
                    }

            return respond(200, {"employee_id": employee_id, "balances": balances, "items": rows})

        return respond(404, {"error": f"Unsupported path: {path}"})
    except Exception as exc:
        return respond(500, {"error": str(exc)})