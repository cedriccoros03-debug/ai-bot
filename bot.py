
import os
import re
import time
import sqlite3
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord.ext import commands
from discord import app_commands


# =====================================
# CONFIG
# =====================================

TOKEN = os.getenv("DISCORD_TOKEN")
OWNER_ID = int(os.getenv("OWNER_USER_ID", "0"))
DATABASE_PATH = os.getenv("DATABASE_PATH", "sz_admin.sqlite3")
LOG_CHANNEL_NAME = os.getenv("LOG_CHANNEL_NAME", "moderation-logs")

BAD_WORDS = [
    word.strip().lower()
    for word in os.getenv("BAD_WORDS", "").split(",")
    if word.strip()
]

ALLOWED_LINK_DOMAINS = [
    domain.strip().lower()
    for domain in os.getenv("ALLOWED_LINK_DOMAINS", "").split(",")
    if domain.strip()
]

if not TOKEN or not OWNER_ID:
    raise RuntimeError("Set DISCORD_TOKEN and OWNER_USER_ID in Railway Variables.")


# =====================================
# DATABASE
# =====================================

db = sqlite3.connect(DATABASE_PATH)
db.execute("PRAGMA journal_mode=WAL")

db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS authorized_users (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    added_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS picture_users (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    added_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
)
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


async def check_access(interaction):
    if not interaction.guild:
        await interaction.response.send_message(
            "This command only works inside a server.",
            ephemeral=False
        )
        return False

    if not is_authorized(interaction.guild.id, interaction.user.id):
        await interaction.response.send_message(
            "❌ You are not authorized to use Assistant Admin.",
            ephemeral=False
        )
        return False

    return True


async def owner_only(interaction):
    if not is_owner(interaction.user):
        await interaction.response.send_message(
            "❌ Only the bot owner can manage authorized users.",
            ephemeral=False
        )
        return False
    return True


async def public_reply(interaction, content):
    if interaction.response.is_done():
        await interaction.followup.send(content, ephemeral=False)
    else:
        await interaction.response.send_message(content, ephemeral=False)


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
    result = db.execute(
        "SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()
    return result[0]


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


def is_discord_invite(text):
    return bool(re.search(
        r"(discord\.gg/|discord\.com/invite/|discordapp\.com/invite/)",
        text,
        re.IGNORECASE
    ))


def is_blocked_link(text):
    urls = re.findall(r"https?://[^\s<>]+", text, re.IGNORECASE)

    for url in urls:
        if is_discord_invite(url):
            return True

        if not ALLOWED_LINK_DOMAINS:
            return True

        match = re.search(r"https?://([^/:?#]+)", url, re.IGNORECASE)
        if match:
            domain = match.group(1).lower()
            allowed = any(
                domain == item or domain.endswith("." + item)
                for item in ALLOWED_LINK_DOMAINS
            )
            if not allowed:
                return True

    return False


def has_bad_word(text):
    lowered = text.lower()
    return any(
        re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", lowered)
        for word in BAD_WORDS
    )


async def moderate_message(message):
    if not message.guild or message.author.bot:
        return

    # Attachment permission
    if message.attachments and not picture_allowed(
        message.guild.id, message.author.id
    ):
        try:
            await message.delete()
            await message.channel.send(
                f"🚫 {message.author.mention}, you cannot send pictures/files here.",
                delete_after=6
            )
            await log_action(
                message.guild,
                f"🖼️ Unauthorized attachment removed from {message.author.mention}."
            )
        except discord.HTTPException:
            pass
        return

    # Links and Discord invites
    if is_blocked_link(message.content):
        try:
            await message.delete()
            await message.channel.send(
                f"🚫 {message.author.mention}, links and invites are not allowed.",
                delete_after=6
            )
            await log_action(
                message.guild,
                f"🔗 Blocked link removed from {message.author.mention}."
            )
        except discord.HTTPException:
            pass
        return

    # Forwarded messages
    if getattr(message, "message_snapshots", None):
        try:
            await message.delete()
            await message.channel.send(
                f"🚫 {message.author.mention}, forwarded messages are not allowed.",
                delete_after=6
            )
            await log_action(
                message.guild,
                f"↪️ Forwarded message removed from {message.author.mention}."
            )
        except discord.HTTPException:
            pass
        return

    # Bad words
    if has_bad_word(message.content):
        try:
            await message.delete()
            await message.channel.send(
                f"⚠️ {message.author.mention}, please follow the server rules.",
                delete_after=6
            )
            await log_action(
                message.guild,
                f"🚫 Prohibited language removed from {message.author.mention}."
            )
        except discord.HTTPException:
            pass
        return

    # Spam: 3 messages within 8 seconds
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
            await message.channel.send(
                f"🚨 {message.author.mention}, spam detected.\n{result}",
                delete_after=12
            )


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
            message.guild, member, message.author, "Warning from Assistant Admin"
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
                await member.kick(reason=f"Assistant Admin by {message.author}")
                result = f"👢 {member} has been kicked."
            else:
                await member.ban(reason=f"Assistant Admin by {message.author}")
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
            if message.channel_mentions
            else message.channel
        )

        try:
            overwrite = channel.overwrites_for(message.guild.default_role)
            overwrite.send_messages = False if command == "lock" else None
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
            if message.channel_mentions
            else message.channel
        )

        if not announcement.strip():
            await message.channel.send("❌ Announcement cannot be empty.")
            return True

        try:
            await target.send(f"📢 **ANNOUNCEMENT**\n{announcement.strip()}")
            await message.channel.send(f"✅ Announcement sent to {target.mention}.")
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

    await bot.process_commands(message)


