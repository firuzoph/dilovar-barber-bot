import os
import requests

BOT_TOKEN = os.environ.get("BOT_TOKEN")
VERCEL_URL = os.environ.get("VERCEL_URL")

if not BOT_TOKEN or not VERCEL_URL:
    raise SystemExit("Нужно указать BOT_TOKEN и VERCEL_URL")

webhook_url = VERCEL_URL.rstrip("/") + "/api/webhook"
resp = requests.get(
    f"https://api.telegram.org/bot{BOT_TOKEN}/setWebhook",
    params={"url": webhook_url},
    timeout=20,
)
print(resp.json())
print("Webhook:", webhook_url)
