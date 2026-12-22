import os
import re
import json
import time
import random
import asyncio
import sqlite3
import logging
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord.ext import commands
from dotenv import load_dotenv
from google import genai
from google.genai import types

# ==================================================
# SZ AGENT - FULL DISCORD AI BOT
# Powered by Google Gemini
# ==================================================

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
AI_MODEL = os.getenv("AI_MODEL", "gemini-2.5-flash")
OWNER_USERNAME = os.getenv(
    "OWNER_USERNAME", "adorable_armadillo_06327"
).strip()
LOG_CHANNEL_NAME = os.getenv(
    "LOG_CHANNEL_NAME", "moderation-logs"
)

BAD_WORDS = {
    word.strip().casefold()
    for word in os.getenv("BAD_WORDS", "").split(",")
    if word.strip()
}

SPAM_MAX_MESSAGES = int(os.getenv("SPAM_MAX_MESSAGES", "6"))
SPAM_WINDOW_SECONDS = int(os.getenv("SPAM_WINDOW_SECONDS", "8"))
DEFAULT_GIVEAWAY_DURATION_MINUTES = int(
    os.getenv("DEFAULT_GIVEAWAY_DURATION_MINUTES", "60")
)
DATABASE_PATH = os.getenv("DATABASE_PATH", "sz_agent.sqlite3")

if not DISCORD_TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN.")

if not GEMINI_API_KEY:
    raise RuntimeError("Missing GEMINI_API_KEY.")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger("SZ-AGENT")

gemini = genai.Client(api_key=GEMINI_API_KEY)

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.messages = True
intents.reactions = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    help_command=None
)

# ==================================================
# DATABASE
# ==================================================

