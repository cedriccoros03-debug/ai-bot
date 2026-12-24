
import os
import re
import json
import time
import sqlite3
import asyncio
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord.ext import commands
from discord import app_commands
from google import genai

# =====================================
# CONFIG
# =====================================

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
OWNER_ID = int(os.getenv("OWNER_USER_ID", "0"))
DATABASE_PATH = os.getenv("DATABASE_PATH", "sz_admin.sqlite3")
LOG_CHANNEL_NAME = os.getenv("LOG_CHANNEL_NAME", "moderation-logs")
GEMINI_MODEL = os.getenv(
    "GEMINI_MODEL", "gemini-3.5-flash-lite"
)

BAD_WORDS = [
    x.strip().lower()
    for x in os.getenv("BAD_WORDS", "").split(",")
    if x.strip()
]

ALLOWED_LINK_DOMAINS = [
    x.strip().lower()
    for x in os.getenv("ALLOWED_LINK_DOMAINS", "").split(",")
    if x.strip()
]

if not TOKEN or not OWNER_ID:
    raise RuntimeError("Missing DISCORD_TOKEN or OWNER_USER_ID")

if not GEMINI_KEY:
    raise RuntimeError("Missing GEMINI_API_KEY")

ai = genai.Client(api_key=GEMINI_KEY)

# =====================================
# DATABASE
# =====================================

db = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
db.execute("PRAGMA journal_mode=WAL")

db.executescript("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS authorized_users (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    added_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS picture_users (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    added_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS ai_users (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    added_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);
""")
db.commit()

# =====================================
# BOT SETUP
# =====================================

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.messages = True
intents.message_content = True
intents.moderation = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    help_command=None
)

# =====================================
# ACCESS SYSTEM
# =====================================

def is_owner(user):
    return user.id == OWNER_ID


def is_authorized(guild_id, user_id):
    if user_id == OWNER_ID:
        return True

    return db.execute(
        "SELECT 1 FROM authorized_users WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone() is not None


def is_ai_allowed(guild_id, user_id):
    if user_id == OWNER_ID:
        return True

    return db.execute(
        "SELECT 1 FROM ai_users WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone() is not None


def picture_allowed(guild_id, user_id):
    if user_id == OWNER_ID:
        return True

    return db.execute(
        "SELECT 1 FROM picture_users WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone() is not None


async def owner_only(interaction):
    if not is_owner(interaction.user):
        await interaction.response.send_message(
            "❌ Only the bot owner can use this command.",
            ephemeral=True
        )
        return False
    return True


async def admin_access(interaction):
    if not interaction.guild:
        await interaction.response.send_message(
            "This command only works inside a server.",
            ephemeral=True
        )
        return False

    if not is_authorized(interaction.guild.id, interaction.user.id):
        await interaction.response.send_message(
            "❌ You are not authorized.",
            ephemeral=True
        )
        return False

    return True


async def public_reply(interaction, content):
    if interaction.response.is_done():
        await interaction.followup.send(content)
    else:
        await interaction.response.send_message(content)


# =====================================
# LOGGING
# =====================================

async def log_action(guild, content):
    if not guild:
        return

    channel = discord.utils.get(
        guild.text_channels,
        name=LOG_CHANNEL_NAME
    )

    if channel:
        try:
            await channel.send(content)
        except discord.HTTPException:
            pass


# =====================================
# WARNINGS
# =====================================

def get_warning_count(guild_id, user_id):
    return db.execute(
        "SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()[0]


def clear_warnings(guild_id, user_id):
    db.execute(
        "DELETE FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    )
    db.commit()


async def apply_warning(guild, member, moderator, reason):
    db.execute(
        """
        INSERT INTO warnings
        (guild_id, user_id, moderator_id, reason, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            guild.id,
            member.id,
            moderator.id,
            reason,
            discord.utils.utcnow().isoformat()
        )
    )
    db.commit()

    count = get_warning_count(guild.id, member.id)

    result = (
        f"⚠️ {member.mention} received a warning.\n"
        f"Reason: {reason}\n"
        f"Warnings: **{count}/4**"
    )

    if count >= 4:
        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached four warnings"
            )
            result += "\n🔇 Automatic timeout: **24 hours**"
        except discord.Forbidden:
            result += "\n❌ Could not timeout member. Check permissions."
        except discord.HTTPException:
            result += "\n❌ Timeout failed."

    await log_action(
        guild,
        f"⚠️ **WARNING**\n"
        f"Member: {member.mention}\n"
        f"Moderator: {moderator.mention}\n"
        f"Reason: {reason}\n"
        f"Total: {count}/4"
    )

    return result


