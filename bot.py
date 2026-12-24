
import os
import re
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
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

BAD_WORDS = [
    x.strip().lower()
    for x in os.getenv("BAD_WORDS", "").split(",") if x.strip()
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


async def check_access(interaction):
    if not interaction.guild:
        await interaction.response.send_message(
            "This command only works inside a server."
        )
        return False

    if not is_authorized(interaction.guild.id, interaction.user.id):
        await interaction.response.send_message(
            "❌ You are not authorized to use Assistant Admin."
        )
        return False

    return True


async def owner_only(interaction):
    if not is_owner(interaction.user):
        await interaction.response.send_message(
            "❌ Only the bot owner can use this command."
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
# WARNING SYSTEM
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

    await log_action(
        guild,
        f"⚠️ **WARNING**\n"
        f"Member: {member.mention}\n"
        f"Moderator: {moderator.mention}\n"
        f"Reason: {reason}\n"
        f"Warnings: {count}/4"
    )

    if count >= 4:
        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached four warnings"
            )
            result += "\n🔇 Automatic timeout: **24 hours**"

            await log_action(
                guild,
                f"🔇 {member.mention} automatically timed out for 24 hours."
            )

        except discord.Forbidden:
            result += "\n❌ Could not timeout member. Check bot permissions."

    return result


def can_moderate(guild, member):
    if member.id in (OWNER_ID, guild.owner_id):
        return False

    if guild.me and member.top_role >= guild.me.top_role:
        return False

    return True


# =====================================
# PICTURE PERMISSIONS
# =====================================

def picture_allowed(guild_id, user_id):
    if user_id == OWNER_ID:
        return True

    return db.execute(
        "SELECT 1 FROM picture_users WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone() is not None


# =====================================
# AUTOMOD
# =====================================

spam_tracker = defaultdict(deque)
spam_warning_time = {}

SPAM_LIMIT = 3
SPAM_SECONDS = 8


def is_blocked_link(text):
    pattern = (
        r"https?://[^\s<>()]+"
        r"|www\.[^\s<>()]+"
        r"|discord\.gg/[^\s<>()]*"
        r"|discord(?:app)?\.com/invite/[^\s<>()]*"
        r"|(?<![@\w])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}(?:/[^\s<>()]*)?"
    )

    return bool(re.search(pattern, text, re.IGNORECASE))


def has_bad_word(text):
    lowered = text.lower()

    return any(
        re.search(
            r"(?<!\w)" + re.escape(word) + r"(?!\w)",
            lowered
        )
        for word in BAD_WORDS
    )


async def delete_and_warn(message, reason, notice):
    try:
        await message.delete()
    except discord.Forbidden:
        await log_action(
            message.guild,
            "❌ Bot cannot delete a message. Check Manage Messages permission."
        )
        return
    except discord.NotFound:
        return
    except discord.HTTPException:
        return

    result = await apply_warning(
        message.guild,
        message.author,
        bot.user,
        reason
    )

    try:
        await message.channel.send(
            f"{notice}\n{result}",
            delete_after=12
        )
    except discord.HTTPException:
        pass


async def moderate_message(message):
    if not message.guild or message.author.bot:
        return

    # Attachment protection
    if message.attachments and not picture_allowed(
        message.guild.id, message.author.id
    ):
        await delete_and_warn(
            message,
            "Unauthorized picture or file attachment",
            f"🖼️ {message.author.mention}, pictures/files are not allowed for you."
        )
        return

    # Website and Discord invite protection
    if is_blocked_link(message.content):
        await delete_and_warn(
            message,
            "Posting links or Discord invites",
            f"🚫 {message.author.mention}, links and invites are not allowed."
        )
        return

    # Forwarded messages
    if getattr(message, "message_snapshots", None):
        await delete_and_warn(
            message,
            "Forwarded messages are not allowed",
            f"🚫 {message.author.mention}, forwarded messages are not allowed."
        )
        return

    # Bad words
    if has_bad_word(message.content):
        await delete_and_warn(
            message,
            "Prohibited language",
            f"⚠️ {message.author.mention}, please follow the server rules."
        )
        return

    # Spam detection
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


# =====================================
# NATURAL ADMIN COMMANDS
# Example: @Bot warning @Member
# =====================================

async def natural_command(message):
    if not message.guild:
        return False

    if not is_authorized(message.guild.id, message.author.id):
        return False

    content = message.content

    content = content.replace(f"<@{bot.user.id}>", "")
    content = content.replace(f"<@!{bot.user.id}>", "")
    content = content.strip()

    parts = content.split()

    if not parts:
        return False

    command = parts[0].lower()

    member = next(
        (m for m in message.mentions if m.id != bot.user.id),
        None
    )

    if command in ("warn", "warning"):
        if not member:
            await message.channel.send("Usage: `@Bot warning @member`")
            return True

        if not can_moderate(message.guild, member):
            await message.channel.send("❌ Cannot warn this member.")
            return True

        result = await apply_warning(
            message.guild,
            member,
            message.author,
            "Warning from Assistant Admin"
        )

        await message.channel.send(result)
        return True

    if command in ("kick", "ban"):
        if not member:
            await message.channel.send(f"Usage: `@Bot {command} @member`")
            return True

        if not can_moderate(message.guild, member):
            await message.channel.send("❌ Cannot moderate this member.")
            return True

        try:
            if command == "kick":
                await member.kick(
                    reason=f"Assistant Admin by {message.author}"
                )
                result = f"👢 {member} has been kicked."
            else:
                await member.ban(
                    reason=f"Assistant Admin by {message.author}"
                )
                result = f"🔨 {member} has been banned."

            await message.channel.send(result)
            await log_action(message.guild, result)

        except discord.Forbidden:
            await message.channel.send("❌ Missing bot permission.")

        return True

    if command in ("mute", "timeout"):
        if not member:
            await message.channel.send("Usage: `@Bot mute @member 60`")
            return True

        if not can_moderate(message.guild, member):
            await message.channel.send("❌ Cannot timeout this member.")
            return True

        try:
            minutes = int(parts[2]) if len(parts) > 2 else 60
            minutes = max(1, min(minutes, 40320))
        except ValueError:
            minutes = 60

        try:
            await member.timeout(
                timedelta(minutes=minutes),
                reason=f"Assistant Admin by {message.author}"
            )

            await message.channel.send(
                f"🔇 {member.mention} timed out for {minutes} minutes."
            )

        except discord.Forbidden:
            await message.channel.send("❌ Missing timeout permission.")

        return True

    if command == "secondchance":
        if not is_owner(message.author):
            await message.channel.send("❌ Only the owner can use secondchance.")
            return True

        if not member:
            await message.channel.send("Usage: `@Bot secondchance @member`")
            return True

        clear_warnings(message.guild.id, member.id)

        try:
            await member.timeout(None, reason="Second chance")
        except discord.HTTPException:
            pass

        await message.channel.send(
            f"💜 {member.mention} received a second chance. Warnings cleared."
        )
        return True

    if command in ("lock", "unlock"):
        channel = (
            message.channel_mentions[0]
            if message.channel_mentions else message.channel
        )

        try:
            overwrite = channel.overwrites_for(
                message.guild.default_role
            )

            overwrite.send_messages = (
                False if command == "lock" else None
            )

            await channel.set_permissions(
                message.guild.default_role,
                overwrite=overwrite
            )

            await message.channel.send(
                f"{'🔒 Locked' if command == 'lock' else '🔓 Unlocked'} {channel.mention}."
            )

        except discord.Forbidden:
            await message.channel.send("❌ Missing Manage Channels permission.")

        return True

    if command == "announce":
        if "|" not in content:
            await message.channel.send(
                "Usage: `@Bot announce #channel | message`"
            )
            return True

        _, announcement = content.split("|", 1)

        target = (
            message.channel_mentions[0]
            if message.channel_mentions else message.channel
        )

        if not announcement.strip():
            await message.channel.send("❌ Announcement cannot be empty.")
            return True

        try:
            await target.send(
                f"📢 **ANNOUNCEMENT**\n{announcement.strip()}"
            )

            await message.channel.send(
                f"✅ Announcement sent to {target.mention}."
            )

        except discord.Forbidden:
            await message.channel.send("❌ Missing Send Messages permission.")

        return True

    return False


# =====================================
# MESSAGE EVENT
# =====================================

@bot.event
async def on_message(message):
    if message.author.bot:
        return

    if message.guild:
        handled = await natural_command(message)

        if handled:
            return

        await moderate_message(message)

        # AI when bot is mentioned
        if bot.user and bot.user in message.mentions:
            if is_ai_allowed(message.guild.id, message.author.id):
                prompt = re.sub(
                    r"<@!?\d+>",
                    "",
                    message.content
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

    await bot.process_commands(message)


# =====================================
# AI SLASH COMMANDS
# =====================================

@bot.tree.command(name="ai", description="Ask the AI assistant")
@app_commands.describe(question="Your question for the AI")
async def ai_command(interaction: discord.Interaction, question: str):
    if not interaction.guild:
        await interaction.response.send_message(
            "This command only works inside a server."
        )
        return

    if not is_ai_allowed(interaction.guild.id, interaction.user.id):
        await interaction.response.send_message(
            "❌ You are not authorized to use the AI."
        )
        return

    await interaction.response.defer(thinking=True)

    answer = await ask_gemini(question)

    for start in range(0, len(answer), 1900):
        await interaction.followup.send(
            answer[start:start + 1900]
        )


@bot.tree.command(name="ai_allow", description="Allow a member to use AI")
async def ai_allow(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    if member.bot or member.id == OWNER_ID:
        await public_reply(interaction, "❌ Cannot add this member.")
        return

    db.execute(
        """
        INSERT OR IGNORE INTO ai_users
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
        interaction,
        f"✅ {member.mention} can now use AI."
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
        interaction,
        f"✅ AI access removed from {member.mention}."
    )


@bot.tree.command(name="ai_access", description="Show members allowed to use AI")
async def ai_access(interaction: discord.Interaction):
    if not await owner_only(interaction):
        return

    rows = db.execute(
        "SELECT user_id FROM ai_users WHERE guild_id=?",
        (interaction.guild.id,)
    ).fetchall()

    if not rows:
        await public_reply(interaction, "No members have AI access.")
        return

    mentions = "\n".join(f"<@{row[0]}>" for row in rows)

    await public_reply(
        interaction,
        f"🤖 **AI Authorized Members**\n{mentions}"
    )


# =====================================
# ADMIN AUTHORIZATION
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
        INSERT OR IGNORE INTO authorized_users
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
        interaction,
        f"✅ {member.mention} is now authorized to use Assistant Admin."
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
        interaction,
        f"✅ Admin access removed from {member.mention}."
    )


@bot.tree.command(name="authorized", description="Show authorized admin members")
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

    mentions = "\n".join(f"<@{row[0]}>" for row in rows)

    await public_reply(
        interaction,
        f"🛡️ **Authorized Admins**\n{mentions}"
    )


# =====================================
# WARNING COMMANDS
# =====================================

@bot.tree.command(name="warn", description="Warn a member")
async def warn_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await check_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot warn this member.")
        return

    result = await apply_warning(
        interaction.guild,
        member,
        interaction.user,
        reason
    )

    await public_reply(interaction, result)


@bot.tree.command(name="warnings", description="Check a member's warnings")
async def warnings_command(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await check_access(interaction):
        return

    rows = db.execute(
        """
        SELECT reason, created_at
        FROM warnings
        WHERE guild_id=? AND user_id=?
        ORDER BY id DESC
        LIMIT 20
        """,
        (interaction.guild.id, member.id)
    ).fetchall()

    count = get_warning_count(interaction.guild.id, member.id)

    if not rows:
        await public_reply(
            interaction,
            f"✅ {member.mention} has no warnings."
        )
        return

    details = "\n".join(
        f"• {reason} — {created_at}"
        for reason, created_at in rows
    )

    await public_reply(
        interaction,
        f"⚠️ **Warnings for {member}**: {count}/4\n{details}"
    )


@bot.tree.command(name="secondchance", description="Clear a member's warnings and timeout")
async def secondchance_command(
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


# =====================================
# MODERATION COMMANDS
# =====================================

@bot.tree.command(name="kick", description="Kick a member")
async def kick_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await check_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot kick this member.")
        return

    try:
        await member.kick(reason=reason)
        await public_reply(interaction, f"👢 {member} has been kicked.")
        await log_action(interaction.guild, f"👢 {member} kicked. Reason: {reason}")

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Kick Members permission.")


@bot.tree.command(name="ban", description="Ban a member")
async def ban_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await check_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot ban this member.")
        return

    try:
        await member.ban(reason=reason)
        await public_reply(interaction, f"🔨 {member} has been banned.")
        await log_action(interaction.guild, f"🔨 {member} banned. Reason: {reason}")

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Ban Members permission.")


@bot.tree.command(name="timeout", description="Timeout a member")
async def timeout_command(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str = "No reason provided"
):
    if not await check_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot timeout this member.")
        return

    try:
        await member.timeout(
            timedelta(minutes=minutes),
            reason=reason
        )

        await public_reply(
            interaction,
            f"🔇 {member.mention} timed out for {minutes} minutes."
        )

        await log_action(
            interaction.guild,
            f"🔇 {member.mention} timeout: {minutes} minutes. Reason: {reason}"
        )

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Moderate Members permission.")


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
async def untimeout_command(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await check_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot remove timeout for this member.")
        return

    try:
        await member.timeout(None, reason=f"Removed by {interaction.user}")
        await public_reply(interaction, f"✅ Timeout removed for {member.mention}.")

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Moderate Members permission.")


# =====================================
# PICTURE PERMISSION COMMANDS
# =====================================

@bot.tree.command(name="allowpicture", description="Allow a member to send pictures and files")
async def allowpicture(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await check_access(interaction):
        return

    db.execute(
        """
        INSERT OR IGNORE INTO picture_users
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
        interaction,
        f"🖼️ {member.mention} can now send pictures and files."
    )


@bot.tree.command(name="denypicture", description="Remove picture permission")
async def denypicture(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await check_access(interaction):
        return

    db.execute(
        "DELETE FROM picture_users WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    )
    db.commit()

    await public_reply(
        interaction,
        f"🚫 Picture permission removed from {member.mention}."
    )


# =====================================
# CHANNEL COMMANDS
# =====================================

@bot.tree.command(name="lock", description="Lock a channel")
async def lock_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel = None
):
    if not await check_access(interaction):
        return

    channel = channel or interaction.channel

    try:
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = False

        await channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite
        )

        await public_reply(interaction, f"🔒 {channel.mention} locked.")

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Manage Channels permission.")


@bot.tree.command(name="unlock", description="Unlock a channel")
async def unlock_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel = None
):
    if not await check_access(interaction):
        return

    channel = channel or interaction.channel

    try:
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = None

        await channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite
        )

        await public_reply(interaction, f"🔓 {channel.mention} unlocked.")

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Manage Channels permission.")


@bot.tree.command(name="announce", description="Send an announcement")
async def announce_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    message: str
):
    if not await check_access(interaction):
        return

    try:
        await channel.send(
            f"📢 **ANNOUNCEMENT**\n{message}"
        )

        await public_reply(
            interaction,
            f"✅ Announcement sent to {channel.mention}."
        )

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Send Messages permission.")


# =====================================
# READY EVENT
# =====================================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print("COMMAND SYNC ERROR:", repr(error))


@bot.event
async def on_error(event, *args, **kwargs):
    print("BOT EVENT ERROR:", event)


# =====================================
# START BOT
# =====================================

bot.run(TOKEN)
