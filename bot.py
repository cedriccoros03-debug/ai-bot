import os
import re
import io
import json
import time
import sqlite3
import asyncio
import base64
import zipfile
import logging
from datetime import timedelta
from collections import defaultdict, deque

import discord
from discord.ext import commands
from dotenv import load_dotenv

from openai import OpenAI
from anthropic import Anthropic
from google import genai
from google.genai import types

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("sz-ai-admin")

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
OWNER_USER_ID = int(os.getenv("OWNER_USER_ID", "0") or 0)

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-6")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-latest")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

ALLOWED_LINK_DOMAINS = {
    x.strip().lower()
    for x in os.getenv("ALLOWED_LINK_DOMAINS", "").split(",")
    if x.strip()
}

LOG_CHANNEL_NAME = os.getenv(
    "LOG_CHANNEL_NAME", "moderation-logs"
)

DATABASE = os.getenv("DATABASE_PATH", "sz_agent.sqlite3")
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_HISTORY_MESSAGES = 12
USER_COOLDOWN_SECONDS = 8
MAX_WEBSITE_FILES = 20

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    help_command=None
)

openai_client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None
claude_client = Anthropic(api_key=ANTHROPIC_API_KEY) if ANTHROPIC_API_KEY else None
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

history = defaultdict(lambda: deque(maxlen=MAX_HISTORY_MESSAGES))
last_request = {}
db_lock = asyncio.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_warnings_member
ON warnings(guild_id, user_id);
"""

def db_connect():
    con = sqlite3.connect(DATABASE)
    con.executescript(SCHEMA)
    return con


db_connect().close()


def is_owner(user):
    return OWNER_USER_ID != 0 and user.id == OWNER_USER_ID


def is_link_allowed(url):
    domain_match = re.search(
        r"https?://([^/\s:?#]+)",
        url,
        re.I
    )

    if not domain_match:
        return False

    domain = domain_match.group(1).lower().removeprefix("www.")

    return any(
        domain == d or domain.endswith("." + d)
        for d in ALLOWED_LINK_DOMAINS
    )


URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s<>()]+",
    re.I
)

INVITE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?"
    r"(?:discord\.gg|discord\.com/invite|discordapp\.com/invite)/"
    r"[A-Za-z0-9-]+",
    re.I
)

BAD_WORDS = {
    w.strip().lower()
    for w in os.getenv("BAD_WORDS", "").split(",")
    if w.strip()
}


async def log_public(guild, message):
    channel = discord.utils.get(
        guild.text_channels,
        name=LOG_CHANNEL_NAME
    )

    if channel:
        try:
            await channel.send(
                message,
                allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            log.exception("Could not write moderation log")


async def warning_count(guild_id, user_id):
    async with db_lock:
        with db_connect() as con:
            row = con.execute(
                """
                SELECT COUNT(*)
                FROM warnings
                WHERE guild_id=? AND user_id=?
                """,
                (guild_id, user_id)
            ).fetchone()

            return int(row[0])


async def add_warning(guild, member, moderator, reason):
    async with db_lock:
        with db_connect() as con:
            con.execute(
                """
                INSERT INTO warnings
                (guild_id, user_id, moderator_id, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    guild.id,
                    member.id,
                    moderator.id,
                    reason[:800],
                    int(time.time())
                )
            )

            count = con.execute(
                """
                SELECT COUNT(*)
                FROM warnings
                WHERE guild_id=? AND user_id=?
                """,
                (guild.id, member.id)
            ).fetchone()[0]

    await log_public(
        guild,
        f"⚠️ **Warning {count}/4** | {member.mention} "
        f"| Reason: {discord.utils.escape_markdown(reason[:700])}"
    )

    if count == 4:
        me = guild.me

        if (
            member.id == guild.owner_id
            or member == me
            or not me.guild_permissions.moderate_members
        ):
            await log_public(
                guild,
                f"⚠️ {member.mention} reached 4 warnings, "
                "but timeout is unavailable."
            )

        elif member.top_role >= me.top_role:
            await log_public(
                guild,
                f"⚠️ Cannot timeout {member.mention}: "
                "role hierarchy restriction."
            )

        else:
            try:
                await member.timeout(
                    timedelta(hours=24),
                    reason="Automatic timeout: reached 4 warnings"
                )

                await log_public(
                    guild,
                    f"🔇 {member.mention} received an automatic "
                    "**24-hour timeout** after reaching 4 warnings."
                )

            except discord.Forbidden:
                await log_public(
                    guild,
                    f"⚠️ Could not timeout {member.mention}. "
                    "Check bot permissions."
                )

    return count


def provider_order(prompt, has_image=False):
    p = prompt.lower()

    if has_image:
        return ["gemini", "openai", "claude"]

    if any(x in p for x in (
        "code", "python", "javascript",
        "html", "css", "debug", "website", "program"
    )):
        return ["claude", "openai", "gemini"]

    return ["openai", "claude", "gemini"]


def make_image_data_url(image_bytes, content_type):
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{content_type};base64,{encoded}"


def call_openai(
    prompt,
    image_bytes=None,
    content_type="image/png",
    system=None
):
    if not openai_client:
        raise RuntimeError("OPENAI_API_KEY is not configured")

    content = [{"type": "text", "text": prompt}]

    if image_bytes:
        content.append({
            "type": "image_url",
            "image_url": {
                "url": make_image_data_url(
                    image_bytes,
                    content_type
                )
            }
        })

    result = openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {
                "role": "system",
                "content": system or "You are SZ AI. Be helpful and accurate."
            },
            {
                "role": "user",
                "content": content
            }
        ],
        max_tokens=5000
    )

    return result.choices[0].message.content or ""


def call_claude(
    prompt,
    image_bytes=None,
    content_type="image/png",
    system=None
):
    if not claude_client:
        raise RuntimeError("ANTHROPIC_API_KEY is not configured")

    content = [{"type": "text", "text": prompt}]

    if image_bytes:
        media_type = (
            content_type
            if content_type in (
                "image/jpeg", "image/png",
                "image/gif", "image/webp"
            )
            else "image/png"
        )

        content.insert(0, {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": base64.b64encode(
                    image_bytes
                ).decode("ascii")
            }
        })

    result = claude_client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=5000,
        system=system or "You are SZ AI. Be helpful and accurate.",
        messages=[
            {
                "role": "user",
                "content": content
            }
        ]
    )

    return "".join(
        block.text
        for block in result.content
        if getattr(block, "type", "") == "text"
    )