DB = sqlite3.connect(DATABASE_PATH)
DB.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
)
""")

DB.execute("""
CREATE TABLE IF NOT EXISTS giveaways (
    message_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    prize TEXT NOT NULL,
    ends_at REAL NOT NULL,
    ended INTEGER DEFAULT 0
)
""")
DB.commit()

# ==================================================
# MEMORY / STATE
# ==================================================

conversation_history = defaultdict(lambda: deque(maxlen=12))
message_times = defaultdict(deque)
pending_actions = {}
giveaway_tasks = {}

# ==================================================
# GENERAL HELPERS
# ==================================================

def is_owner(user):
    return (
        getattr(user, "name", "").casefold()
        == OWNER_USERNAME.casefold()
    )


def clean_text(value, limit=1800):
    return discord.utils.escape_mentions(
        str(value or "").strip()
    )[:limit]


def parse_duration(value, default_minutes=10):
    if not value:
        return timedelta(minutes=default_minutes)

    match = re.fullmatch(
        r"\s*(\d+)\s*(s|sec|seconds?|m|min|minutes?|h|hours?|d|days?)\s*",
        str(value),
        re.I
    )

    if not match:
        raise ValueError(
            "Hindi maintindihan ang duration. "
            "Halimbawa: 10 minutes, 2 hours, 1 day."
        )

    amount = int(match.group(1))
    unit = match.group(2).lower()

    if amount < 1:
        raise ValueError("Duration must be greater than zero.")

    if unit.startswith("s"):
        return timedelta(seconds=amount)

    if unit.startswith("h"):
        return timedelta(hours=amount)

    if unit.startswith("d"):
        return timedelta(days=amount)

    return timedelta(minutes=amount)


def get_channel(guild, hint):
    if not hint:
        return None

    mention = re.search(r"<#(\d+)>", str(hint))

    if mention:
        channel = guild.get_channel(int(mention.group(1)))
        return (
            channel
            if isinstance(channel, discord.TextChannel)
            else None
        )

    normalized = str(hint).strip().lstrip("#").casefold()

    matches = [
        channel for channel in guild.text_channels
        if channel.name.casefold() == normalized
        or channel.name.casefold().replace("-", " ") == normalized
    ]

    return matches[0] if len(matches) == 1 else None


async def reply(message, content):
    await message.reply(
        content[:1900],
        mention_author=False,
        allowed_mentions=discord.AllowedMentions.none()
    )


async def send_log(guild, content):
    channel = discord.utils.get(
        guild.text_channels,
        name=LOG_CHANNEL_NAME
    )

    if not channel:
        logger.warning("Log channel not found: %s", LOG_CHANNEL_NAME)
        return

    try:
        await channel.send(
            content[:1900],
            allowed_mentions=discord.AllowedMentions.none()
        )
    except discord.HTTPException:
        logger.exception("Could not send log.")


def bot_permission(guild, permission):
    if not guild.me:
        return False

    return bool(
        getattr(guild.me.guild_permissions, permission, False)
    )


def hierarchy_check(guild, target):
    me = guild.me

    if not me:
        return False, "Hindi ko ma-check ang bot role."

    if target.id == guild.owner_id:
        return False, "Hindi maaaring i-moderate ang server owner."

    if target.id == me.id:
        return False, "Hindi ko maaaring i-moderate ang sarili ko."

    if target.top_role >= me.top_role:
        return False, "Mas mataas o kapantay ng bot ang role ng target."

    return True, ""


def mentioned_member(message):
    for member in message.mentions:
        if bot.user and member.id != bot.user.id:
            return member

    return None


# ==================================================
# GEMINI JSON SCHEMA
# ==================================================

AI_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "kind": {
            "type": "STRING",
            "enum": ["chat", "action", "unclear"]
        },
        "action": {
            "type": "STRING",
            "enum": [
                "none",
                "kick",
                "ban",
                "timeout",
                "unmute",
                "warn",
                "warnings",
                "clean",
                "giveaway",
                "announce",
                "image_allow",
                "image_disable"
            ]
        },
        "target_id": {"type": "STRING"},
        "duration": {"type": "STRING"},
        "reason": {"type": "STRING"},
        "count": {"type": "INTEGER"},
        "channel": {"type": "STRING"},
        "title": {"type": "STRING"},
        "content": {"type": "STRING"},
        "prize": {"type": "STRING"},
        "everyone": {"type": "BOOLEAN"},
        "question": {"type": "STRING"},
        "clarification": {"type": "STRING"}
    },
    "required": [
        "kind",
        "action",
        "target_id",
        "duration",
        "reason",
        "count",
        "channel",
        "title",
        "content",
        "prize",
        "everyone",
        "question",
        "clarification"
    ]
}


async def ask_gemini(message):
    key = (
        message.guild.id if message.guild else 0,
        message.author.id
    )

    history = conversation_history[key]

    member_list = ", ".join(
        f"{member.name} (id={member.id})"
        for member in message.mentions
        if bot.user and member.id != bot.user.id
    )

    prompt = f"""
You are SZ AGENT, a helpful Discord AI assistant.

Understand Tagalog, Taglish and English.
Return only JSON matching the provided schema.

Author: {message.author.name}
Author ID: {message.author.id}
Mentioned members: {member_list or "none"}
Channel: {getattr(message.channel, "name", "DM")}

Conversation:
{list(history)}

Current message:
{message.content}

CLASSIFICATION RULES:

1. Normal questions must be kind="chat".
2. Clear supported server commands must be kind="action".
3. Missing or ambiguous details must be kind="unclear".
4. For moderation, target_id must be an ID from Mentioned members.
5. Never guess member IDs.
6. mute means timeout.
7. clean count must be between 1 and 100.
8. giveaway needs a clear prize.
9. announce needs a clear channel, title and content.
10. everyone=true ONLY if the author explicitly requests @everyone.
11. image permissions apply to current channel unless another is named.
12. Never claim that an action has already happened.
13. Do not treat a question about moderation as a command.
14. Keep announcements faithful to the user's request.
"""

    response = await gemini.aio.models.generate_content(
        model=AI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0.1,
            response_mime_type="application/json",
            response_schema=AI_SCHEMA
        )
    )

    data = json.loads(response.text or "{}")
    history.append(("user", message.content[:1000]))

    return data


async def gemini_chat(message, question):
    key = (
        message.guild.id if message.guild else 0,
        message.author.id
    )

    history = conversation_history[key]

    prompt = f"""
