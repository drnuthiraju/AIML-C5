"""Intent catalogue and the SYNTHETIC utterance corpus used to train and test the intent router.

Each intent maps to one specialist agent and one tool. Training and test sentences come from
*different* template sets (held-out phrasings), so the reported routing accuracy measures
generalisation to unseen wording, not memorisation. All sentences are synthetic.
"""
from __future__ import annotations

import random

INTENTS: dict[str, dict] = {
    "hr.lookup": {"agent": "hr", "tool": "hr.find_employee", "label": "Find an employee"},
    "hr.onboard": {"agent": "hr", "tool": "hr.onboard_employee", "label": "Onboard a new hire"},
    "hr.leave_balance": {"agent": "hr", "tool": "hr.leave_balance", "label": "Check leave balance"},
    "hr.apply_leave": {"agent": "hr", "tool": "hr.apply_leave", "label": "Apply for leave"},
    "hr.headcount": {"agent": "hr", "tool": "hr.headcount", "label": "Headcount report"},
    "fin.payslip": {"agent": "finance", "tool": "fin.payslip", "label": "Payslip / salary breakdown"},
    "fin.payroll": {"agent": "finance", "tool": "fin.run_payroll", "label": "Run payroll"},
    "fin.invoices": {"agent": "finance", "tool": "fin.invoices", "label": "Invoice status"},
    "fin.reconcile": {"agent": "finance", "tool": "fin.reconcile", "label": "Reconcile payments"},
    "fin.expenses": {"agent": "finance", "tool": "fin.expense_summary", "label": "Expense summary"},
    "code.review": {"agent": "coding", "tool": "code.analyze", "label": "Code review / analysis"},
    "code.sql": {"agent": "coding", "tool": "code.generate_sql", "label": "Write a SQL query"},
    "code.access": {"agent": "coding", "tool": "code.provision_access", "label": "Provision system access"},
    "email.send": {"agent": "email", "tool": "email.send", "label": "Send / notify by email"},
    "email.draft": {"agent": "email", "tool": "email.draft", "label": "Draft an email"},
    "data.sales": {"agent": "data", "tool": "data.sales_report", "label": "Sales / revenue report"},
    "data.kpis": {"agent": "data", "tool": "data.kpis", "label": "KPI summary"},
    "support.customer": {"agent": "support", "tool": "support.find_customer", "label": "Customer profile"},
    "support.tickets": {"agent": "support", "tool": "support.tickets", "label": "Ticket lookup"},
    "support.kb": {"agent": "support", "tool": "support.kb_search", "label": "Help article search"},
    "support.reply": {"agent": "support", "tool": "support.reply_ticket", "label": "Reply to a ticket"},
}

SLOTS = {
    "emp": ["Karthik Iyer", "Asha Singh", "Tanvi Das", "Priya Gupta", "Rahul", "the new joiner", "Sneha", "Vikram Rao", "Meera"],
    "new": ["Rohan Mehta", "Anjali Nair", "Farhan Ali", "Lavanya Rao", "Sameer Kulkarni", "Nisha Verma"],
    "title": ["Data Analyst", "Software Engineer", "Accountant", "Support Associate", "QA Engineer", "Sales Manager"],
    "dept": ["Engineering", "Finance", "Sales", "Customer Support", "Data & Analytics", "Human Resources"],
    "month": ["October", "this month", "last month", "November", "September"],
    "vendor": ["AWS", "Microsoft", "Airtel", "Regus", "Zoho", "Dell"],
    "cust": ["Kaveri Foods", "Deccan Motors", "Godavari Pharma", "Nilgiri Retail", "Araku Coffee Co"],
    "ticket": ["TCK-3104", "TCK-3110", "TCK-3117", "TCK-3122"],
    "file": ["services/payroll_export.py", "api/tickets.py", "the invoice matcher", "jobs/onboarding.py"],
    "sys": ["GitHub and Jira", "Slack, VPN and GitHub", "AWS Console", "Jira and Figma"],
    "topic": ["API 429 errors", "resetting an admin password", "adding seats", "GST invoices", "slow exports"],
    "group": ["region", "product", "month", "customer"],
}

