"""Scheduled background job to auto-expire past-due subscriptions and send 30/15/7/1-day reminders."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app
from app.db import get_db
from app.saas_billing import run_subscription_reminders


def main():
    app = create_app()
    with app.app_context():
        db = get_db()
        res = run_subscription_reminders(db)
        print(f"[reminders] expired={res['expired']} reminded={res['reminded']}")


if __name__ == "__main__":
    main()
