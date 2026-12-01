# LeaveDesk — Smart Leave & Absence Management Engine

An event-driven, serverless leave and absence management system built on AWS[cite: 1, 2, 3, 4, 5, 6, 7, 8]. Created as a DevOps and cloud engineering internship project, **LeaveDesk** automates leave balance and overlap checks, orchestrates stateful approval workflows with timeout escalations, sends email notifications, and provides real-time absence visibility across employees, HR admins, and managers.

---

## Architecture Overview

The application uses managed AWS services to separate static UI hosting, REST API endpoints, durable workflow orchestration, NoSQL persistence, and scheduled maintenance:

* **Frontend (`Amazon S3` + `Amazon Cognito`)**: Static HTML/JavaScript portals (`employee.html` and `manager.html`) protected with Cognito Hosted UI OAuth2 token authentication.
* **API & Compute (`Amazon API Gateway` + `AWS Lambda`)**: Python Lambda functions serving leave submissions, balance and history queries, approval actions, and HMAC-signed one-click approval URLs.
* **Workflow Orchestration (`AWS Step Functions`)**: Callback-driven state machine (`waitForTaskToken`) managing HR review, automatic escalation to the Manager after 5 days (`432000s`), and automatic rejection after a further 5-day timeout.
* **Database (`Amazon DynamoDB`)**: Dedicated tables for leave requests, per-employee yearly balances, and dynamic leave policy configuration.
* **Notifications & Scheduling (`Amazon SNS`, `Amazon SES`, `Amazon EventBridge`)**: Approval alerts via SNS, lifecycle status emails via SES, and weekly carry-forward cap enforcement and balance summaries via EventBridge.

```text
[Employee / HR / Manager Browser]
        │  (Cognito JWT Token)
        ▼
[S3 Static Website] ──► [API Gateway]
                              │
        ┌─────────────────────┼─────────────────────┐
        ▼                     ▼                     ▼
[leave-read-handler]  [leave-submit-handler]  [leave-decision-handler]
  (GET /leaves,         (Validate Quota &       (Verify HMAC Token or
   /balances,            Overlaps, Write DDB,    Call SendTaskSuccess
   /approvals)           Start SFN & SNS)      on Step Functions)
                              │                     │
                              ▼                     ▼
                     [AWS Step Functions State Machine]
                     (WaitForHRApproval ──► EscalateToManager ──► Finalize)
                                      │
                                      ▼
                          [leave-finalize-handler]
                          (Update DDB Balance on Approval
                           & Send SES Status Email)

```