TRAIN = {
    "hr.lookup": ["find {emp} in the directory", "who is {emp}", "look up the employee record of {emp}", "get contact details for {emp}",
                  "which team is {emp} in", "search employees named {emp}", "show me {emp}'s profile", "who is the manager of {emp}"],
    "hr.onboard": ["onboard {new} as a {title} in {dept}", "add a new employee {new}, {title}, {dept} team", "create an employee record for new hire {new}",
                   "{new} joins {dept} as {title}, set them up in HR", "register new joiner {new} in {dept}", "hire {new} as {title}"],
    "hr.leave_balance": ["how many leaves does {emp} have left", "check leave balance for {emp}", "remaining casual leave of {emp}",
                         "what is my leave balance", "show {emp}'s sick and earned leave"],
    "hr.apply_leave": ["apply sick leave for {emp} tomorrow", "book casual leave for {emp} from 20 to 22 November", "file a leave request for {emp}",
                       "put in earned leave for me next friday", "mark {emp} on leave on Monday"],
    "hr.headcount": ["headcount by department", "how many people work in {dept}", "give me the team size report", "how many employees do we have",
                     "staff count per department"],
    "fin.payslip": ["calculate the payslip for {emp}", "what is the take-home salary for a CTC of 12 lakh", "salary breakdown for {emp}",
                    "show net pay, PF and TDS for {emp}", "compute monthly in-hand for 18 LPA", "what will {emp} get in hand",
                    "show me the payslip of {emp}", "show my payslip", "{emp}'s salary", "how much does {emp} earn"],
    "fin.payroll": ["run payroll for {month}", "process salaries for {dept} for {month}", "post the payroll run for {month}",
                    "execute the monthly payroll", "pay salaries for {month}"],
    "fin.invoices": ["list overdue invoices", "which vendor invoices are still open", "show invoices from {vendor}", "how much do we owe {vendor}",
                     "unpaid bills this quarter", "status of invoices from {vendor}"],
    "fin.reconcile": ["reconcile vendor payments with invoices", "match payments against invoices for {month}", "find short payments to vendors",
                      "do the payment reconciliation", "check which invoices were underpaid"],
    "fin.expenses": ["summarise expenses for {dept}", "expense report for the last quarter", "how much did we spend on travel",
                     "show pending expense claims", "department wise spending summary"],
    "code.review": ["review the code in {file}", "analyse {file} for security issues", "run a code scan on the repo", "check {file} for bugs",
                    "find vulnerabilities in our codebase", "what is wrong with {file}"],
    "code.sql": ["write a SQL query for revenue by {group}", "generate SQL to list overdue invoices", "give me the query for top customers",
                 "SQL for ticket counts by priority", "create a select statement for expenses by department"],
    "code.access": ["give {emp} access to {sys}", "provision {sys} for {new}", "set up accounts on {sys} for the new joiner",
                    "grant {emp} {sys} permissions", "create logins for {emp} on {sys}"],
    "email.send": ["email {emp} the details", "send a welcome email to {new}", "notify the finance team by mail", "mail the summary to {emp}",
                   "send an email to {cust} about it", "let {emp} know by email", "inform the manager over email",
                   "notify {emp}'s manager", "notify her manager", "inform his manager", "let their manager know", "tell the team lead by mail",
                   "send the findings to {emp}", "email me the report"],
    "email.draft": ["draft an email to {emp}", "write a mail to {cust} but do not send it", "prepare an email draft for the team",
                    "compose a note to {emp} for review"],
    "data.sales": ["sales report by {group}", "revenue for the last quarter by {group}", "how did sales do this month", "show revenue trend by month",
                   "which region sold the most", "top products by revenue"],
    "data.kpis": ["give me the KPI dashboard", "how is the business doing", "key metrics for the last 30 days", "company KPIs summary",
                  "business health overview", "how are we doing this quarter", "how is the company performing", "the KPI summary"],
    "support.customer": ["show the profile of {cust}", "who is our contact at {cust}", "customer details for {cust}", "what tier is {cust}",
                         "how much revenue from {cust}"],
    "support.tickets": ["show open tickets for {cust}", "what is the status of {ticket}", "list high priority tickets", "any pending support tickets",
                        "look up ticket {ticket}"],
    "support.kb": ["search the help articles for {topic}", "how do I fix {topic}", "find the knowledge base article on {topic}",
                   "what does the documentation say about {topic}"],
    "support.reply": ["reply to {ticket} with the fix", "respond to the customer on {ticket}", "answer ticket {ticket} and mark it pending",
                      "post a resolution on {ticket}"],
}