def can_moderate(guild, member):
    if member.id in (OWNER_ID, guild.owner_id):
        return False

    if guild.me and member.top_role >= guild.me.top_role:
        return False

    return True


# =====================================
# AUTOMOD
# =====================================

spam_tracker = defaultdict(deque)
spam_warning_time = {}

SPAM_LIMIT = 3
SPAM_SECONDS = 8


def is_discord_invite(text):
    return bool(re.search(
        r"(discord\.gg/|discord\.com/invite/|discordapp\.com/invite/)",
        text,
        re.IGNORECASE
    ))


def is_blocked_link(text):
    urls = re.findall(
        r"(?:https?://|www\.)[^\s<>]+",
        text,
        re.IGNORECASE
    )

    for url in urls:
        if is_discord_invite(url):
            return True

        if not ALLOWED_LINK_DOMAINS:
            return True

        match = re.search(
            r"(?:https?://|www\.)([^/:?#]+)",
            url,
            re.IGNORECASE
        )

        if match:
            domain = match.group(1).lower()
            allowed = any(
                domain == item or domain.endswith("." + item)
                for item in ALLOWED_LINK_DOMAINS
            )
            if not allowed:
                return True

    bare_domains = re.findall(
        r"(?<![@\w])(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/[^\s]*)?",
        text,
        re.IGNORECASE
    )

    for url in bare_domains:
        domain = url.split("/")[0].lower()

        if not any(
            domain == item or domain.endswith("." + item)
            for item in ALLOWED_LINK_DOMAINS
        ):
            return True

    return False


def has_bad_word(text):
    lowered = text.lower()

    return any(
        re.search(
            r"(?<!\w)" + re.escape(word) + r"(?!\w)",
            lowered
        )
        for word in BAD_WORDS
    )


async def moderate_message(message):
    if not message.guild or message.author.bot:
        return

    if message.attachments and not picture_allowed(
        message.guild.id, message.author.id
    ):
        try:
            await message.delete()
            await message.channel.send(
                f"🚫 {message.author.mention}, attachments are not allowed.",
                delete_after=6
            )
            await log_action(
                message.guild,
                f"🖼️ Unauthorized attachment removed from {message.author}."
            )
        except discord.HTTPException:
            pass
        return

    if is_blocked_link(message.content):
        try:
            await message.delete()
            await message.channel.send(
                f"🚫 {message.author.mention}, links and invites are not allowed.",
                delete_after=6
            )
            await log_action(
                message.guild,
                f"🔗 Blocked link removed from {message.author}."
            )
        except discord.HTTPException:
            pass
        return

    if getattr(message, "message_snapshots", None):
        try:
            await message.delete()
            await message.channel.send(
                f"🚫 {message.author.mention}, forwarded messages are not allowed.",
                delete_after=6
            )
            await log_action(
                message.guild,
                f"↪️ Forwarded message removed from {message.author}."
            )
        except discord.HTTPException:
            pass
        return

    if has_bad_word(message.content):
        try:
            await message.delete()
            await message.channel.send(
                f"⚠️ {message.author.mention}, please follow the rules.",
                delete_after=6
            )
            await log_action(
                message.guild,
                f"🚫 Prohibited language removed from {message.author}."
            )
        except discord.HTTPException:
            pass
        return

    key = (message.guild.id, message.author.id)
    now = time.monotonic()
    queue = spam_tracker[key]
    queue.append((now, message))

    while queue and now - queue[0][0] > SPAM_SECONDS:
        queue.popleft()

    if len(queue) >= SPAM_LIMIT:
        spam_messages = list(queue)
        queue.clear()

        for _, spam_message in spam_messages:
            try:
                await spam_message.delete()
            except discord.HTTPException:
                pass

        previous = spam_warning_time.get(key, 0)

        if now - previous >= 10:
            spam_warning_time[key] = now

            result = await apply_warning(
                message.guild,
                message.author,
                bot.user,
                "Automatic warning: message spam"
            )

            try:
                await message.channel.send(
                    f"🚨 {message.author.mention}, spam detected.\n{result}",
                    delete_after=12
                )
            except discord.HTTPException:
                pass


