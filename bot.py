import os
import re
import time
import sqlite3
import asyncio
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks
from openai import OpenAI

# ============================================================
# SZ AGENT - Discord moderation + AI assistant
# Python 3.10+ | discord.py 2.4+ | openai 1.0+
# ============================================================

TOKEN = os.getenv("DISCORD_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
AI_MODEL = os.getenv("AI_MODEL", "gpt-4.1-mini")

# Only this Discord username can use moderation commands.
AUTHORIZED_USERNAME = "adorable_armadillo_06327"

LOG_CHANNEL_NAME = "moderation-logs"
AI_CHANNEL_NAME = "ask-ai"

# Four warnings = 24-hour timeout.
WARNINGS_BEFORE_TIMEOUT = 4
AUTO_TIMEOUT_HOURS = 24

# Set BAD_WORDS in Railway Variables, comma-separated.
DEFAULT_BAD_WORDS = "samplebadword1,samplebadword2"
BAD_WORDS = {
    word.strip().casefold()
    for word in os.getenv("BAD_WORDS", DEFAULT_BAD_WORDS).split(",")
    if word.strip()
}

SPAM_MAX_MESSAGES = 6
SPAM_WINDOW_SECONDS = 8
SPAM_TIMEOUT_MINUTES = 5

DB_PATH = "sz_agent.sqlite3"

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing from Railway Variables.")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)
ai_client = OpenAI(api_key=OPENAI_KEY) if OPENAI_KEY else None

# (guild_id, channel_id, user_id) -> timestamps
spam_history = defaultdict(deque)

# Short-lived AI context, grouped by guild/channel/user.
ai_history = defaultdict(lambda: deque(maxlen=12))

# ============================================================
# DATABASE
# ============================================================

def db_connect():
    return sqlite3.connect(DB_PATH)

def init_db():
    with db_connect() as db:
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
            CREATE TABLE IF NOT EXISTS image_access (
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                expires_at REAL NOT NULL,
                previous_value INTEGER NOT NULL,
                PRIMARY KEY (guild_id, channel_id, user_id)
            )
        """)

def warning_count(guild_id, user_id):
    with db_connect() as db:
        row = db.execute(
            "SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)
        ).fetchone()
    return int(row[0])

def add_warning(guild_id, user_id, moderator_id, reason):
    with db_connect() as db:
        db.execute(
            """INSERT INTO warnings
               (guild_id, user_id, moderator_id, reason, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (guild_id, user_id, moderator_id, reason,
             datetime.now(timezone.utc).isoformat())
        )

def clear_warnings(guild_id, user_id):
    with db_connect() as db:
        db.execute(
            "DELETE FROM warnings WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)
        )

def save_image_access(guild_id, channel_id, user_id, expires_at, previous_value):
    with db_connect() as db:
        db.execute(
            """INSERT OR REPLACE INTO image_access
               (guild_id, channel_id, user_id, expires_at, previous_value)
               VALUES (?, ?, ?, ?, ?)""",
            (guild_id, channel_id, user_id, expires_at, previous_value)
        )

def remove_image_access(guild_id, channel_id, user_id):
    with db_connect() as db:
        db.execute(
            """DELETE FROM image_access
               WHERE guild_id=? AND channel_id=? AND user_id=?""",
            (guild_id, channel_id, user_id)
        )

def get_expired_image_access():
    with db_connect() as db:
        return db.execute(
            "SELECT guild_id, channel_id, user_id, previous_value "
            "FROM image_access WHERE expires_at <= ?",
            (time.time(),)
        ).fetchall()

init_db()

# ============================================================
# HELPERS
# ============================================================

def is_authorized(user):
    return getattr(user, "name", "").casefold() == AUTHORIZED_USERNAME.casefold()

async def get_log_channel(guild):
    if guild is None:
        return None
    channel = discord.utils.get(guild.text_channels, name=LOG_CHANNEL_NAME)
    return channel

async def public_log(guild, text):
    channel = await get_log_channel(guild)
    if channel:
        try:
            await channel.send(
                text[:1900],
                allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            pass

def safe_text(value, limit=900):
    value = discord.utils.escape_markdown(str(value or "(empty)"))
    value = value.replace("```", "`\u200b``")
    return value[:limit]

async def log_deleted_message(message, reason, moderator=None):
    if not message.guild:
        return
    author = f"{message.author} (`{message.author.id}`)"
    content = safe_text(message.content, 700)
    attachments = ", ".join(a.filename for a in message.attachments) or "None"
    moderator_text = str(moderator) if moderator else "Automatic filter"
    await public_log(
        message.guild,
        "**Message deleted**\n"
        f"**Author:** {author}\n"
        f"**Channel:** {message.channel.mention}\n"
        f"**Reason:** {safe_text(reason, 250)}\n"
        f"**Moderator/Filter:** {safe_text(moderator_text, 150)}\n"
        f"**Content:** {content}\n"
        f"**Attachments:** {safe_text(attachments, 250)}"
    )

async def command_public(ctx, text):
    if ctx.interaction:
        if ctx.interaction.response.is_done():
            await ctx.interaction.followup.send(text, ephemeral=False)
        else:
            await ctx.interaction.response.send_message(text, ephemeral=False)
    else:
        await ctx.send(text, allowed_mentions=discord.AllowedMentions.none())

async def authorized_check(ctx):
    if is_authorized(ctx.author):
        return True
    await command_public(ctx, "⛔ You are not authorized to use this command.")
    if ctx.guild:
        await public_log(
            ctx.guild,
            f"**Unauthorized command attempt:** {ctx.author} (`{ctx.author.id}`) "
            f"used `{ctx.command}` in {ctx.channel.mention}."
        )
    return False

def has_link(text):
    return bool(re.search(
        r"(https?://|www\.|discord\.gg/|discord\.com/invite/)",
        text,
        re.IGNORECASE
    ))

def contains_bad_word(text):
    lowered = text.casefold()
    return any(re.search(rf"(?<!\w){re.escape(word)}(?!\w)", lowered)
               for word in BAD_WORDS)

async def send_long_reply(message, content):
    content = (content or "I couldn't generate a response.").strip()
    chunks = [content[i:i + 1900] for i in range(0, len(content), 1900)]
    for index, chunk in enumerate(chunks):
        if index == 0:
            await message.reply(
                chunk,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none()
            )
        else:
            await message.channel.send(
                chunk,
                allowed_mentions=discord.AllowedMentions.none()
            )

async def ask_ai(message):
    if not ai_client:
        await message.reply(
            "AI is not configured yet. The server administrator needs to add "
            "`OPENAI_API_KEY` to Railway Variables.",
            mention_author=False
        )
        return

    key = (message.guild.id if message.guild else 0,
           message.channel.id, message.author.id)

    question = message.content
    if bot.user:
        question = question.replace(f"<@{bot.user.id}>", "")
        question = question.replace(f"<@!{bot.user.id}>", "")
    question = question.strip()

    if not question and message.reference:
        question = "Please continue helping me based on our conversation."

    history = ai_history[key]
    history.append({"role": "user", "content": question})

    system_prompt = (
        "You are SZ AGENT, a helpful Discord assistant. Answer normal questions "
        "across general knowledge, school subjects, writing, translation, and "
        "programming. Reply in the language the member uses (Filipino, Taglish, "
        "or English). Be clear, accurate, and friendly. If unsure, say so. "
        "Do not claim to perform Discord actions unless a bot command actually "
        "performed them. Keep answers suitable for a teen audience."
    )

    try:
        response = await asyncio.to_thread(
            ai_client.chat.completions.create,
            model=AI_MODEL,
            messages=[{"role": "system", "content": system_prompt}] + list(history),
            temperature=0.6,
            max_tokens=900
        )
        answer = response.choices[0].message.content or "I couldn't create an answer."
        history.append({"role": "assistant", "content": answer})
        await send_long_reply(message, answer)
        await public_log(
            message.guild,
            f"**AI used** by {message.author.mention} in {message.channel.mention}."
        )
    except Exception as exc:
        print("AI error:", repr(exc))
        await message.reply(
            "Sorry, nagkaroon ng error habang sumasagot ang AI. Pakisubukan ulit.",
            mention_author=False
        )

async def set_timeout(member, duration, reason):
    await member.timeout(duration, reason=reason)

# ============================================================
# MODERATION COMMANDS (prefix + slash hybrid)
# ============================================================

@bot.hybrid_command(name="help", description="Show SZ AGENT commands")
async def help_command(ctx):
    text = (
        "**SZ AGENT COMMANDS**\n"
        "`!clean <number>` — delete recent messages\n"
        "`!warn @member <reason>` — give a warning\n"
        "`!warnings @member` — view warning count\n"
        "`!secondchance @member` — clear warnings\n"
        "`!kick @member <reason>` — kick member\n"
        "`!ban @member <reason>` — ban member\n"
        "`!timeout @member <minutes> <reason>` — timeout\n"
        "`!untimeout @member` — remove timeout\n"
        "`!announce <message>` — send an announcement\n"
        "`!giverole @member @role` — give role\n"
        "`!removerole @member @role` — remove role\n"
        "`!roles` — list server roles\n"
        "`!imageaccess @member <minutes>` — temporarily allow image uploads\n"
        "`!revokeimage @member` — revoke image upload access\n\n"
        f"AI: mention the bot, reply to a bot message, or chat in `#{AI_CHANNEL_NAME}`.\n"
        f"Moderation commands are restricted to `{AUTHORIZED_USERNAME}`."
    )
    await command_public(ctx, text)

@bot.hybrid_command(name="clean", description="Delete recent messages")
async def clean(ctx, amount: int):
    if not await authorized_check(ctx):
        return
    if not ctx.guild or not isinstance(ctx.channel, discord.TextChannel):
        return await command_public(ctx, "This command can only be used in a server text channel.")
    if amount < 1 or amount > 100:
        return await command_public(ctx, "Choose a number from 1 to 100.")
    if not ctx.channel.permissions_for(ctx.guild.me).manage_messages:
        return await command_public(ctx, "The bot needs Manage Messages permission.")
    await command_public(ctx, f"🧹 Cleaning up to {amount} messages...")
    deleted = await ctx.channel.purge(limit=amount + 1, check=lambda m: not m.pinned)
    # Log the removed messages, excluding the command message.
    for msg in deleted:
        if ctx.message and msg.id == ctx.message.id:
            continue
        await log_deleted_message(msg, "Manual clean command", moderator=ctx.author)
    await public_log(ctx.guild, f"**Clean command:** {ctx.author} deleted {max(0, len(deleted)-1)} message(s) in {ctx.channel.mention}.")
    await ctx.channel.send(
        f"✅ Cleaned {max(0, len(deleted)-1)} message(s).",
        delete_after=8
    )

@bot.hybrid_command(name="warn", description="Warn a member")
async def warn(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    if not await authorized_check(ctx):
        return
    if member.bot:
        return await command_public(ctx, "Bots cannot be warned.")
    add_warning(ctx.guild.id, member.id, ctx.author.id, reason)
    count = warning_count(ctx.guild.id, member.id)
    await command_public(ctx, f"⚠️ {member.mention} has been warned. Total warnings: **{count}**. Reason: {reason}")
    await public_log(ctx.guild, f"**Warning:** {member} (`{member.id}`) warned by {ctx.author}. Reason: {safe_text(reason)}. Total: {count}.")
    if count >= WARNINGS_BEFORE_TIMEOUT:
        try:
            await set_timeout(
                member,
                timedelta(hours=AUTO_TIMEOUT_HOURS),
                f"Reached {WARNINGS_BEFORE_TIMEOUT} warnings"
            )
            await command_public(ctx, f"🔇 {member.mention} reached {WARNINGS_BEFORE_TIMEOUT} warnings and received a 24-hour timeout.")
            await public_log(ctx.guild, f"**Automatic timeout:** {member} received 24 hours after reaching {count} warnings.")
        except discord.Forbidden:
            await command_public(ctx, "⚠️ Warning saved, but I could not timeout the member. Check role hierarchy and Moderate Members permission.")
        except discord.HTTPException as exc:
            await command_public(ctx, f"Could not apply timeout: {safe_text(exc, 200)}")

@bot.hybrid_command(name="warnings", description="Check a member's warnings")
async def warnings(ctx, member: discord.Member):
    if not await authorized_check(ctx):
        return
    count = warning_count(ctx.guild.id, member.id)
    await command_public(ctx, f"📋 {member.mention} has **{count}** warning(s).")

@bot.hybrid_command(name="secondchance", description="Clear a member's warnings")
async def secondchance(ctx, member: discord.Member):
    if not await authorized_check(ctx):
        return
    clear_warnings(ctx.guild.id, member.id)
    await command_public(ctx, f"✅ Warnings cleared for {member.mention}.")
    await public_log(ctx.guild, f"**Second chance:** {ctx.author} cleared warnings for {member} (`{member.id}`).")

@bot.hybrid_command(name="kick", description="Kick a member")
async def kick(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    if not await authorized_check(ctx):
        return
    try:
        await member.kick(reason=f"{reason} | By {ctx.author}")
        await command_public(ctx, f"👢 Kicked **{member}**. Reason: {reason}")
        await public_log(ctx.guild, f"**Kick:** {member} (`{member.id}`) by {ctx.author}. Reason: {safe_text(reason)}")
    except discord.Forbidden:
        await command_public(ctx, "I cannot kick that member. Check my Kick Members permission and role hierarchy.")
    except discord.HTTPException as exc:
        await command_public(ctx, f"Kick failed: {safe_text(exc, 200)}")

@bot.hybrid_command(name="ban", description="Ban a member")
async def ban(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    if not await authorized_check(ctx):
        return
    try:
        await member.ban(reason=f"{reason} | By {ctx.author}")
        await command_public(ctx, f"🔨 Banned **{member}**. Reason: {reason}")
        await public_log(ctx.guild, f"**Ban:** {member} (`{member.id}`) by {ctx.author}. Reason: {safe_text(reason)}")
    except discord.Forbidden:
        await command_public(ctx, "I cannot ban that member. Check my Ban Members permission and role hierarchy.")
    except discord.HTTPException as exc:
        await command_public(ctx, f"Ban failed: {safe_text(exc, 200)}")

@bot.hybrid_command(name="timeout", description="Timeout a member")
async def timeout(ctx, member: discord.Member, minutes: int, *, reason: str = "No reason provided"):
    if not await authorized_check(ctx):
        return
    if minutes < 1 or minutes > 40320:
        return await command_public(ctx, "Timeout must be from 1 to 40320 minutes (28 days).")
    try:
        await member.timeout(timedelta(minutes=minutes), reason=f"{reason} | By {ctx.author}")
        await command_public(ctx, f"🔇 Timed out {member.mention} for {minutes} minute(s). Reason: {reason}")
        await public_log(ctx.guild, f"**Timeout:** {member} by {ctx.author}, {minutes} minute(s). Reason: {safe_text(reason)}")
    except discord.Forbidden:
        await command_public(ctx, "I cannot timeout that member. Check Moderate Members permission and role hierarchy.")
    except discord.HTTPException as exc:
        await command_public(ctx, f"Timeout failed: {safe_text(exc, 200)}")

@bot.hybrid_command(name="untimeout", description="Remove a member timeout")
async def untimeout(ctx, member: discord.Member):
    if not await authorized_check(ctx):
        return
    try:
        await member.timeout(None, reason=f"Timeout removed by {ctx.author}")
        await command_public(ctx, f"✅ Timeout removed for {member.mention}.")
        await public_log(ctx.guild, f"**Untimeout:** {member} by {ctx.author}.")
    except discord.Forbidden:
        await command_public(ctx, "I cannot remove that timeout. Check permissions and role hierarchy.")
    except discord.HTTPException as exc:
        await command_public(ctx, f"Untimeout failed: {safe_text(exc, 200)}")

@bot.hybrid_command(name="announce", description="Send a server announcement")
async def announce(ctx, *, message: str):
    if not await authorized_check(ctx):
        return
    await ctx.channel.send(
        f"📢 **ANNOUNCEMENT**\n{message}",
        allowed_mentions=discord.AllowedMentions.none()
    )
    await command_public(ctx, "✅ Announcement sent.")
    await public_log(ctx.guild, f"**Announcement sent** by {ctx.author} in {ctx.channel.mention}.")

@bot.hybrid_command(name="giverole", description="Give a role to a member")
async def giverole(ctx, member: discord.Member, role: discord.Role):
    if not await authorized_check(ctx):
        return
    try:
        await member.add_roles(role, reason=f"Given by {ctx.author}")
        await command_public(ctx, f"✅ Added {role.mention} to {member.mention}.")
        await public_log(ctx.guild, f"**Role added:** {role.name} to {member} by {ctx.author}.")
    except discord.Forbidden:
        await command_public(ctx, "I cannot give that role. Check Manage Roles and role hierarchy.")

@bot.hybrid_command(name="removerole", description="Remove a role from a member")
async def removerole(ctx, member: discord.Member, role: discord.Role):
    if not await authorized_check(ctx):
        return
    try:
        await member.remove_roles(role, reason=f"Removed by {ctx.author}")
        await command_public(ctx, f"✅ Removed {role.mention} from {member.mention}.")
        await public_log(ctx.guild, f"**Role removed:** {role.name} from {member} by {ctx.author}.")
    except discord.Forbidden:
        await command_public(ctx, "I cannot remove that role. Check Manage Roles and role hierarchy.")

@bot.hybrid_command(name="roles", description="List server roles")
async def roles(ctx):
    if not await authorized_check(ctx):
        return
    role_names = [r.mention for r in reversed(ctx.guild.roles) if not r.is_default()]
    text = ", ".join(role_names) if role_names else "No roles found."
    await command_public(ctx, f"**Server roles:**\n{text[:1700]}")

@bot.hybrid_command(name="imageaccess", description="Temporarily allow a member to upload images")
async def imageaccess(ctx, member: discord.Member, minutes: int = 10):
    if not await authorized_check(ctx):
        return
    if not isinstance(ctx.channel, discord.TextChannel):
        return await command_public(ctx, "Use this command in a text channel.")
    if minutes < 1 or minutes > 1440:
        return await command_public(ctx, "Choose 1 to 1440 minutes.")
    overwrite = ctx.channel.overwrites_for(member)
    old = overwrite.attach_files
    previous_value = -1 if old is None else (1 if old else 0)
    overwrite.attach_files = True
    try:
        await ctx.channel.set_permissions(member, overwrite=overwrite, reason=f"Temporary image access by {ctx.author}")
        save_image_access(
            ctx.guild.id, ctx.channel.id, member.id,
            time.time() + minutes * 60, previous_value
        )
        await command_public(ctx, f"🖼️ {member.mention} can upload images in this channel for {minutes} minute(s).")
        await public_log(ctx.guild, f"**Image access granted:** {member} in {ctx.channel.mention} for {minutes} minute(s), by {ctx.author}.")
    except discord.Forbidden:
        await command_public(ctx, "I need Manage Channels permission to change upload access.")

@bot.hybrid_command(name="revokeimage", description="Revoke temporary image upload access")
async def revokeimage(ctx, member: discord.Member):
    if not await authorized_check(ctx):
        return
    if not isinstance(ctx.channel, discord.TextChannel):
        return await command_public(ctx, "Use this command in a text channel.")
    overwrite = ctx.channel.overwrites_for(member)
    overwrite.attach_files = False
    try:
        await ctx.channel.set_permissions(member, overwrite=overwrite, reason=f"Image access revoked by {ctx.author}")
        remove_image_access(ctx.guild.id, ctx.channel.id, member.id)
        await command_public(ctx, f"🚫 Image upload access revoked for {member.mention} in this channel.")
        await public_log(ctx.guild, f"**Image access revoked:** {member} in {ctx.channel.mention}, by {ctx.author}.")
    except discord.Forbidden:
        await command_public(ctx, "I need Manage Channels permission to change upload access.")

# ============================================================
# AUTOMATIC EXPIRY OF TEMPORARY IMAGE ACCESS
# ============================================================

@tasks.loop(seconds=30)
async def expire_image_access():
    for guild_id, channel_id, user_id, previous_value in get_expired_image_access():
        guild = bot.get_guild(guild_id)
        if not guild:
            continue
        channel = guild.get_channel(channel_id)
        member = guild.get_member(user_id)
        if not isinstance(channel, discord.TextChannel) or not member:
            remove_image_access(guild_id, channel_id, user_id)
            continue
        try:
            overwrite = channel.overwrites_for(member)
            overwrite.attach_files = None if previous_value == -1 else bool(previous_value)
            await channel.set_permissions(member, overwrite=overwrite, reason="Temporary image access expired")
            remove_image_access(guild_id, channel_id, user_id)
            await public_log(guild, f"**Temporary image access expired** for {member} in {channel.mention}.")
        except discord.HTTPException:
            pass

@expire_image_access.before_loop
async def before_expiry():
    await bot.wait_until_ready()

# ============================================================
# MESSAGE EVENTS: FILTERS + AI
# ============================================================

@bot.event
async def on_message(message):
    if message.author.bot:
        return

    # Prefix commands are processed normally.
    await bot.process_commands(message)

    if not message.guild:
        return

    content = message.content or ""

    # Do not apply text filters to the authorized user's messages.
    if not is_authorized(message.author):
        if has_link(content):
            try:
                await message.delete()
                await log_deleted_message(message, "Links/invites are not allowed")
                await message.channel.send(
                    f"🚫 {message.author.mention}, links and Discord invites are not allowed here.",
                    delete_after=8,
                    allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.Forbidden:
                await public_log(message.guild, "⚠️ Link filter could not delete a message: missing Manage Messages permission.")
            return

        if contains_bad_word(content):
            try:
                await message.delete()
                await log_deleted_message(message, "Prohibited word filter")
                await message.channel.send(
                    f"⚠️ {message.author.mention}, please keep the chat respectful.",
                    delete_after=8,
                    allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.Forbidden:
                await public_log(message.guild, "⚠️ Word filter could not delete a message: missing Manage Messages permission.")
            return

        # Anti-spam: 6 messages within 8 seconds.
        spam_key = (message.guild.id, message.channel.id, message.author.id)
        now = time.monotonic()
        stamps = spam_history[spam_key]
        while stamps and now - stamps[0] > SPAM_WINDOW_SECONDS:
            stamps.popleft()
        stamps.append(now)

        if len(stamps) >= SPAM_MAX_MESSAGES:
            stamps.clear()
            try:
                await message.delete()
                await log_deleted_message(message, "Anti-spam: too many messages")
                member = message.author
                if isinstance(member, discord.Member) and not member.guild_permissions.manage_messages:
                    await member.timeout(
                        timedelta(minutes=SPAM_TIMEOUT_MINUTES),
                        reason="Automatic anti-spam timeout"
                    )
                    await public_log(
                        message.guild,
                        f"**Anti-spam timeout:** {member} received {SPAM_TIMEOUT_MINUTES} minutes."
                    )
                await message.channel.send(
                    f"⏳ {message.author.mention}, slow down. Anti-spam was triggered.",
                    delete_after=8,
                    allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.Forbidden:
                await public_log(message.guild, "⚠️ Anti-spam action failed: check Manage Messages and Moderate Members permissions.")
            return

    # AI triggers:
    # 1) Member mentions the bot.
    # 2) Member replies to a message written by the bot.
    # 3) Any message in #ask-ai (no mention required).
    mentioned = bot.user in message.mentions if bot.user else False
    replied_to_bot = False
    if message.reference and message.reference.message_id:
        referenced = message.reference.resolved
        if referenced is None:
            try:
                referenced = await message.channel.fetch_message(message.reference.message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                referenced = None
        replied_to_bot = bool(referenced and bot.user and referenced.author.id == bot.user.id)

    in_ai_channel = (
        isinstance(message.channel, discord.TextChannel)
        and message.channel.name.casefold() == AI_CHANNEL_NAME.casefold()
    )

    # Avoid AI responding to commands.
    is_prefix_command = content.startswith("!")
    if (mentioned or replied_to_bot or in_ai_channel) and not is_prefix_command:
        async with message.channel.typing():
            await ask_ai(message)

# ============================================================
# EVENTS + ERROR HANDLING
# ============================================================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")
    print("SZ AGENT is online.")
    if not expire_image_access.is_running():
        expire_image_access.start()
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as exc:
        print("Slash command sync error:", repr(exc))

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.MissingRequiredArgument):
        await command_public(ctx, f"Missing argument: `{error.param.name}`. Use `!help` for command examples.")
        return
    if isinstance(error, commands.BadArgument):
        await command_public(ctx, "Invalid member, role, or number. Please check your command.")
        return
    if isinstance(error, commands.NoPrivateMessage):
        await command_public(ctx, "This command can only be used in a server.")
        return
    print("Command error:", repr(error))
    try:
        await command_public(ctx, "Something went wrong while running that command.")
    except Exception:
        pass

bot.run(TOKEN)