TEST = {
    "hr.lookup": ["pull up the HR record for {emp}", "I need {emp}'s work email", "where does {emp} sit and who do they report to"],
    "hr.onboard": ["we hired {new} for {dept}, please create their employee profile", "new joiner {new} starts next week as {title}", "set up {new} in the HR system as a {title}"],
    "hr.leave_balance": ["does {emp} have any leave remaining", "leave days available for {emp}", "how much leave is left for me"],
    "hr.apply_leave": ["{emp} is sick today, record a sick leave", "request two days off for {emp} next week", "log leave for {emp} on Friday"],
    "hr.headcount": ["team strength across departments", "number of staff in {dept}", "org size by department"],
    "fin.payslip": ["what's the monthly take home for {emp}", "break down the salary of {emp} into PF and tax", "in-hand pay for a 9 lakh package"],
    "fin.payroll": ["kick off the salary run for {month}", "disburse {month} salaries for {dept}", "close payroll for {month}"],
    "fin.invoices": ["which supplier bills are overdue", "outstanding amount owed to {vendor}", "open payables list"],
    "fin.reconcile": ["tally vendor payments against bills", "are there any mismatches between payments and invoices", "reconciliation of accounts payable for {month}"],
    "fin.expenses": ["breakdown of spending by category", "what did {dept} claim in expenses", "travel and meals spend summary"],
    "code.review": ["audit {file} for vulnerabilities", "do a static analysis of the repository", "is {file} safe to deploy"],
    "code.sql": ["write me a query that shows revenue per {group}", "generate a SELECT for open tickets", "SQL to fetch top 5 customers by revenue"],
    "code.access": ["{new} needs {sys} accounts", "enable {sys} for {emp}", "onboard {emp} onto {sys}"],
    "email.send": ["shoot an email to {emp} with this", "notify {cust} via email", "send the report to the finance head by email"],
    "email.draft": ["prepare a draft mail for {cust}, don't send", "compose an email to {emp} for my review", "write up an email draft to the team"],
    "data.sales": ["revenue split by {group}", "quarterly sales performance", "monthly revenue trend"],
    "data.kpis": ["overall business metrics please", "show me the main KPIs", "how are we performing this month overall"],
    "support.customer": ["account details of {cust}", "tell me about our customer {cust}", "which tier does {cust} belong to"],
    "support.tickets": ["any open complaints from {cust}", "check ticket {ticket}", "show urgent support tickets"],
    "support.kb": ["is there an article about {topic}", "help doc for {topic}", "knowledge base answer for {topic}"],
    "support.reply": ["send a response on ticket {ticket}", "update {ticket} with our answer", "reply to the customer on {ticket} and set it pending"],
}


def _fill(tpl: str, rnd: random.Random) -> str:
    out = tpl
    for k, vals in SLOTS.items():
        while "{" + k + "}" in out:
            out = out.replace("{" + k + "}", rnd.choice(vals), 1)
    return out


def corpus(split: str = "train", per_template: int = 6, seed: int = 7) -> list[tuple[str, str]]:
    rnd = random.Random(seed if split == "train" else seed + 1)
    src = TRAIN if split == "train" else TEST
    rows = []
    for intent, tpls in src.items():
        for t in tpls:
            n = per_template if "{" in t else 1
            seen = set()
            for _ in range(n):
                s = _fill(t, rnd)
                if s not in seen:
                    seen.add(s)
                    rows.append((s, intent))
    return rows
