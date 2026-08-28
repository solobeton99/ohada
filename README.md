# OHADA Comptablite

A modular Flask-based accounting SaaS starter designed around OHADA and SYSCOHADA principles.

## Features

- Multi-company and multi-user accounting
- Configurable chart of accounts
- Journal posting with double-entry validation
- Customers, suppliers, invoices, and payment tracking
- Financial reporting and closing workflows
- Audit trail and compliance-ready architecture

## Run locally

1. Create a virtual environment:
   python -m venv venv
   source venv/bin/activate
2. Install dependencies:
   pip install -r requirements.txt
3. Start the application:
   python app.py
4. Visit http://localhost:5000

## Notes

This application intentionally keeps accounting rules configurable and references a modular OHADA/SYSCOHADA architecture instead of hard-coding legal rules into the UI. It is designed to support future integration with official accounting and tax sources.