# =====================================
# GEMINI AI
# =====================================

async def ask_gemini(prompt):
    try:
        response = await asyncio.to_thread(
            ai.models.generate_content,
            model=GEMINI_MODEL,
            contents=prompt
        )

        answer = getattr(response, "text", None)

        if not answer:
            return "The AI returned an empty response. Please try again."

        return answer[:6000]

    except Exception as error:
        print("GEMINI ERROR:", repr(error))
        return "May problema sa AI service ngayon. Subukan ulit mamaya."


async def understand_command(message, content):
    mentions = [
        {
            "id": str(member.id),
            "name": str(member),
            "bot": member.bot
        }
        for member in message.mentions
        if not bot.user or member.id != bot.user.id
    ]

    channels = [
        {
            "id": str(channel.id),
            "name": channel.name
        }
        for channel in message.channel_mentions
    ]

    prompt = f"""
You are a Discord command classifier.

Return ONLY valid JSON.

Allowed actions:
chat, delete, lock, unlock, warn, kick, ban,
timeout, untimeout, secondchance, authorize,
unauthorize, ai_allow, ai_deny, announce,
allowpicture, denypicture

Understand English, Tagalog and Filipino.

Never invent member IDs.
Only use supplied member IDs.
Never invent channel IDs.

JSON:
{{
 "action": "chat",
 "target_id": null,
 "channel_id": null,
 "amount": 5,
 "minutes": 60,
 "reason": "Requested by moderator",
 "announcement": ""
}}

Members: {json.dumps(mentions)}
Channels: {json.dumps(channels)}
Request: {content}
"""

    try:
        response = await asyncio.to_thread(
            ai.models.generate_content,
            model=GEMINI_MODEL,
            contents=prompt
        )

        raw = (response.text or "").strip()
        raw = re.sub(r"^```(?:json)?", "", raw).strip()
        raw = re.sub(r"```$", "", raw).strip()

        data = json.loads(raw)

        if isinstance(data, dict):
            return data

    except Exception as error:
        print("COMMAND UNDERSTANDING ERROR:", repr(error))

    return {"action": "chat"}


# =====================================
# BASIC COMMAND DETECTION
# =====================================

def detect_simple_command(content):
    text = re.sub(r"<@!?\d+>", "", content).strip().lower()

    if re.search(r"\b(second chance|secondchance)\b", text):
        return "secondchance"

    if re.search(r"\b(unauthorize|remove authorization|revoke access)\b", text):
        return "unauthorize"

    if re.search(r"\b(authorize|authorize member)\b", text):
        return "authorize"

    if re.search(r"\b(ai deny|remove ai access)\b", text):
        return "ai_deny"

    if re.search(r"\b(ai allow|allow ai)\b", text):
        return "ai_allow"

    if re.search(r"\b(allow picture|allowpicture)\b", text):
        return "allowpicture"

    if re.search(r"\b(deny picture|denypicture)\b", text):
        return "denypicture"

    if re.search(r"\b(untimeout|unmute|remove timeout)\b", text):
        return "untimeout"

    if re.search(r"\b(timeout|mute)\b", text):
        return "timeout"

    if re.search(r"\b(warn|warning)\b", text):
        return "warn"

    if re.search(r"\b(kick|remove member)\b", text):
        return "kick"

    if re.search(r"\b(ban)\b", text):
        return "ban"

    if re.search(r"\b(delete|clear|purge|burahin)\b", text):
        return "delete"

    if re.search(r"\b(lock|close channel)\b", text):
        return "lock"

    if re.search(r"\b(unlock|open channel)\b", text):
        return "unlock"

    if re.search(r"\b(announce|announcement)\b", text):
        return "announce"

    return None