# =====================================
# AUTHORIZATION SLASH COMMANDS
# Owner only
# =====================================

@bot.tree.command(name="authorize", description="Give a member access to Assistant Admin")
async def authorize(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    if member.bot or member.id == OWNER_ID:
        await public_reply(interaction, "❌ This member cannot be added.")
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


@bot.tree.command(name="unauthorize", description="Remove a member's bot access")
async def unauthorize(interaction: discord.Interaction, member: discord.Member):
    if not await owner_only(interaction):
        return

    if member.id == OWNER_ID:
        await public_reply(interaction, "❌ You cannot remove the owner.")
        return

    db.execute(
        "DELETE FROM authorized_users WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    )
    db.commit()

    await public_reply(
        interaction,
        f"🚫 {member.mention} no longer has Assistant Admin access."
    )


@bot.tree.command(name="authorized", description="List authorized users")
async def authorized(interaction: discord.Interaction):
    if not await owner_only(interaction):
        return

    rows = db.execute(
        "SELECT user_id FROM authorized_users WHERE guild_id=?",
        (interaction.guild.id,)
    ).fetchall()

    lines = [f"👑 <@{OWNER_ID}> — Owner"]
    lines += [f"✅ <@{row[0]}>" for row in rows]

    await public_reply(
        interaction,
        "**AUTHORIZED USERS**\n" + "\n".join(lines)
    )


# =====================================
# MODERATION SLASH COMMANDS
# =====================================

@bot.tree.command(name="warn", description="Warn a member")
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str = "Warning"):
    if not await check_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot warn this member.")
        return

    result = await apply_warning(
        interaction.guild, member, interaction.user, reason
    )
    await public_reply(interaction, result)


@bot.tree.command(name="warnings", description="Check a member's warnings")
async def warnings(interaction: discord.Interaction, member: discord.Member):
    if not await check_access(interaction):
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
    ) or "No warning records."

    await public_reply(
        interaction,
        f"⚠️ **Warnings for {member.mention}: {count}**\n{details}"
    )


@bot.tree.command(name="secondchance", description="Clear warnings and remove timeout")
async def secondchance(interaction: discord.Interaction, member: discord.Member):
    if not is_owner(interaction.user):
        await public_reply(interaction, "❌ Owner-only command.")
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot modify this member.")
        return

    clear_warnings(interaction.guild.id, member.id)

    try:
        await member.timeout(None, reason="Second chance")
    except discord.Forbidden:
        await public_reply(interaction, "⚠️ Warnings cleared, but timeout could not be removed.")
        return

    await public_reply(
        interaction,
        f"💜 {member.mention} received a second chance. Warnings cleared."
    )


@bot.tree.command(name="kick", description="Kick a member")
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await check_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot kick this member.")
        return

    try:
        await member.kick(reason=reason)
        await public_reply(interaction, f"👢 {member} was kicked. Reason: {reason}")
        await log_action(interaction.guild, f"👢 {member} kicked by {interaction.user.mention}.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Kick Members permission or role hierarchy is too low.")


