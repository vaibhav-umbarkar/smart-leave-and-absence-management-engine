import os
from decimal import Decimal
import boto3

dynamodb = boto3.resource("dynamodb")
ses = boto3.client("ses")

BALANCES_TABLE = os.environ["BALANCES_TABLE"]
CONFIG_TABLE = os.environ["CONFIG_TABLE"]
SENDER_EMAIL = os.environ["SENDER_EMAIL"]


def lambda_handler(event, context):
    bal_table = dynamodb.Table(BALANCES_TABLE)
    cfg_table = dynamodb.Table(CONFIG_TABLE)

    configs = {
        c["leave_type"]: c
        for c in cfg_table.scan().get("Items", [])
    }
    balances = bal_table.scan().get("Items", [])

    by_employee = {}
    for b in balances:
        emp_id = b["employee_id"]
        l_type = b.get("leave_type", "unknown")
        cfg = configs.get(l_type, {})

        # Cap carry_forward if configured
        if "carry_forward_cap" in cfg and "carry_forward" in b:
            cap = Decimal(str(cfg["carry_forward_cap"]))
            curr_cf = Decimal(str(b["carry_forward"]))
            if curr_cf > cap:
                b["carry_forward"] = cap
                bal_table.update_item(
                    Key={"employee_id": emp_id, "type_year": b["type_year"]},
                    UpdateExpression="SET carry_forward = :cap",
                    ExpressionAttributeValues={":cap": cap},
                )

        by_employee.setdefault(emp_id, []).append(b)

    emailed_count = 0
    for emp_id, items in by_employee.items():
        recipient = next((x.get("employee_email") for x in items if x.get("employee_email")), None)
        if not recipient:
            continue

        lines = [f"Hi {emp_id},", "", "Here is your weekly leave balance summary:", ""]
        for x in items:
            l_type = x.get("leave_type", "unknown")
            year = x.get("year", "")
            used = Decimal(str(x.get("used", 0)))
            cf = Decimal(str(x.get("carry_forward", 0)))
            quota = x.get("quota")
            if quota is None:
                lines.append(f"- {l_type.title()} ({year}): Unlimited | Used: {used}")
            else:
                avail = max(Decimal("0"), Decimal(str(quota)) + cf - used)
                lines.append(f"- {l_type.title()} ({year}): {avail} available (Quota {quota} + Carry {cf} - Used {used})")

        ses.send_email(
            Source=SENDER_EMAIL,
            Destination={"ToAddresses": [recipient]},
            Message={
                "Subject": {"Data": "Weekly Leave Balance Summary", "Charset": "UTF-8"},
                "Body": {"Text": {"Data": "\n".join(lines), "Charset": "UTF-8"}},
            },
        )
        emailed_count += 1

    return {"employees_notified": emailed_count}