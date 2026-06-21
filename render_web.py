#!/usr/bin/env python3
"""Render web entrypoint: Telegram webhook + dashboard in one process."""

import argparse
import logging
import os
import secrets

from aiohttp import web
from telegram import Update

import dashboard
from main import BOT_TOKEN, RevivalDetectorBot

logger = logging.getLogger(__name__)


def build_dashboard_url(base_url: str, dashboard_token: str) -> str:
    base = base_url.rstrip("/")
    return f"{base}/?token={dashboard_token}" if dashboard_token else f"{base}/"


def create_web_app(bot: RevivalDetectorBot, webhook_secret: str) -> web.Application:
    app = web.Application()
    app["bot"] = bot
    app["webhook_secret"] = webhook_secret

    app.router.add_get("/", dashboard.index)
    app.router.add_get("/api/state", dashboard.api_state)
    app.router.add_route("*", "/api/settings", dashboard.api_settings)
    app.router.add_post("/api/note", dashboard.api_note)
    app.router.add_post("/api/action", dashboard.api_action)
    app.router.add_get("/api/export", dashboard.api_export)
    app.router.add_get("/api/pair/{pair}", dashboard.api_pair)
    app.router.add_get("/api/stream", dashboard.api_stream)
    app.router.add_get("/charts/{name}", dashboard.chart_file)
    app.router.add_post(f"/telegram-webhook/{webhook_secret}", telegram_webhook)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


async def telegram_webhook(request: web.Request) -> web.Response:
    bot: RevivalDetectorBot = request.app["bot"]
    data = await request.json()
    update = Update.de_json(data, bot.app.bot)
    await bot.app.process_update(update)
    return web.Response(text="ok")


async def on_startup(app: web.Application):
    bot: RevivalDetectorBot = app["bot"]
    webhook_secret = app["webhook_secret"]
    external_url = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_URL") or ""
    if not external_url:
        logger.warning("RENDER_EXTERNAL_URL is not set; webhook will not be configured")

    await bot.app.initialize()
    await bot.on_startup(bot.app)
    await bot.app.start()

    if external_url:
        webhook_url = f"{external_url.rstrip('/')}/telegram-webhook/{webhook_secret}"
        await bot.app.bot.set_webhook(
            webhook_url,
            drop_pending_updates=True,
            secret_token=webhook_secret,
        )
        logger.info("Telegram webhook configured: %s", webhook_url)


async def on_shutdown(app: web.Application):
    bot: RevivalDetectorBot = app["bot"]
    try:
        await bot.app.bot.delete_webhook(drop_pending_updates=False)
    except Exception as exc:
        logger.warning("Could not delete Telegram webhook: %s", exc)
    await bot.on_shutdown(bot.app)
    await bot.app.stop()
    await bot.app.shutdown()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("DASHBOARD_HOST", "0.0.0.0"))
    parser.add_argument("--port", default=int(os.getenv("PORT", "8080")), type=int)
    args = parser.parse_args()

    if not BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set")

    dashboard_token = os.getenv("DASHBOARD_TOKEN") or secrets.token_urlsafe(24)
    webhook_secret = os.getenv("TELEGRAM_WEBHOOK_SECRET") or secrets.token_urlsafe(24)
    external_url = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_URL") or ""
    if external_url:
        os.environ["DASHBOARD_URL"] = build_dashboard_url(external_url, dashboard_token)
    os.environ["DASHBOARD_TOKEN"] = dashboard_token
    dashboard.DASHBOARD_TOKEN = dashboard_token

    bot = RevivalDetectorBot()
    web.run_app(create_web_app(bot, webhook_secret), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