You are SZ AGENT, a friendly and helpful Discord AI assistant.

Answer in the same language as the user.
You understand Tagalog, Taglish and English.
Be accurate, friendly and concise.
Do not pretend to have performed server actions.

Conversation:
{list(history)}

Question:
{question}
"""

    response = await gemini.aio.models.generate_content(
        model=AI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0.6,
            max_output_tokens=900
        )
    )

    answer = (
        response.text or "Pasensya, hindi ako makasagot ngayon."
    ).strip()

    history.append(("assistant", answer[:1500]))

    return answer[:1900]


# ==================================================
# MEMBER MODERATION
# ==================================================

async def get_target(guild, target_id):
    if not str(target_id).isdigit():
        return None

    target = guild.get_member(int(target_id))

    if target:
        return target

    try:
        return await guild.fetch_member(int(target_id))
    except discord.HTTPException:
        return None


async def execute_action(message, data):
    guild = message.guild

    if not guild:
        await reply(message, "Server commands lang ang available dito.")
        return

    action = str(data.get("action", "none")).lower()
    reason = clean_text(
        data.get("reason") or "No reason provided.",
        500
    )

    target = None

    if action in {
        "kick", "ban", "timeout", "unmute", "warn", "warnings"
    }:
        target = await get_target(
            guild,
            data.get("target_id", "")
        )

        if not target:
            await reply(
                message,
                "Hindi ko mahanap ang target. I-mention ang member."
            )
            return

        allowed, explanation = hierarchy_check(guild, target)

        if not allowed:
            await reply(message, explanation)
            return

    # ---------------- KICK ----------------

    if action == "kick":
        if not bot_permission(guild, "kick_members"):
            await reply(message, "Kulang ang Kick Members permission ko.")
            return

        await target.kick(
            reason=f"By {message.author}: {reason}"
        )

        await reply(message, f"Na-kick si **{target}**.")

        await send_log(
            guild,
            f"👢 KICK | {target} | By {message.author} | {reason}"
        )
        return

    # ---------------- BAN CONFIRMATION ----------------

    if action == "ban":
        if not bot_permission(guild, "ban_members"):
            await reply(message, "Kulang ang Ban Members permission ko.")
            return

        pending_actions[(guild.id, message.author.id)] = {
            "type": "ban",
            "target_id": target.id,
            "reason": reason,
            "expires": time.time() + 60
        }

        await reply(
            message,
            f"⚠️ Kumpirmahin ang ban kay **{target}**.\n"
            "I-reply ang `CONFIRM BAN` sa loob ng 60 seconds.\n"
            "I-reply ang `CANCEL` para kanselahin."
        )
        return

    # ---------------- TIMEOUT ----------------

    if action == "timeout":
        if not bot_permission(guild, "moderate_members"):
            await reply(message, "Kulang ang Moderate Members permission ko.")
            return

        try:
            duration = parse_duration(
                data.get("duration", "10 minutes")
            )
        except ValueError as error:
            await reply(message, str(error))
            return

        if duration > timedelta(days=28):
            await reply(message, "Maximum timeout ay 28 days.")
            return

        await target.timeout(
            duration,
            reason=f"By {message.author}: {reason}"
        )

        await reply(
            message,
            f"Na-timeout si **{target}** nang {duration}."
        )

        await send_log(
            guild,
            f"🔇 TIMEOUT | {target} | {duration} | {reason}"
        )
        return

    # ---------------- UNMUTE ----------------

    if action == "unmute":
        if not bot_permission(guild, "moderate_members"):
            await reply(message, "Kulang ang Moderate Members permission ko.")
            return

        await target.timeout(
            None,
            reason=f"Timeout removed by {message.author}"
        )

        await reply(message, f"Inalis ang timeout ni **{target}**.")

        await send_log(
            guild,
            f"🔊 UNMUTE | {target} | By {message.author}"
        )
        return

    # ---------------- WARN ----------------

    if action == "warn":
        DB.execute(
            """
            INSERT INTO warnings
            (guild_id, user_id, moderator_id, reason)
            VALUES (?, ?, ?, ?)
            """,
            (
                guild.id,
                target.id,
                message.author.id,
                reason
            )
        )
        DB.commit()

        await reply(
            message,
            f"⚠️ Na-warning si **{target}**.\nDahilan: {reason}"
        )

        await send_log(
            guild,
            f"⚠️ WARNING | {target} | {reason}"
        )
        return

    # ---------------- WARNING HISTORY ----------------

    if action == "warnings":
        rows = DB.execute(
            """
            SELECT reason, created_at
            FROM warnings
            WHERE guild_id=? AND user_id=?
            ORDER BY id DESC
            LIMIT 10
            """,
            (guild.id, target.id)
        ).fetchall()

        if not rows:
            await reply(message, f"Walang warning history si {target}.")
            return

        history = "\n".join(
            f"• {created}: {reason}"
            for reason, created in rows
        )

        await reply(
            message,
            f"**Warning history ni {target}:**\n{history}"
        )
        return

    # ---------------- CLEAN ----------------

    if action == "clean":
        count = int(data.get("count") or 0)

        if not 1 <= count <= 100:
            await reply(message, "Pumili ng 1 hanggang 100 messages.")
            return

        channel = message.channel

        if not isinstance(channel, discord.TextChannel):
            await reply(message, "Text channel lang ang puwedeng linisin.")
            return

        if not channel.permissions_for(guild.me).manage_messages:
            await reply(message, "Kulang ang Manage Messages permission ko.")
            return

        deleted = await channel.purge(limit=count + 1)
        total = max(0, len(deleted) - 1)

        await channel.send(
            f"🧹 Nalinis ang {total} messages."
        )

        await send_log(
            guild,
            f"🧹 CLEAN | #{channel.name} | {total} messages | By {message.author}"
        )
        return

    # ---------------- IMAGE PERMISSIONS ----------------

    if action in {"image_allow", "image_disable"}:
        hint = data.get("channel", "")

        channel = (
            get_channel(guild, hint)
            if hint
            else message.channel
        )

        if not isinstance(channel, discord.TextChannel):
            await reply(message, "Hindi ko makita ang text channel.")
            return

        if not bot_permission(guild, "manage_channels"):
            await reply(message, "Kailangan ko ng Manage Channels permission.")
            return

        allow = action == "image_allow"

        overwrite = channel.overwrites_for(guild.default_role)
        overwrite.attach_files = allow
        overwrite.embed_links = allow

        await channel.set_permissions(
            guild.default_role,
            overwrite=overwrite,
            reason=f"Changed by {message.author} via SZ AGENT"
        )

        status = "pinayagan" if allow else "na-disable"

        await reply(
            message,
            f"📎 Image at file uploads ay {status} sa {channel.mention}."
        )

        await send_log(
            guild,
            f"📎 IMAGE PERMISSION | {channel.name} | {status}"
        )
        return

    # ---------------- GIVEAWAY ----------------

    if action == "giveaway":
        prize = clean_text(data.get("prize", ""), 200)

        if not prize:
            await reply(message, "Ano ang prize ng giveaway?")
            return

        hint = data.get("channel", "")
        channel = get_channel(guild, hint) if hint else message.channel

        if not isinstance(channel, discord.TextChannel):
            await reply(message, "Hindi ko makita ang giveaway channel.")
            return

        permissions = channel.permissions_for(guild.me)

        if not permissions.send_messages or not permissions.add_reactions:
            await reply(
                message,
                "Kailangan ko ng Send Messages at Add Reactions permission."
            )
            return

        try:
            duration = parse_duration(
                data.get("duration", ""),
                DEFAULT_GIVEAWAY_DURATION_MINUTES
            )
        except ValueError as error:
            await reply(message, str(error))
            return

        ends_at = time.time() + duration.total_seconds()

        embed = discord.Embed(
            title="🎉 GIVEAWAY!",
            description=(
                f"**Prize:** {prize}\n\n"
                "React with 🎉 to enter!\n"
                f"**Duration:** {duration}"
            ),
            color=discord.Color.gold()
        )

        giveaway_message = await channel.send(embed=embed)
        await giveaway_message.add_reaction("🎉")

        DB.execute(
            """
            INSERT OR REPLACE INTO giveaways
            (message_id, guild_id, channel_id, prize, ends_at, ended)
            VALUES (?, ?, ?, ?, ?, 0)
            """,
            (
                giveaway_message.id,
                guild.id,
                channel.id,
                prize,
                ends_at
            )
        )
        DB.commit()

        giveaway_tasks[giveaway_message.id] = asyncio.create_task(
            giveaway_timer(giveaway_message.id, ends_at)
        )

        await reply(message, "🎉 Matagumpay na nasimulan ang giveaway!")

        await send_log(
            guild,
            f"🎉 GIVEAWAY | {prize} | #{channel.name}"
        )
        return

    # ---------------- ANNOUNCEMENT ----------------

    if action == "announce":
        channel = get_channel(
            guild,
            data.get("channel", "")
        )

        if not channel:
            await reply(
                message,
                "I-mention ang announcement channel o ibigay ang eksaktong pangalan."
            )
            return

        title = clean_text(data.get("title", ""), 200)
        content = clean_text(data.get("content", ""), 1800)

        if not title or not content:
            await reply(
                message,
                "Kailangan ang announcement title at message."
            )
            return

        if not channel.permissions_for(guild.me).send_messages:
            await reply(message, "Wala akong Send Messages permission.")
            return

        pending_actions[(guild.id, message.author.id)] = {
            "type": "announce",
            "channel_id": channel.id,
            "title": title,
            "content": content,
            "everyone": bool(data.get("everyone", False)),
            "expires": time.time() + 60
        }

        await reply(
            message,
            f"📢 **Announcement preview**\n"
            f"Channel: {channel.mention}\n"
            f"Title: {title}\n"
            f"Message: {content}\n\n"
            "I-reply ang `CONFIRM ANNOUNCE` para ipadala "
            "o `CANCEL` para kanselahin."
        )
        return


# ==================================================
# GIVEAWAY SYSTEM
# ==================================================

async def finish_giveaway(message_id):
    row = DB.execute(
        """
        SELECT guild_id, channel_id, prize
        FROM giveaways
        WHERE message_id=? AND ended=0
        """,
        (message_id,)
    ).fetchone()

    if not row:
        return

    guild_id, channel_id, prize = row

    guild = bot.get_guild(guild_id)

    if not guild:
        return

    channel = guild.get_channel(channel_id)

    if not channel:
        return

    try:
        giveaway_message = await channel.fetch_message(message_id)

        reaction = discord.utils.get(
            giveaway_message.reactions,
            emoji="🎉"
        )

        participants = []

        if reaction:
            async for user in reaction.users():
                if not user.bot:
                    participants.append(user)

        if participants:
            winner = random.choice(participants)

            await channel.send(
                f"🎉 Congratulations {winner.mention}! "
                f"You won **{prize}**!"
            )
        else:
            await channel.send(
                f"Giveaway ended for **{prize}**. "
                "Walang participants."
            )

    except discord.HTTPException:
        logger.exception("Could not finish giveaway.")

    DB.execute(
        "UPDATE giveaways SET ended=1 WHERE message_id=?",
        (message_id,)
    )
    DB.commit()


async def giveaway_timer(message_id, ends_at):
    await asyncio.sleep(max(0, ends_at - time.time()))
    await finish_giveaway(message_id)


# ==================================================
# DISCORD EVENTS
# ==================================================

@bot.event
async def on_ready():
    logger.info("SZ AGENT is online as %s", bot.user)

    rows = DB.execute(
        "SELECT message_id, ends_at FROM giveaways WHERE ended=0"
    ).fetchall()

    for message_id, ends_at in rows:
        if message_id not in giveaway_tasks:
            giveaway_tasks[message_id] = asyncio.create_task(
                giveaway_timer(message_id, ends_at)
            )


@bot.event
async def on_message(message):
    if message.author.bot:
        return

    await bot.process_commands(message)

    if not message.guild:
        return

    guild = message.guild
    owner = is_owner(message.author)

    # ----------------------------------------------
    # CONFIRMATION HANDLER
    # ----------------------------------------------

    key = (guild.id, message.author.id)
    pending = pending_actions.get(key)

    if pending:
        if time.time() > pending["expires"]:
            pending_actions.pop(key, None)

        elif message.content.strip().upper() == "CANCEL":
            pending_actions.pop(key, None)
            await reply(message, "Kinansela ang pending action.")
            return

        elif message.content.strip().upper() == "CONFIRM BAN":
            if pending["type"] != "ban":
                await reply(message, "Walang pending ban.")
                return

            pending_actions.pop(key, None)

            if not owner:
                await reply(message, "Owner lang ang puwedeng mag-confirm.")
                return

            target = await get_target(guild, pending["target_id"])

            if not target:
                await reply(message, "Hindi ko mahanap ang target.")
                return

            allowed, explanation = hierarchy_check(guild, target)

            if not allowed:
                await reply(message, explanation)
                return

            if not bot_permission(guild, "ban_members"):
                await reply(message, "Kulang ang Ban Members permission.")
                return

            await target.ban(reason=pending["reason"])

            await reply(message, f"Na-ban si **{target}**.")

            await send_log(
                guild,
                f"🔨 BAN | {target} | By {message.author}"
            )
            return

        elif message.content.strip().upper() == "CONFIRM ANNOUNCE":
            if pending["type"] != "announce":
                await reply(message, "Walang pending announcement.")
                return

            pending_actions.pop(key, None)

            if not owner:
                await reply(message, "Owner lang ang puwedeng mag-confirm.")
                return

            channel = guild.get_channel(pending["channel_id"])

            if not isinstance(channel, discord.TextChannel):
                await reply(message, "Hindi ko makita ang announcement channel.")
                return

            permissions = channel.permissions_for(guild.me)

            if not permissions.send_messages or not permissions.embed_links:
                await reply(
                    message,
                    "Kailangan ko ng Send Messages at Embed Links permission."
                )
                return

            embed = discord.Embed(
                title=pending["title"],
                description=pending["content"],
                color=discord.Color.blue()
            )

            everyone = pending["everyone"]

            await channel.send(
                content="@everyone" if everyone else None,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(
                    everyone=everyone
                )
            )

            await reply(
                message,
                f"Naipadala na ang announcement sa {channel.mention}."
            )

            await send_log(
                guild,
                f"📢 ANNOUNCEMENT | {pending['title']} | #{channel.name}"
            )
            return

    # ----------------------------------------------
    # BAD WORD FILTER
    # ----------------------------------------------

    if BAD_WORDS and not owner:
        words = re.findall(
            r"\b\w+\b",
            message.content.casefold()
        )

        if any(word in BAD_WORDS for word in words):
            try:
                await message.delete()
            except discord.HTTPException:
                pass

            await reply(
                message,
                "⚠️ Pakiusap, iwasan ang masasamang salita."
            )

            await send_log(
                guild,
                f"🚫 BAD WORD FILTER | {message.author} | #{message.channel}"
            )
            return

    # ----------------------------------------------
    # LINK FILTER
    # ----------------------------------------------

    link_pattern = re.compile(
        r"(https?://|www\.|discord\.gg/|discord\.com/invite/|"
        r"\b[a-z0-9-]+\.(com|net|org|gg|io|xyz|ph)\b)",
        re.I
    )

    if link_pattern.search(message.content) and not owner:
        try:
            await message.delete()
        except discord.HTTPException:
            pass

        await reply(
            message,
            "🚫 Hindi pinapayagan ang links sa server."
        )

        await send_log(
            guild,
            f"🔗 LINK BLOCKED | {message.author} | #{message.channel}"
        )
        return

    # ----------------------------------------------
    # ANTI-SPAM
    # ----------------------------------------------

    spam_key = (guild.id, message.author.id)
    now = time.time()

    times = message_times[spam_key]
    times.append(now)

    while times and now - times[0] > SPAM_WINDOW_SECONDS:
        times.popleft()

    if len(times) > SPAM_MAX_MESSAGES and not owner:
        try:
            await message.delete()
        except discord.HTTPException:
            pass

        await reply(
            message,
            "⚠️ Huwag mag-spam ng messages."
        )

        await send_log(
            guild,
            f"⚠️ ANTI-SPAM | {message.author} | #{message.channel}"
        )
        return

    # ----------------------------------------------
    # BOT MENTION OR REPLY
    # ----------------------------------------------

    mentioned = bot.user in message.mentions if bot.user else False
    replied_to_bot = False

    if message.reference and message.reference.message_id:
        try:
            original = await message.channel.fetch_message(
                message.reference.message_id
            )
            replied_to_bot = (
                bot.user is not None
                and original.author.id == bot.user.id
            )
        except discord.HTTPException:
            pass

    if not mentioned and not replied_to_bot:
        return

    content = message.content

    if bot.user:
        content = content.replace(
            f"<@{bot.user.id}>", ""
        ).replace(
            f"<@!{bot.user.id}>", ""
        ).strip()

    # Create a lightweight proxy so Gemini receives cleaned text.
    original_content = message.content
    message.content = content

    try:
        data = await ask_gemini(message)

        kind = data.get("kind", "chat")
        action = data.get("action", "none")

        if kind == "unclear":
            await reply(
                message,
                data.get("clarification")
                or "Paki-linaw ang request mo."
            )
            return

        if kind == "action" and action != "none":
            if not owner:
                await reply(
                    message,
                    "Owner lang ang puwedeng gumamit ng server moderation commands."
                )
                return

            await execute_action(message, data)
            return

        question = data.get("question") or content
        answer = await gemini_chat(message, question)

        await reply(message, answer)

    except Exception:
        logger.exception("AI request failed")

        await reply(
            message,
            "May error akong na-encounter. Subukan ulit mamaya."
        )

    finally:
        message.content = original_content


# ==================================================
# BASIC PREFIX COMMANDS
# ==================================================

@bot.command(name="ping")
async def ping(ctx):
    await ctx.reply(
        f"🏓 Pong! `{round(bot.latency * 1000)}ms`"
    )


@bot.command(name="help")
async def help_command(ctx):
    embed = discord.Embed(
        title="SZ AGENT HELP",
        description=(
            "I-mention ang bot para kausapin ito.\n\n"
            "**AI Chat:**\n"
            "• @SZ AGENT Hello!\n"
            "• @SZ AGENT Ano ang Python?\n\n"
            "**Moderation:**\n"
            "• @SZ AGENT Kick @member\n"
            "• @SZ AGENT Ban @member\n"
            "• @SZ AGENT Timeout @member for 10 minutes\n"
            "• @SZ AGENT Unmute @member\n"
            "• @SZ AGENT Warn @member\n"
            "• @SZ AGENT Show warnings of @member\n"
            "• @SZ AGENT Clean 10 messages\n\n"
            "**Server Features:**\n"
            "• @SZ AGENT Start giveaway, prize is ...\n"
            "• @SZ AGENT Announce in #general ...\n"
            "• @SZ AGENT Disable images in this channel\n"
            "• @SZ AGENT Allow images in this channel\n\n"
            "**Other:**\n"
            "• !ping\n"
            "• !help"
        ),
        color=discord.Color.blurple()
    )

    await ctx.reply(embed=embed)


# ==================================================
# ERROR HANDLER
# ==================================================

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return

    logger.error("Command error: %s", error)

    await ctx.reply(
        "May error sa command. Subukan ulit.",
        mention_author=False
    )


# ==================================================
# START
# ==================================================

bot.run(DISCORD_TOKEN)
