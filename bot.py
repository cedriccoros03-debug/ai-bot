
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
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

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

if not TOKEN or not OWNER_ID or not GEMINI_KEY:
    raise RuntimeError("Missing DISCORD_TOKEN, OWNER_USER_ID or GEMINI_API_KEY")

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
    count = get_warning_count(guild.id, member.id)

    # Maximum four warnings
    if count >= 4:
        return (
            f"⚠️ {member.mention} already has the maximum "
            f"of **4/4 warnings**."
        )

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

    if count == 4:
        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached four warnings"
            )
            result += "\n🔇 Automatic timeout: **24 hours**"

            await log_action(
                guild,
                f"🔇 **AUTOMATIC TIMEOUT**\n"
                f"Member: {member.mention}\n"
                f"Reason: Reached 4/4 warnings\n"
                f"Duration: 24 hours"
            )

        except discord.Forbidden:
            result += "\n❌ Timeout failed. Check permissions and role hierarchy."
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

    bare_domains = re.findall(
        r"(?<![@\w])(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/[^\s]*)?",
        text,
        re.IGNORECASE
    )

    for url in urls:
        if is_discord_invite(url):
            return True

        match = re.search(
            r"(?:https?://|www\.)([^/:?#]+)",
            url,
            re.IGNORECASE
        )

        if not match:
            continue

        domain = match.group(1).lower()

        if not any(
            domain == item or domain.endswith("." + item)
            for item in ALLOWED_LINK_DOMAINS
        ):
            return True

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

    guild = message.guild
    member = message.author

    if message.attachments and not picture_allowed(
        guild.id, member.id
    ):
        try:
            await message.delete()
            await message.channel.send(
                f"🚫 {member.mention}, attachments are not allowed.",
                delete_after=6
            )
            await log_action(
                guild,
                f"🖼️ Unauthorized attachment removed from {member}."
            )
        except discord.HTTPException:
            pass
        return

    if is_blocked_link(message.content):
        try:
            await message.delete()
            await message.channel.send(
                f"🚫 {member.mention}, links and invites are not allowed.",
                delete_after=6
            )
            await log_action(
                guild,
                f"🔗 Blocked link removed from {member}."
            )
        except discord.HTTPException:
            pass
        return

    if getattr(message, "message_snapshots", None):
        try:
            await message.delete()
            await message.channel.send(
                f"🚫 {member.mention}, forwarded messages are not allowed.",
                delete_after=6
            )
            await log_action(
                guild,
                f"↪️ Forwarded message removed from {member}."
            )
        except discord.HTTPException:
            pass
        return

    if has_bad_word(message.content):
        try:
            await message.delete()
            await message.channel.send(
                f"⚠️ {member.mention}, please follow the rules.",
                delete_after=6
            )
            await log_action(
                guild,
                f"🚫 Prohibited language removed from {member}."
            )
        except discord.HTTPException:
            pass
        return

    # Only identical messages count as spam
    normalized = re.sub(
        r"\s+",
        " ",
        message.content.lower()
    ).strip()

    if not normalized:
        return

    key = (guild.id, member.id)
    now = time.monotonic()
    queue = spam_tracker[key]

    queue.append((now, normalized, message))

    while queue and now - queue[0][0] > SPAM_SECONDS:
        queue.popleft()

    identical = [
        item for item in queue
        if item[1] == normalized
    ]

    if len(identical) >= SPAM_LIMIT:
        spam_messages = [item[2] for item in identical]

        queue.clear()

        for spam_message in spam_messages:
            try:
                await spam_message.delete()
            except discord.HTTPException:
                pass

        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Three identical messages"
            )

            await message.channel.send(
                f"🔇 {member.mention} was timed out for "
                f"**24 hours** due to repeated identical messages.",
                delete_after=12
            )

            await log_action(
                guild,
                f"🔇 **SPAM TIMEOUT**\n"
                f"Member: {member.mention}\n"
                f"Reason: Three identical messages\n"
                f"Duration: 24 hours"
            )

        except discord.Forbidden:
            await message.channel.send(
                "❌ Cannot timeout member. Check bot permissions and role hierarchy.",
                delete_after=10
            )
        except discord.HTTPException:
            await message.channel.send(
                "❌ Automatic timeout failed.",
                delete_after=10
            )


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
    prompt = f"""
You are a Discord command classifier.

Return ONLY valid JSON.

Allowed actions:
chat, delete, lock, unlock, warn, kick, ban,
timeout, untimeout, secondchance, authorize,
unauthorize, ai_allow, ai_deny, announce,
allowpicture, denypicture

Understand English, Tagalog and Filipino.
Never invent IDs.

JSON:
{{
 "action": "chat",
 "amount": 5,
 "minutes": 60,
 "reason": "Requested by moderator",
 "announcement": ""
}}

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

    patterns = [
        (r"\b(second chance|secondchance)\b", "secondchance"),
        (r"\b(unauthorize|remove authorization|revoke access)\b", "unauthorize"),
        (r"\b(authorize|authorize member)\b", "authorize"),
        (r"\b(ai deny|remove ai access)\b", "ai_deny"),
        (r"\b(ai allow|allow ai)\b", "ai_allow"),
        (r"\b(allow picture|allowpicture)\b", "allowpicture"),
        (r"\b(deny picture|denypicture)\b", "denypicture"),
        (r"\b(untimeout|unmute|remove timeout)\b", "untimeout"),
        (r"\b(timeout|mute)\b", "timeout"),
        (r"\b(warn|warning)\b", "warn"),
        (r"\b(kick|remove member)\b", "kick"),
        (r"\b(ban)\b", "ban"),
        (r"\b(delete|clear|purge|burahin)\b", "delete"),
        (r"\b(lock|close channel)\b", "lock"),
        (r"\b(unlock|open channel)\b", "unlock"),
        (r"\b(announce|announcement)\b", "announce")
    ]

    for pattern, action in patterns:
        if re.search(pattern, text):
            return action

    return None


# =====================================
# SECOND CHANCE
# =====================================

async def give_second_chance(guild, member, moderator):
    if not is_authorized(guild.id, moderator.id):
        return "❌ You are not authorized."

    clear_warnings(guild.id, member.id)

    try:
        await member.timeout(
            None,
            reason=f"Second chance granted by {moderator}"
        )
    except discord.Forbidden:
        return (
            "⚠️ Warnings reset to 0/4, but I could not remove "
            "the timeout. Check permissions."
        )
    except discord.HTTPException:
        return "⚠️ Warnings reset, but timeout removal failed."

    await log_action(
        guild,
        f"💚 **SECOND CHANCE**\n"
        f"Member: {member.mention}\n"
        f"Moderator: {moderator.mention}\n"
        f"Warnings reset: 0/4"
    )

    return (
        f"💚 Second chance granted to {member.mention}!\n"
        f"Warnings reset: **0/4**\n"
        f"Moderator: {moderator.mention}"
    )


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
        "authorize", "unauthorize",
        "ai_allow", "ai_deny",
        "allowpicture", "denypicture"
    }

    if action in owner_actions and not is_owner(message.author):
        await message.reply(
            "❌ Owner permission required.",
            mention_author=False
        )
        return True

    member = next(
        (
            m for m in message.mentions
            if not bot.user or m.id != bot.user.id
        ),
        None
    )

    channel = (
        message.channel_mentions[0]
        if message.channel_mentions
        else message.channel
    )

    if action == "delete":
        try:
            match = re.search(r"\b(\d{1,3})\b", message.content)
            amount = int(match.group(1)) if match else 5
            amount = max(1, min(amount, 100))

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

            await log_action(
                guild,
                f"{action.upper()}: {channel.name}"
            )

        except discord.Forbidden:
            await message.reply("❌ Missing Manage Channels permission.")
        except discord.HTTPException:
            await message.reply("❌ Channel update failed.")

        return True

    if action == "announce":
        announcement = re.sub(
            r"<@!?\d+>",
            "",
            message.content
        ).strip()

        announcement = re.sub(
            r"(?i)\b(announce|announcement)\b",
            "",
            announcement
        ).strip()

        if not announcement:
            await message.reply("❌ Include the announcement text.")
            return True

        try:
            await channel.send(
                f"📢 **ANNOUNCEMENT**\n{announcement[:1800]}"
            )
            await message.channel.send("✅ Announcement sent.")

        except discord.Forbidden:
            await message.reply("❌ I cannot send messages there.")
        except discord.HTTPException:
            await message.reply("❌ Announcement failed.")

        return True

    if action in {
        "warn", "kick", "ban", "timeout", "untimeout",
        "secondchance", "authorize", "unauthorize",
        "ai_allow", "ai_deny", "allowpicture", "denypicture"
    }:
        if member is None:
            await message.reply(
                "❌ Please mention the member.",
                mention_author=False
            )
            return True

    if action in {
        "warn", "kick", "ban", "timeout", "untimeout",
        "secondchance"
    }:
        if not can_moderate(guild, member):
            await message.reply("❌ I cannot moderate this member.")
            return True

    if action == "secondchance":
        result = await give_second_chance(
            guild, member, message.author
        )
        await message.reply(result, mention_author=False)
        return True

    if action == "warn":
        result = await apply_warning(
            guild, member, message.author,
            "Warning issued by moderator"
        )
        await message.reply(result, mention_author=False)
        return True

    if action == "kick":
        try:
            await member.kick(reason=f"Requested by {message.author}")
            await message.reply(f"👢 Kicked {member}.")
            await log_action(guild, f"👢 {member} kicked by {message.author}.")
        except discord.Forbidden:
            await message.reply("❌ Missing Kick Members permission.")
        except discord.HTTPException:
            await message.reply("❌ Kick failed.")
        return True

    if action == "ban":
        try:
            await member.ban(reason=f"Requested by {message.author}")
            await message.reply(f"🔨 Banned {member}.")
            await log_action(guild, f"🔨 {member} banned by {message.author}.")
        except discord.Forbidden:
            await message.reply("❌ Missing Ban Members permission.")
        except discord.HTTPException:
            await message.reply("❌ Ban failed.")
        return True

    if action == "timeout":
        match = re.search(r"(\d+)\s*(minute|minutes|min|hour|hours|day|days)", message.content.lower())
        minutes = 10

        if match:
            value = int(match.group(1))
            unit = match.group(2)
            minutes = value * (60 if "hour" in unit else 1440 if "day" in unit else 1)

        minutes = max(1, min(minutes, 40320))

        try:
            await member.timeout(
                timedelta(minutes=minutes),
                reason=f"Timeout by {message.author}"
            )
            await message.reply(
                f"🔇 {member.mention} timed out for {minutes} minutes."
            )
            await log_action(guild, f"🔇 {member} timed out for {minutes} minutes.")
        except discord.Forbidden:
            await message.reply("❌ Missing Moderate Members permission.")
        except discord.HTTPException:
            await message.reply("❌ Timeout failed.")
        return True

    if action == "untimeout":
        try:
            await member.timeout(
                None,
                reason=f"Timeout removed by {message.author}"
            )
            await message.reply(f"🔊 Timeout removed for {member.mention}.")
        except discord.Forbidden:
            await message.reply("❌ Missing Moderate Members permission.")
        except discord.HTTPException:
            await message.reply("❌ Could not remove timeout.")
        return True

    table_actions = {
        "authorize": "authorized_users",
        "unauthorize": "authorized_users",
        "ai_allow": "ai_users",
        "ai_deny": "ai_users",
        "allowpicture": "picture_users",
        "denypicture": "picture_users"
    }

    if action in table_actions:
        table = table_actions[action]

        if action in ("authorize", "ai_allow", "allowpicture"):
            db.execute(
                f"INSERT OR REPLACE INTO {table} VALUES (?, ?, ?, ?)",
                (
                    guild.id,
                    member.id,
                    message.author.id,
                    discord.utils.utcnow().isoformat()
                )
            )
            db.commit()
            await message.reply(f"✅ {member.mention} access granted.")
        else:
            db.execute(
                f"DELETE FROM {table} WHERE guild_id=? AND user_id=?",
                (guild.id, member.id)
            )
            db.commit()
            await message.reply(f"✅ Access removed for {member.mention}.")

        await log_action(
            guild,
            f"🔐 {action.upper()}: {member} by {message.author}"
        )
        return True

    return True


# =====================================
# SLASH COMMANDS
# =====================================

@bot.tree.command(name="ai", description="Chat with the AI")
@app_commands.describe(prompt="Your question")
async def ai_command(interaction: discord.Interaction, prompt: str):
    if not interaction.guild:
        await interaction.response.send_message(
            "Use this command inside a server.",
            ephemeral=True
        )
        return

    if not is_ai_allowed(interaction.guild.id, interaction.user.id):
        await interaction.response.send_message(
            "❌ You do not have AI access.",
            ephemeral=True
        )
        return

    await interaction.response.defer(thinking=True)
    answer = await ask_gemini(prompt)
    await interaction.followup.send(answer[:1900])


@bot.tree.command(name="authorize", description="Authorize a moderator")
async def authorize_command(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    db.execute(
        "INSERT OR REPLACE INTO authorized_users VALUES (?, ?, ?, ?)",
        (
            interaction.guild.id,
            member.id,
            interaction.user.id,
            discord.utils.utcnow().isoformat()
        )
    )
    db.commit()

    await public_reply(interaction, f"✅ {member.mention} is now authorized.")


@bot.tree.command(name="unauthorize", description="Remove moderator authorization")
async def unauthorize_command(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    db.execute(
        "DELETE FROM authorized_users WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    )
    db.commit()

    await public_reply(interaction, f"✅ Authorization removed from {member.mention}.")


@bot.tree.command(name="authorized", description="List authorized moderators")
async def authorized_command(interaction: discord.Interaction):
    if not await admin_access(interaction):
        return

    rows = db.execute(
        "SELECT user_id FROM authorized_users WHERE guild_id=?",
        (interaction.guild.id,)
    ).fetchall()

    names = [f"<@{row[0]}>" for row in rows]

    await public_reply(
        interaction,
        "**Authorized moderators:**\n" + ("\n".join(names) if names else "None")
    )


@bot.tree.command(name="ai_allow", description="Allow AI access")
async def ai_allow_command(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    db.execute(
        "INSERT OR REPLACE INTO ai_users VALUES (?, ?, ?, ?)",
        (interaction.guild.id, member.id, interaction.user.id,
         discord.utils.utcnow().isoformat())
    )
    db.commit()

    await public_reply(interaction, f"✅ AI access granted to {member.mention}.")


@bot.tree.command(name="ai_deny", description="Remove AI access")
async def ai_deny_command(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    db.execute(
        "DELETE FROM ai_users WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    )
    db.commit()

    await public_reply(interaction, f"✅ AI access removed from {member.mention}.")


@bot.tree.command(name="ai_access", description="Check AI access")
async def ai_access_command(interaction: discord.Interaction, member: discord.Member):
    if not await admin_access(interaction):
        return

    allowed = is_ai_allowed(interaction.guild.id, member.id)

    await public_reply(
        interaction,
        f"{member.mention}: {'✅ AI allowed' if allowed else '❌ AI not allowed'}"
    )


@bot.tree.command(name="warn", description="Warn a member")
async def warn_command(interaction: discord.Interaction, member: discord.Member, reason: str = "Rule violation"):
    if not await admin_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot moderate this member.")
        return

    result = await apply_warning(
        interaction.guild, member, interaction.user, reason
    )
    await public_reply(interaction, result)


@bot.tree.command(name="warnings", description="Check member warnings")
async def warnings_command(interaction: discord.Interaction, member: discord.Member):
    if not await admin_access(interaction):
        return

    count = get_warning_count(interaction.guild.id, member.id)
    await public_reply(
        interaction,
        f"⚠️ {member.mention} has **{count}/4** warnings."
    )


@bot.tree.command(name="secondchance", description="Reset warnings and remove timeout")
async def secondchance_command(interaction: discord.Interaction, member: discord.Member):
    if not await admin_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot moderate this member.")
        return

    result = await give_second_chance(
        interaction.guild, member, interaction.user
    )
    await public_reply(interaction, result)


@bot.tree.command(name="kick", description="Kick a member")
async def kick_command(interaction: discord.Interaction, member: discord.Member, reason: str = "Rule violation"):
    if not await admin_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot moderate this member.")
        return

    try:
        await member.kick(reason=reason)
        await public_reply(interaction, f"👢 Kicked {member}.")
        await log_action(interaction.guild, f"👢 {member} kicked by {interaction.user}. Reason: {reason}")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Kick Members permission.")
    except discord.HTTPException:
        await public_reply(interaction, "❌ Kick failed.")


@bot.tree.command(name="ban", description="Ban a member")
async def ban_command(interaction: discord.Interaction, member: discord.Member, reason: str = "Rule violation"):
    if not await admin_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot moderate this member.")
        return

    try:
        await member.ban(reason=reason)
        await public_reply(interaction, f"🔨 Banned {member}.")
        await log_action(interaction.guild, f"🔨 {member} banned by {interaction.user}. Reason: {reason}")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Ban Members permission.")
    except discord.HTTPException:
        await public_reply(interaction, "❌ Ban failed.")


@bot.tree.command(name="timeout", description="Timeout a member")
async def timeout_command(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 40320], reason: str = "Rule violation"):
    if not await admin_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot moderate this member.")
        return

    try:
        await member.timeout(timedelta(minutes=minutes), reason=reason)
        await public_reply(interaction, f"🔇 {member.mention} timed out for {minutes} minutes.")
        await log_action(interaction.guild, f"🔇 {member} timed out for {minutes} minutes. Reason: {reason}")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Moderate Members permission.")
    except discord.HTTPException:
        await public_reply(interaction, "❌ Timeout failed.")


@bot.tree.command(name="untimeout", description="Remove a member timeout")
async def untimeout_command(interaction: discord.Interaction, member: discord.Member):
    if not await admin_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot moderate this member.")
        return

    try:
        await member.timeout(None, reason=f"Timeout removed by {interaction.user}")
        await public_reply(interaction, f"🔊 Timeout removed for {member.mention}.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Moderate Members permission.")
    except discord.HTTPException:
        await public_reply(interaction, "❌ Could not remove timeout.")


@bot.tree.command(name="allowpicture", description="Allow a member to send attachments")
async def allowpicture_command(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    db.execute(
        "INSERT OR REPLACE INTO picture_users VALUES (?, ?, ?, ?)",
        (interaction.guild.id, member.id, interaction.user.id,
         discord.utils.utcnow().isoformat())
    )
    db.commit()

    await public_reply(interaction, f"🖼️ Attachments allowed for {member.mention}.")


@bot.tree.command(name="denypicture", description="Remove attachment permission")
async def denypicture_command(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    db.execute(
        "DELETE FROM picture_users WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    )
    db.commit()

    await public_reply(interaction, f"🖼️ Attachment access removed from {member.mention}.")


@bot.tree.command(name="lock", description="Lock this channel")
async def lock_command(interaction: discord.Interaction):
    if not await admin_access(interaction):
        return

    try:
        overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = False
        await interaction.channel.set_permissions(
            interaction.guild.default_role, overwrite=overwrite
        )
        await public_reply(interaction, "🔒 Channel locked.")
        await log_action(interaction.guild, f"🔒 Channel locked by {interaction.user}.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Manage Channels permission.")
    except discord.HTTPException:
        await public_reply(interaction, "❌ Lock failed.")


@bot.tree.command(name="unlock", description="Unlock this channel")
async def unlock_command(interaction: discord.Interaction):
    if not await admin_access(interaction):
        return

    try:
        overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = None
        await interaction.channel.set_permissions(
            interaction.guild.default_role, overwrite=overwrite
        )
        await public_reply(interaction, "🔓 Channel unlocked.")
        await log_action(interaction.guild, f"🔓 Channel unlocked by {interaction.user}.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Manage Channels permission.")
    except discord.HTTPException:
        await public_reply(interaction, "❌ Unlock failed.")


@bot.tree.command(name="announce", description="Send an announcement")
async def announce_command(interaction: discord.Interaction, text: str):
    if not await admin_access(interaction):
        return

    try:
        await interaction.channel.send(f"📢 **ANNOUNCEMENT**\n{text[:1800]}")
        await public_reply(interaction, "✅ Announcement sent.")
        await log_action(interaction.guild, f"📢 Announcement sent by {interaction.user}.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Cannot send messages here.")
    except discord.HTTPException:
        await public_reply(interaction, "❌ Announcement failed.")


# =====================================
# MESSAGE EVENTS
# =====================================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} ({bot.user.id})")

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print("SLASH SYNC ERROR:", repr(error))


@bot.event
async def on_message(message):
    if message.author.bot:
        return

    # Run automatic moderation first
    await moderate_message(message)

    if not message.guild:
        return

    if bot.user and bot.user.mentioned_in(message):
        content = message.content

        simple_action = detect_simple_command(content)

        if simple_action:
            data = {"action": simple_action}

            # Get announcement text without bot/member mentions
            if simple_action == "announce":
                data["announcement"] = re.sub(
                    r"<@!?\d+>",
                    "",
                    re.sub(r"(?i)\b(announce|announcement)\b", "", content)
                ).strip()

            await execute_natural_command(message, data)
            return

        if is_ai_allowed(message.guild.id, message.author.id):
            prompt = re.sub(
                r"<@!?\d+>",
                "",
                content
            ).strip()

            answer = await ask_gemini(prompt)

            try:
                await message.reply(
                    answer[:1900],
                    mention_author=False
                )
            except discord.HTTPException:
                pass

    await bot.process_commands(message)


# =====================================
# RUN
# =====================================

@bot.event
async def on_error(event, *args, **kwargs):
    print("BOT EVENT ERROR:", event)


bot.run(TOKEN)