@bot.tree.command(name="ban", description="Ban a member")
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await check_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot ban this member.")
        return

    try:
        await member.ban(reason=reason)
        await public_reply(interaction, f"🔨 {member} was banned. Reason: {reason}")
        await log_action(interaction.guild, f"🔨 {member} banned by {interaction.user.mention}.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Ban Members permission or role hierarchy is too low.")


@bot.tree.command(name="timeout", description="Timeout a member")
async def timeout_member(interaction: discord.Interaction, member: discord.Member, minutes: int = 60, reason: str = "No reason provided"):
    if not await check_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot timeout this member.")
        return

    minutes = max(1, min(minutes, 40320))

    try:
        await member.timeout(timedelta(minutes=minutes), reason=reason)
        await public_reply(
            interaction,
            f"🔇 {member.mention} timed out for {minutes} minutes. Reason: {reason}"
        )
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Moderate Members permission.")


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    if not await check_access(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await public_reply(interaction, "❌ Cannot modify this member.")
        return

    try:
        await member.timeout(None, reason=f"Timeout removed by {interaction.user}")
        await public_reply(interaction, f"🔊 Timeout removed for {member.mention}.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Moderate Members permission.")


# =====================================
# CLEAN COMMAND
# =====================================

@bot.tree.command(name="clean", description="Delete recent messages")
async def clean(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    if not await check_access(interaction):
        return

    if not interaction.channel or not hasattr(interaction.channel, "purge"):
        await public_reply(interaction, "❌ This channel cannot be cleaned.")
        return

    try:
        deleted = await interaction.channel.purge(
            limit=amount,
            check=lambda msg: not msg.pinned
        )
        await public_reply(
            interaction,
            f"🧹 Deleted **{len(deleted)}** messages. Pinned messages were kept."
        )
    except discord.Forbidden:
        await public_reply(interaction, "❌ Bot needs Manage Messages permission.")
    except discord.HTTPException:
        await public_reply(interaction, "❌ Could not clean this channel.")


# =====================================
# CHANNEL COMMANDS
# =====================================

@bot.tree.command(name="lock", description="Lock a text channel")
async def lock(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not await check_access(interaction):
        return

    channel = channel or interaction.channel

    try:
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = False
        await channel.set_permissions(interaction.guild.default_role, overwrite=overwrite)
        await public_reply(interaction, f"🔒 {channel.mention} has been locked.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Manage Channels permission.")


@bot.tree.command(name="unlock", description="Unlock a text channel")
async def unlock(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if not await check_access(interaction):
        return

    channel = channel or interaction.channel

    try:
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = None
        await channel.set_permissions(interaction.guild.default_role, overwrite=overwrite)
        await public_reply(interaction, f"🔓 {channel.mention} has been unlocked.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Manage Channels permission.")


@bot.tree.command(name="announce", description="Send a server announcement")
async def announce(interaction: discord.Interaction, channel: discord.TextChannel, message: str):
    if not await check_access(interaction):
        return

    try:
        await channel.send(f"📢 **ANNOUNCEMENT**\n{message}")
        await public_reply(interaction, f"✅ Announcement sent to {channel.mention}.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ Bot needs Send Messages permission in that channel.")


# =====================================
# PICTURE ACCESS COMMANDS
# =====================================

@bot.tree.command(name="allowpicture", description="Allow a member to send pictures/files")
async def allowpicture(interaction: discord.Interaction, member: discord.Member):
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

    await public_reply(interaction, f"🖼️ {member.mention} can now send pictures/files.")


@bot.tree.command(name="denypicture", description="Remove a member's picture permission")
async def denypicture(interaction: discord.Interaction, member: discord.Member):
    if not await check_access(interaction):
        return

    db.execute(
        "DELETE FROM picture_users WHERE guild_id=? AND user_id=?",
        (interaction.guild.id, member.id)
    )
    db.commit()

    await public_reply(interaction, f"🚫 Picture permission removed for {member.mention}.")


# =====================================
# STARTUP
# =====================================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} ({bot.user.id})")

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print(f"Slash command sync failed: {error}")


bot.run(TOKEN)