# =====================================
# EXECUTE NATURAL COMMAND
# =====================================

async def execute_natural_command(message, data):
    guild = message.guild
    action = str(data.get("action", "chat")).lower()

    allowed_actions = {
        "delete", "lock", "unlock", "warn", "kick", "ban",
        "timeout", "untimeout", "secondchance", "authorize",
        "unauthorize", "ai_allow", "ai_deny", "announce",
        "allowpicture", "denypicture"
    }

    if action not in allowed_actions:
        return False

    if not is_authorized(guild.id, message.author.id):
        await message.reply(
            "❌ You are not authorized.",
            mention_author=False
        )
        return True

    owner_actions = {
        "secondchance", "authorize", "unauthorize",
        "ai_allow", "ai_deny", "allowpicture", "denypicture"
    }

    if action in owner_actions and not is_owner(message.author):
        await message.reply(
            "❌ Owner permission required.",
            mention_author=False
        )
        return True

    # IMPORTANT FIX:
    # Use the real Discord mention, not Gemini's guessed ID.
    member = next(
        (
            m for m in message.mentions
            if not bot.user or m.id != bot.user.id
        ),
        None
    )

    # Resolve raw mention as a fallback.
    if member is None:
        raw_mentions = re.findall(
            r"<@!?(\d+)>",
            message.content
        )

        for raw_id in raw_mentions:
            try:
                member_id = int(raw_id)

                if bot.user and member_id == bot.user.id:
                    continue

                member = guild.get_member(member_id)

                if member is None:
                    member = await guild.fetch_member(member_id)

                if member:
                    break

            except (
                ValueError,
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException
            ):
                member = None

    # Never trust a target ID invented by AI.
    channel = message.channel

    channel = (
        message.channel_mentions[0]
        if message.channel_mentions
        else channel
    )

    if action == "delete":
        try:
            amount = int(data.get("amount", 5))
            amount = max(1, min(amount, 100))

            if not channel.permissions_for(guild.me).manage_messages:
                await message.reply("❌ I need Manage Messages permission.")
                return True

            deleted = await channel.purge(
                limit=amount,
                check=lambda m: m.id != message.id
            )

            await message.channel.send(
                f"🗑️ Deleted **{len(deleted)}** messages."
            )
            await log_action(
                guild,
                f"🗑️ {message.author} deleted messages in #{channel.name}."
            )

        except discord.Forbidden:
            await message.reply("❌ Missing Manage Messages permission.")
        except discord.HTTPException:
            await message.reply("❌ Could not delete messages.")

        return True

    if action in ("lock", "unlock"):
        try:
            if not channel.permissions_for(guild.me).manage_channels:
                await message.reply("❌ I need Manage Channels permission.")
                return True

            overwrite = channel.overwrites_for(guild.default_role)
            overwrite.send_messages = (
                False if action == "lock" else None
            )

            await channel.set_permissions(
                guild.default_role,
                overwrite=overwrite
            )

            await message.channel.send(
                f"{'🔒 Locked' if action == 'lock' else '🔓 Unlocked'} "
                f"{channel.mention}."
            )
            await log_action(guild, f"{action.upper()}: {channel.name}")

        except discord.Forbidden:
            await message.reply("❌ Missing Manage Channels permission.")
        except discord.HTTPException:
            await message.reply("❌ Channel update failed.")

        return True

    if action == "announce":
        announcement = str(data.get("announcement", "")).strip()

        if not announcement:
            await message.reply(
                "❌ Include the announcement after your request."
            )
            return True

        try:
            if not channel.permissions_for(guild.me).send_messages:
                await message.reply("❌ I cannot send messages there.")
                return True

            await channel.send(
                f"📢 **ANNOUNCEMENT**\n{announcement[:1800]}"
            )
            await message.channel.send("✅ Announcement sent.")
            await log_action(
                guild,
                f"📢 Announcement sent to #{channel.name}."
            )

        except discord.Forbidden:
            await message.reply("❌ Missing Send Messages permission.")

        return True

    member_actions = {
        "warn", "kick", "ban", "timeout", "untimeout",
        "secondchance", "authorize", "unauthorize",
        "ai_allow", "ai_deny", "allowpicture", "denypicture"
    }

    if action in member_actions and member is None:
        await message.reply(
            "❌ Please mention the member using an actual Discord mention."
        )
        return True

    if action in {"warn", "kick", "ban", "timeout", "untimeout"}:
        if not can_moderate(guild, member):
            await message.reply("❌ Cannot moderate this member.")
            return True

    try:
        if action == "warn":
            reason = str(
                data.get("reason", "Warning from Assistant Admin")
            )

            result = await apply_warning(
                guild, member, message.author, reason
            )
            await message.channel.send(result)
            return True

        if action == "kick":
            await member.kick(
                reason=f"Assistant Admin by {message.author}"
            )
            await message.channel.send(
                f"👢 {member} has been kicked."
            )
            await log_action(guild, f"KICK: {member}")
            return True

        if action == "ban":
            await member.ban(
                reason=f"Assistant Admin by {message.author}"
            )
            await message.channel.send(
                f"🔨 {member} has been banned."
            )
            await log_action(guild, f"BAN: {member}")
            return True

        if action == "timeout":
            minutes = int(data.get("minutes", 60))
            minutes = max(1, min(minutes, 40320))

            await member.timeout(
                timedelta(minutes=minutes),
                reason=f"Assistant Admin by {message.author}"
            )
            await message.channel.send(
                f"🔇 {member.mention} timed out for {minutes} minutes."
            )
            return True

        if action == "untimeout":
            await member.timeout(
                None,
                reason="Timeout removed by moderator"
            )
            await message.channel.send(
                f"🔊 Timeout removed for {member.mention}."
            )
            return True

        if action == "secondchance":
            clear_warnings(guild.id, member.id)

            try:
                await member.timeout(None, reason="Second chance")
            except discord.HTTPException:
                pass

            await message.channel.send(
                f"💜 {member.mention} received a second chance. "
                "Warnings cleared."
            )
            return True

        if action in ("authorize", "unauthorize"):
            if action == "authorize":
                db.execute(
                    """
                    INSERT OR REPLACE INTO authorized_users
                    (guild_id, user_id, added_by, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        guild.id,
                        member.id,
                        message.author.id,
                        discord.utils.utcnow().isoformat()
                    )
                )
                result = f"✅ {member.mention} is now authorized."
            else:
                db.execute(
                    "DELETE FROM authorized_users WHERE guild_id=? AND user_id=?",
                    (guild.id, member.id)
                )
                result = f"✅ {member.mention} is no longer authorized."

            db.commit()
            await message.channel.send(result)
            return True

        if action in ("ai_allow", "ai_deny"):
            if action == "ai_allow":
                db.execute(
                    """
                    INSERT OR REPLACE INTO ai_users
                    (guild_id, user_id, added_by, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        guild.id,
                        member.id,
                        message.author.id,
                        discord.utils.utcnow().isoformat()
                    )
                )
                result = f"✅ {member.mention} can now use AI."
            else:
                db.execute(
                    "DELETE FROM ai_users WHERE guild_id=? AND user_id=?",
                    (guild.id, member.id)
                )
                result = f"✅ AI access removed from {member.mention}."

            db.commit()
            await message.channel.send(result)
            return True

        if action in ("allowpicture", "denypicture"):
            if action == "allowpicture":
                db.execute(
                    """
                    INSERT OR REPLACE INTO picture_users
                    (guild_id, user_id, added_by, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        guild.id,
                        member.id,
                        message.author.id,
                        discord.utils.utcnow().isoformat()
                    )
                )
                result = f"✅ {member.mention} can send attachments."
            else:
                db.execute(
                    "DELETE FROM picture_users WHERE guild_id=? AND user_id=?",
                    (guild.id, member.id)
                )
                result = f"✅ Attachment access removed from {member.mention}."

            db.commit()
            await message.channel.send(result)
            return True

    except discord.Forbidden:
        await message.reply(
            "❌ Discord denied the action. Check bot permissions and role position."
        )
    except discord.HTTPException as error:
        print("DISCORD ACTION ERROR:", repr(error))
        await message.reply("❌ Discord action failed.")
    except (ValueError, TypeError):
        await message.reply("❌ Invalid command value.")

    return True


# =====================================
# NATURAL LANGUAGE ADMIN
# =====================================

async def natural_command(message):
    if not message.guild or not bot.user:
        return False

    if bot.user not in message.mentions:
        return False

    if not is_authorized(message.guild.id, message.author.id):
        return False

    content = re.sub(
        r"<@!?" + str(bot.user.id) + r">",
        "",
        message.content
    ).strip()

    if not content:
        return False

    # Fast deterministic detection for common commands.
    simple_action = detect_simple_command(content)

    if simple_action:
        data = {
            "action": simple_action,
            "amount": 5,
            "minutes": 60,
            "reason": "Requested by moderator",
            "announcement": ""
        }

        amount_match = re.search(r"\b(\d{1,3})\b", content)
        if amount_match:
            number = int(amount_match.group(1))

            if simple_action == "delete":
                data["amount"] = number

            if simple_action == "timeout":
                data["minutes"] = number

        if simple_action == "announce":
            if "|" in content:
                data["announcement"] = content.split("|", 1)[1].strip()

        if simple_action == "timeout":
            if "hour" in content.lower():
                data["minutes"] *= 60

        return await execute_natural_command(message, data)

    # Gemini handles more conversational commands.
    data = await understand_command(message, content)

    if data.get("action") != "chat":
        return await execute_natural_command(message, data)

    return False


# =====================================
# MESSAGE EVENT
# =====================================

@bot.event
async def on_message(message):
    if message.author.bot:
        return

    if message.guild:
        # Admin commands first, so bot mentions are not treated as spam.
        if bot.user and bot.user in message.mentions:
            if is_authorized(message.guild.id, message.author.id):
                try:
                    handled = await natural_command(message)
                    if handled:
                        return
                except Exception as error:
                    print("NATURAL COMMAND ERROR:", repr(error))
                    await message.reply(
                        "❌ Command failed. Check bot logs and permissions.",
                        mention_author=False
                    )
                    return

                # If not a command, use AI chat access.
                if is_ai_allowed(message.guild.id, message.author.id):
                    prompt = re.sub(
                        r"<@!?\d+>", "", message.content
                    ).strip()

                    if prompt:
                        async with message.channel.typing():
                            answer = await ask_gemini(prompt)

                        for start in range(0, len(answer), 1900):
                            await message.reply(
                                answer[start:start + 1900],
                                mention_author=False
                            )
                else:
                    await message.reply(
                        "❌ You are not authorized to use the AI.",
                        mention_author=False
                    )

                return

        await moderate_message(message)

    await bot.process_commands(message)


# =====================================
# AI SLASH COMMAND
# =====================================

@bot.tree.command(name="ai", description="Ask the AI assistant")
@app_commands.describe(question="Your question for the AI")
async def ai_command(interaction: discord.Interaction, question: str):
    if not interaction.guild:
        await interaction.response.send_message(
            "This command only works inside a server.",
            ephemeral=True
        )
        return

    if not is_ai_allowed(interaction.guild.id, interaction.user.id):
        await interaction.response.send_message(
            "❌ You are not authorized to use the AI.",
            ephemeral=True
        )
        return

    await interaction.response.defer(thinking=True)
    answer = await ask_gemini(question)

    for start in range(0, len(answer), 1900):
        await interaction.followup.send(answer[start:start + 1900])


# =====================================
# OWNER: AUTHORIZATION
# =====================================

@bot.tree.command(name="authorize", description="Authorize a member to use admin commands")
async def authorize(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    if member.bot or member.id == OWNER_ID:
        await public_reply(interaction, "❌ Cannot authorize this member.")
        return

    db.execute(
        """
        INSERT OR REPLACE INTO authorized_users
        (guild_id, user_id, added_by, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (
            interaction.guild.id,
            member.id,
            interaction.user.id,
            discord.utils.utcnow().isoformat()
        )
    )
    db.commit()

    await public_reply(
        interaction, f"✅ {member.mention} is now authorized."
    )


@bot.tree.command(name="unauthorize", description="Remove admin authorization")
async def unauthorize(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    db.execute(
        "DELETE FROM authorized_users WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    )
    db.commit()

    await public_reply(
        interaction, f"✅ {member.mention} is no longer authorized."
    )


@bot.tree.command(name="authorized", description="List authorized members")
async def authorized(interaction: discord.Interaction):
    if not await owner_only(interaction):
        return

    rows = db.execute(
        "SELECT user_id FROM authorized_users WHERE guild_id=?",
        (interaction.guild.id,)
    ).fetchall()

    if not rows:
        await public_reply(interaction, "No authorized members.")
        return

    result = "\n".join(f"<@{row[0]}>" for row in rows)
    await public_reply(interaction, f"**Authorized members:**\n{result}")


# =====================================
# OWNER: AI ACCESS
# =====================================

@bot.tree.command(name="ai_allow", description="Allow a member to use AI")
async def ai_allow(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    if member.bot or member.id == OWNER_ID:
        await public_reply(interaction, "❌ Cannot add this member.")
        return

    db.execute(
        """
        INSERT OR REPLACE INTO ai_users
        (guild_id, user_id, added_by, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (
            interaction.guild.id,
            member.id,
            interaction.user.id,
            discord.utils.utcnow().isoformat()
        )
    )
    db.commit()

    await public_reply(
        interaction, f"✅ {member.mention} can now use AI."
    )


@bot.tree.command(name="ai_deny", description="Remove a member's AI access")
async def ai_deny(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    db.execute(
        "DELETE FROM ai_users WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    )
    db.commit()

    await public_reply(
        interaction, f"✅ AI access removed from {member.mention}."
    )


@bot.tree.command(name="ai_access", description="Check AI access")
async def ai_access(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    allowed = is_ai_allowed(interaction.guild.id, member.id)

    await public_reply(
        interaction,
        f"AI access for {member.mention}: "
        f"**{'Allowed' if allowed else 'Denied'}**"
    )


# =====================================
# MODERATION SLASH COMMANDS
# =====================================

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.describe(member="Member to warn", reason="Reason for warning")
async def warn_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "Warning from Assistant Admin"
):
    if not await admin_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot warn this member.")
        return

    result = await apply_warning(
        interaction.guild, member, interaction.user, reason
    )
    await public_reply(interaction, result)


@bot.tree.command(name="warnings", description="Check member warnings")
async def warnings_command(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await admin_access(interaction):
        return

    count = get_warning_count(interaction.guild.id, member.id)

    rows = db.execute(
        """
        SELECT reason, created_at FROM warnings
        WHERE guild_id=? AND user_id=?
        ORDER BY id DESC LIMIT 10
        """,
        (interaction.guild.id, member.id)
    ).fetchall()

    details = "\n".join(
        f"• {reason} — {created_at[:10]}"
        for reason, created_at in rows
    )

    await public_reply(
        interaction,
        f"⚠️ {member.mention} has **{count}** warning(s).\n{details}"
    )


@bot.tree.command(name="secondchance", description="Clear warnings and timeout")
async def secondchance(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await owner_only(interaction):
        return

    clear_warnings(interaction.guild.id, member.id)

    try:
        await member.timeout(None, reason="Second chance")
    except discord.HTTPException:
        pass

    await public_reply(
        interaction,
        f"💜 {member.mention} received a second chance. Warnings cleared."
    )


@bot.tree.command(name="kick", description="Kick a member")
async def kick_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await admin_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot kick this member.")
        return

    try:
        await member.kick(reason=reason)
        await public_reply(interaction, f"👢 {member} has been kicked.")
        await log_action(interaction.guild, f"KICK: {member} | {reason}")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Kick Members permission.")


@bot.tree.command(name="ban", description="Ban a member")
async def ban_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await admin_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot ban this member.")
        return

    try:
        await member.ban(reason=reason)
        await public_reply(interaction, f"🔨 {member} has been banned.")
        await log_action(interaction.guild, f"BAN: {member} | {reason}")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Ban Members permission.")


@bot.tree.command(name="timeout", description="Timeout a member")
async def timeout_command(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320] = 60
):
    if not await admin_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot timeout this member.")
        return

    try:
        await member.timeout(
            timedelta(minutes=minutes),
            reason=f"Assistant Admin by {interaction.user}"
        )
        await public_reply(
            interaction,
            f"🔇 {member.mention} timed out for {minutes} minutes."
        )
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Moderate Members permission.")


@bot.tree.command(name="untimeout", description="Remove a member timeout")
async def untimeout_command(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await admin_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot modify this member.")
        return

    try:
        await member.timeout(None, reason="Timeout removed")
        await public_reply(
            interaction, f"🔊 Timeout removed for {member.mention}."
        )
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Moderate Members permission.")


# =====================================
# PICTURE ACCESS
# =====================================

@bot.tree.command(name="allowpicture", description="Allow attachments for a member")
async def allowpicture(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await owner_only(interaction):
        return

    db.execute(
        """
        INSERT OR REPLACE INTO picture_users
        (guild_id, user_id, added_by, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (
            interaction.guild.id,
            member.id,
            interaction.user.id,
            discord.utils.utcnow().isoformat()
        )
    )
    db.commit()

    await public_reply(
        interaction, f"✅ {member.mention} can send attachments."
    )


@bot.tree.command(name="denypicture", description="Remove attachment access")
async def denypicture(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await owner_only(interaction):
        return

    db.execute(
        "DELETE FROM picture_users WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    )
    db.commit()

    await public_reply(
        interaction, f"✅ Attachment access removed from {member.mention}."
    )


# =====================================
# CHANNEL COMMANDS
# =====================================

@bot.tree.command(name="lock", description="Lock a channel")
async def lock_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel = None
):
    if not await admin_access(interaction):
        return

    channel = channel or interaction.channel

    try:
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = False

        await channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite
        )

        await public_reply(interaction, f"🔒 Locked {channel.mention}.")
        await log_action(interaction.guild, f"LOCK: {channel.name}")

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Manage Channels permission.")


@bot.tree.command(name="unlock", description="Unlock a channel")
async def unlock_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel = None
):
    if not await admin_access(interaction):
        return

    channel = channel or interaction.channel

    try:
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = None

        await channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite
        )

        await public_reply(interaction, f"🔓 Unlocked {channel.mention}.")
        await log_action(interaction.guild, f"UNLOCK: {channel.name}")

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Manage Channels permission.")


# =====================================
# ANNOUNCE
# =====================================

@bot.tree.command(name="announce", description="Send an announcement")
@app_commands.describe(
    channel="Channel for announcement",
    message="Announcement message"
)
async def announce_command(
    interaction: discord.Interaction,
    message: str,
    channel: discord.TextChannel = None
):
    if not await admin_access(interaction):
        return

    channel = channel or interaction.channel

    try:
        await channel.send(f"📢 **ANNOUNCEMENT**\n{message[:1800]}")
        await public_reply(
            interaction, f"✅ Announcement sent to {channel.mention}."
        )
        await log_action(
            interaction.guild,
            f"ANNOUNCEMENT sent to #{channel.name} by {interaction.user}."
        )

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Send Messages permission.")


# =====================================
# READY EVENT
# =====================================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} ({bot.user.id})")

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print("SLASH SYNC ERROR:", repr(error))


# =====================================
# GLOBAL ERROR HANDLER
# =====================================

@bot.event
async def on_command_error(ctx, error):
    print("COMMAND ERROR:", repr(error))


# =====================================
# START BOT
# =====================================

try:
    bot.run(TOKEN)
finally:
    db.close()
