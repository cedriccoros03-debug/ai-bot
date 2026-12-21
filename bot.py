
import os
import re
import time
import sqlite3
import asyncio
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks
from discord import app_commands
from openai import OpenAI


# ==================================================
# SETTINGS
# ==================================================

TOKEN = os.getenv("DISCORD_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
AI_MODEL = os.getenv("AI_MODEL", "gpt-4.1-mini")

# Username na pinayagan sa admin commands
AUTHORIZED_USERNAME = "adorable_armadillo_06327"

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing!")

ai = OpenAI(api_key=OPENAI_KEY) if OPENAI_KEY else None

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(
    command_prefix=commands.when_mentioned,
    intents=intents,
    help_command=None
)

DB = "sz_agent.sqlite3"

BAD_WORDS = [
    word.strip().casefold()
    for word in os.getenv("BAD_WORDS", "").split(",")
    if word.strip()
]

URL_PATTERN = re.compile(
    r"(?i)(https?://|www\.|discord\.gg/|"
    r"discord(?:app)?\.com/invite/|"
    r"\b[a-z0-9-]+\.(?:com|net|org|gg|io|dev|app|xyz|ph|"
    r"site|online|info|co|me|tv|link|cloud|github|pages)\b)"
)

spam_messages = defaultdict(deque)
startup_done = False


# ==================================================
# DATABASE
# ==================================================

def db_connect():
    return sqlite3.connect(DB)


def setup_db():
    with db_connect() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS warnings (
                guild_id INTEGER,
                user_id INTEGER,
                count INTEGER DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS image_access (
                guild_id INTEGER,
                channel_id INTEGER,
                user_id INTEGER,
                expires REAL,
                original_attach TEXT,
                PRIMARY KEY (guild_id, channel_id, user_id)
            )
        """)


def get_warnings(guild_id, user_id):
    with db_connect() as con:
        row = con.execute(
            "SELECT count FROM warnings WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)
        ).fetchone()

    return row[0] if row else 0


def clear_warnings(guild_id, user_id):
    with db_connect() as con:
        con.execute(
            "DELETE FROM warnings WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)
        )


# ==================================================
# AUTHORIZATION
# ==================================================

def authorized(user):
    return (
        str(user.name).casefold()
        == AUTHORIZED_USERNAME.casefold()
    )


async def public_log(guild, message):
    if not guild:
        return

    channel = discord.utils.get(
        guild.text_channels,
        name="moderation-logs"
    )

    if channel:
        try:
            await channel.send(
                message,
                allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            pass


def prefix_authorized():
    async def predicate(ctx):
        if not authorized(ctx.author):
            await public_log(
                ctx.guild,
                f"⛔ **Unauthorized command attempt**\n"
                f"User: {ctx.author.mention}\n"
                f"Command: `{ctx.message.content[:150]}`"
            )
            await ctx.reply(
                "❌ Script Zone account only.",
                mention_author=False
            )
            return False

        return True

    return commands.check(predicate)


def slash_authorized():
    async def predicate(interaction):
        if not interaction.guild or not authorized(interaction.user):
            if interaction.guild:
                await public_log(
                    interaction.guild,
                    f"⛔ **Unauthorized slash command attempt**\n"
                    f"User: {interaction.user.mention}\n"
                    f"Command: `/{interaction.command.name if interaction.command else 'unknown'}`"
                )
            return False

        return True

    return app_commands.check(predicate)


# ==================================================
# MODERATION HELPERS
# ==================================================

async def warn_member(member, reason):
    guild = member.guild

    with db_connect() as con:
        con.execute("""
            INSERT INTO warnings (guild_id, user_id, count)
            VALUES (?, ?, 1)
            ON CONFLICT(guild_id, user_id)
            DO UPDATE SET count = count + 1
        """, (guild.id, member.id))

    count = get_warnings(guild.id, member.id)

    await public_log(
        guild,
        f"⚠️ **Warning issued**\n"
        f"Member: {member.mention}\n"
        f"Reason: {reason}\n"
        f"Warnings: **{count}/4**"
    )

    if count == 4:
        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached 4 warnings"
            )

            await public_log(
                guild,
                f"⏳ **Automatic 24-hour timeout**\n"
                f"Member: {member.mention}\n"
                f"Reason: Reached 4 warnings"
            )
        except discord.HTTPException as error:
            await public_log(
                guild,
                f"❌ Could not timeout {member.mention}: `{error}`"
            )

    return count


async def bot_can_manage(member):
    me = member.guild.me

    if not me:
        return False

    return (
        member.id != member.guild.owner_id
        and member.top_role < me.top_role
        and member.id != me.id
    )


async def check_role(role, guild):
    me = guild.me

    return (
        role != guild.default_role
        and not role.managed
        and me is not None
        and role < me.top_role
    )


def original_permission_text(value):
    if value is None:
        return "none"
    return "true" if value else "false"


def permission_from_text(value):
    if value == "none":
        return None
    return value == "true"


async def restore_image_access(guild, channel, member):
    with db_connect() as con:
        row = con.execute("""
            SELECT original_attach FROM image_access
            WHERE guild_id=? AND channel_id=? AND user_id=?
        """, (guild.id, channel.id, member.id)).fetchone()

        if not row:
            return False

        original = permission_from_text(row[0])

        overwrite = channel.overwrites_for(member)
        overwrite.attach_files = original

        try:
            await channel.set_permissions(
                member,
                overwrite=overwrite,
                reason="Temporary image access expired"
            )
        except discord.HTTPException:
            return False

        con.execute("""
            DELETE FROM image_access
            WHERE guild_id=? AND channel_id=? AND user_id=?
        """, (guild.id, channel.id, member.id))

    await public_log(
        guild,
        f"🖼️ **Temporary image access expired**\n"
        f"Member: {member.mention}\n"
        f"Channel: {channel.mention}"
    )

    return True


# ==================================================
# TEMPORARY IMAGE ACCESS EXPIRY
# ==================================================

@tasks.loop(seconds=15)
async def check_image_expiry():
    now = time.time()

    with db_connect() as con:
        rows = con.execute("""
            SELECT guild_id, channel_id, user_id
            FROM image_access
            WHERE expires <= ?
        """, (now,)).fetchall()

    for guild_id, channel_id, user_id in rows:
        guild = bot.get_guild(guild_id)

        if not guild:
            continue

        channel = guild.get_channel(channel_id)
        member = guild.get_member(user_id)

        if channel and member:
            await restore_image_access(guild, channel, member)


@check_image_expiry.before_loop
async def before_image_expiry():
    await bot.wait_until_ready()


# ==================================================
# EVENTS
# ==================================================

@bot.event
async def on_ready():
    global startup_done

    setup_db()

    if not startup_done:
        startup_done = True

        if not check_image_expiry.is_running():
            check_image_expiry.start()

        try:
            synced = await bot.tree.sync()
            print(f"Synced {len(synced)} slash commands.")
        except Exception as error:
            print("Slash sync error:", error)

    print(f"Logged in as {bot.user}")


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    # Process mention commands first
    await bot.process_commands(message)

    # Script Zone account is exempt from automatic filters
    if authorized(message.author):
        return

    content = message.content.casefold()

    # Link filter
    if URL_PATTERN.search(message.content):
        try:
            await message.delete()
        except discord.HTTPException:
            pass

        await public_log(
            message.guild,
            f"🔗 **Link removed**\n"
            f"Member: {message.author.mention}\n"
            f"Channel: {message.channel.mention}"
        )

        await warn_member(message.author, "Posting a link")
        return

    # Bad word filter
    found_bad_word = any(
        re.search(
            r"(?<!\w)" + re.escape(word) + r"(?!\w)",
            content
        )
        for word in BAD_WORDS
    )

    if found_bad_word:
        try:
            await message.delete()
        except discord.HTTPException:
            pass

        await public_log(
            message.guild,
            f"🚫 **Prohibited language removed**\n"
            f"Member: {message.author.mention}\n"
            f"Channel: {message.channel.mention}"
        )

        await warn_member(
            message.author,
            "Using prohibited language"
        )
        return

    # Anti-spam: 3 messages within 8 seconds
    now = time.time()
    key = (message.guild.id, message.author.id)

    queue = spam_messages[key]
    queue.append((now, message))

    while queue and now - queue[0][0] > 8:
        queue.popleft()

    if len(queue) >= 3:
        messages_to_delete = list(queue)
        queue.clear()

        deleted = 0

        for _, msg in messages_to_delete:
            try:
                await msg.delete()
                deleted += 1
            except discord.HTTPException:
                pass

        await public_log(
            message.guild,
            f"🚨 **Anti-spam activated**\n"
            f"Member: {message.author.mention}\n"
            f"Channel: {message.channel.mention}\n"
            f"Messages removed: **{deleted}**"
        )

        await warn_member(message.author, "Repeated messages")
        return

    # AI works when someone mentions the bot
    if bot.user and bot.user in message.mentions and ai:
        question = message.content.replace(
            f"<@{bot.user.id}>", ""
        ).replace(
            f"<@!{bot.user.id}>", ""
        ).strip()

        if not question:
            return

        try:
            response = await asyncio.to_thread(
                ai.chat.completions.create,
                model=AI_MODEL,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are SCRIPT ZONE AGENT, a helpful "
                            "Discord server assistant. Reply naturally, "
                            "use the language the member uses, and keep "
                            "answers clear and friendly. Never claim to "
                            "perform moderation actions yourself."
                        )
                    },
                    {
                        "role": "user",
                        "content": question[:4000]
                    }
                ],
                max_tokens=500
            )

            answer = response.choices[0].message.content or "No response."

            await message.reply(
                answer[:1900],
                mention_author=False
            )

            await public_log(
                message.guild,
                f"🤖 **AI assistant used**\n"
                f"Member: {message.author.mention}\n"
                f"Channel: {message.channel.mention}\n"
                f"Note: AI replied. Message content is not logged."
            )

        except Exception as error:
            print("AI error:", error)
            await message.reply(
                "❌ AI is temporarily unavailable.",
                mention_author=False
            )


# ==================================================
# HELP
# ==================================================

HELP_TEXT = """
**『🤖』SCRIPT ZONE AGENT COMMANDS**

**Moderation**
`@Bot clean 10`
`@Bot kick @member reason`
`@Bot ban @member reason`
`@Bot timeout @member 10m reason`
`@Bot untimeout @member`
`@Bot warnings @member`
`@Bot secondchance @member`

**Roles**
`@Bot giverole @member @role`
`@Bot removerole @member @role`
`@Bot roles @member`

**Other**
`@Bot announce message`
`@Bot imageaccess @member #channel 10m`
`@Bot revokeimage @member #channel`

**AI**
Mention the bot and ask a question.

Slash commands are also available using `/`.
"""


@bot.command(name="help")
@prefix_authorized()
async def help_command(ctx):
    await ctx.reply(HELP_TEXT, mention_author=False)
    await public_log(
        ctx.guild,
        f"📖 **Help command used** by {ctx.author.mention}"
    )


# ==================================================
# PREFIX MODERATION COMMANDS
# ==================================================

@bot.command(name="clean")
@prefix_authorized()
async def clean(ctx, amount: int):
    if amount < 1 or amount > 100:
        return await ctx.reply("Use a number from 1 to 100.")

    deleted = await ctx.channel.purge(limit=amount + 1)
    count = max(0, len(deleted) - 1)

    await public_log(
        ctx.guild,
        f"🧹 **Clean command**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Channel: {ctx.channel.mention}\n"
        f"Deleted: **{count} messages**"
    )


@bot.command(name="kick")
@prefix_authorized()
async def kick(ctx, member: discord.Member, *, reason="No reason provided"):
    if not await bot_can_manage(member):
        return await ctx.reply("❌ I cannot manage that member.")

    await member.kick(reason=reason)

    await public_log(
        ctx.guild,
        f"👢 **Member kicked**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Member: {member.mention}\n"
        f"Reason: {reason}"
    )

    await ctx.reply(f"✅ Kicked {member}.")


@bot.command(name="ban")
@prefix_authorized()
async def ban(ctx, member: discord.Member, *, reason="No reason provided"):
    if not await bot_can_manage(member):
        return await ctx.reply("❌ I cannot manage that member.")

    await member.ban(reason=reason)

    await public_log(
        ctx.guild,
        f"🔨 **Member banned**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Member: {member.mention}\n"
        f"Reason: {reason}"
    )

    await ctx.reply(f"✅ Banned {member}.")


@bot.command(name="timeout")
@prefix_authorized()
async def timeout(ctx, member: discord.Member, duration: str, *, reason="No reason provided"):
    if not await bot_can_manage(member):
        return await ctx.reply("❌ I cannot manage that member.")

    match = re.fullmatch(r"(\d+)(s|m|h|d)", duration.lower())

    if not match:
        return await ctx.reply("Use duration like `10m`, `2h`, or `1d`.")

    number = int(match.group(1))
    unit = match.group(2)

    seconds = number * {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400
    }[unit]

    if seconds < 1 or seconds > 28 * 86400:
        return await ctx.reply("Duration must be between 1 second and 28 days.")

    await member.timeout(
        timedelta(seconds=seconds),
        reason=reason
    )

    await public_log(
        ctx.guild,
        f"⏳ **Member timed out**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Member: {member.mention}\n"
        f"Duration: {duration}\n"
        f"Reason: {reason}"
    )

    await ctx.reply(f"✅ Timed out {member} for {duration}.")


@bot.command(name="untimeout")
@prefix_authorized()
async def untimeout(ctx, member: discord.Member):
    if not await bot_can_manage(member):
        return await ctx.reply("❌ I cannot manage that member.")

    await member.timeout(None, reason="Timeout removed by Script Zone")

    await public_log(
        ctx.guild,
        f"🔓 **Timeout removed**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Member: {member.mention}"
    )

    await ctx.reply(f"✅ Timeout removed for {member}.")


@bot.command(name="warnings")
@prefix_authorized()
async def warnings(ctx, member: discord.Member):
    count = get_warnings(ctx.guild.id, member.id)

    await ctx.reply(f"⚠️ {member.mention} has **{count}/4** warnings.")

    await public_log(
        ctx.guild,
        f"📋 **Warnings checked**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Member: {member.mention}\n"
        f"Warnings: **{count}/4**"
    )


@bot.command(name="secondchance")
@prefix_authorized()
async def secondchance(ctx, member: discord.Member):
    clear_warnings(ctx.guild.id, member.id)

    if await bot_can_manage(member):
        try:
            await member.timeout(None, reason="Second chance")
        except discord.HTTPException:
            pass

    await public_log(
        ctx.guild,
        f"💜 **Second chance granted**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Member: {member.mention}\n"
        f"Warnings reset to zero."
    )

    await ctx.reply(f"💜 Second chance granted to {member}.")


@bot.command(name="announce")
@prefix_authorized()
async def announce(ctx, *, text):
    await ctx.channel.send(
        f"📢 **ANNOUNCEMENT**\n{text}",
        allowed_mentions=discord.AllowedMentions.none()
    )

    await public_log(
        ctx.guild,
        f"📢 **Announcement sent**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Channel: {ctx.channel.mention}"
    )


# ==================================================
# ROLE COMMANDS
# ==================================================

@bot.command(name="giverole")
@prefix_authorized()
async def giverole(ctx, member: discord.Member, role: discord.Role):
    if not await check_role(role, ctx.guild):
        return await ctx.reply("❌ I cannot assign that role.")

    await member.add_roles(role, reason="Script Zone role command")

    await public_log(
        ctx.guild,
        f"🎭 **Role added**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Member: {member.mention}\n"
        f"Role: {role.mention}"
    )

    await ctx.reply(f"✅ Added {role.mention} to {member.mention}.")


@bot.command(name="removerole")
@prefix_authorized()
async def removerole(ctx, member: discord.Member, role: discord.Role):
    if not await check_role(role, ctx.guild):
        return await ctx.reply("❌ I cannot remove that role.")

    await member.remove_roles(role, reason="Script Zone role command")

    await public_log(
        ctx.guild,
        f"🎭 **Role removed**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Member: {member.mention}\n"
        f"Role: {role.mention}"
    )

    await ctx.reply(f"✅ Removed {role.mention} from {member.mention}.")


@bot.command(name="roles")
@prefix_authorized()
async def roles(ctx, member: discord.Member):
    role_list = [
        role.mention
        for role in member.roles
        if role != ctx.guild.default_role
    ]

    result = ", ".join(role_list) if role_list else "No roles."

    await ctx.reply(
        f"🎭 Roles of {member.mention}:\n{result}",
        allowed_mentions=discord.AllowedMentions.none()
    )

    await public_log(
        ctx.guild,
        f"🎭 **Member roles viewed**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Member: {member.mention}"
    )


# ==================================================
# TEMPORARY IMAGE ACCESS
# ==================================================

@bot.command(name="imageaccess")
@prefix_authorized()
async def imageaccess(ctx, member: discord.Member, channel: discord.TextChannel, duration: str):
    match = re.fullmatch(r"(\d+)(m|h|d)", duration.lower())

    if not match:
        return await ctx.reply("Use duration like `10m`, `2h`, or `1d`.")

    number = int(match.group(1))
    seconds = number * {
        "m": 60,
        "h": 3600,
        "d": 86400
    }[match.group(2)]

    if seconds < 60 or seconds > 7 * 86400:
        return await ctx.reply("Duration must be from 1 minute to 7 days.")

    overwrite = channel.overwrites_for(member)

    with db_connect() as con:
        existing = con.execute("""
            SELECT original_attach FROM image_access
            WHERE guild_id=? AND channel_id=? AND user_id=?
        """, (ctx.guild.id, channel.id, member.id)).fetchone()

        original = (
            existing[0]
            if existing
            else original_permission_text(overwrite.attach_files)
        )

        overwrite.attach_files = True
        await channel.set_permissions(
            member,
            overwrite=overwrite,
            reason="Temporary image access"
        )

        con.execute("""
            INSERT OR REPLACE INTO image_access
            (guild_id, channel_id, user_id, expires, original_attach)
            VALUES (?, ?, ?, ?, ?)
        """, (
            ctx.guild.id,
            channel.id,
            member.id,
            time.time() + seconds,
            original
        ))

    await public_log(
        ctx.guild,
        f"🖼️ **Temporary image access granted**\n"
        f"Moderator: {ctx.author.mention}\n"
        f"Member: {member.mention}\n"
        f"Channel: {channel.mention}\n"
        f"Duration: {duration}"
    )

    await ctx.reply(f"✅ Image access granted to {member.mention} in {channel.mention}.")


@bot.command(name="revokeimage")
@prefix_authorized()
async def revokeimage(ctx, member: discord.Member, channel: discord.TextChannel):
    restored = await restore_image_access(ctx.guild, channel, member)

    if restored:
        await ctx.reply("✅ Image access revoked and previous permission restored.")
    else:
        await ctx.reply("❌ No temporary image access record found.")


# ==================================================
# SLASH COMMANDS
# ==================================================

@bot.tree.command(name="clean", description="Delete messages")
@app_commands.describe(amount="Number of messages to delete")
@slash_authorized()
async def slash_clean(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    await interaction.response.defer(ephemeral=True)

    deleted = await interaction.channel.purge(limit=amount)

    await public_log(
        interaction.guild,
        f"🧹 **Clean command**\n"
        f"Moderator: {interaction.user.mention}\n"
        f"Channel: {interaction.channel.mention}\n"
        f"Deleted: **{len(deleted)} messages**"
    )

    await interaction.followup.send(
        f"✅ Deleted {len(deleted)} messages.",
        ephemeral=True
    )


@bot.tree.command(name="kick", description="Kick a member")
@slash_authorized()
async def slash_kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await bot_can_manage(member):
        return await interaction.response.send_message("❌ I cannot manage that member.", ephemeral=True)

    await member.kick(reason=reason)

    await public_log(
        interaction.guild,
        f"👢 **Member kicked**\nModerator: {interaction.user.mention}\nMember: {member.mention}\nReason: {reason}"
    )

    await interaction.response.send_message(f"✅ Kicked {member}.", ephemeral=True)


@bot.tree.command(name="ban", description="Ban a member")
@slash_authorized()
async def slash_ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await bot_can_manage(member):
        return await interaction.response.send_message("❌ I cannot manage that member.", ephemeral=True)

    await member.ban(reason=reason)

    await public_log(
        interaction.guild,
        f"🔨 **Member banned**\nModerator: {interaction.user.mention}\nMember: {member.mention}\nReason: {reason}"
    )

    await interaction.response.send_message(f"✅ Banned {member}.", ephemeral=True)


@bot.tree.command(name="timeout", description="Timeout a member")
@slash_authorized()
async def slash_timeout(interaction: discord.Interaction, member: discord.Member, duration: str, reason: str = "No reason provided"):
    if not await bot_can_manage(member):
        return await interaction.response.send_message("❌ I cannot manage that member.", ephemeral=True)

    match = re.fullmatch(r"(\d+)(s|m|h|d)", duration.lower())

    if not match:
        return await interaction.response.send_message("Use `10m`, `2h`, or `1d`.", ephemeral=True)

    number = int(match.group(1))
    seconds = number * {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400
    }[match.group(2)]

    if seconds < 1 or seconds > 28 * 86400:
        return await interaction.response.send_message("Maximum duration is 28 days.", ephemeral=True)

    await member.timeout(timedelta(seconds=seconds), reason=reason)

    await public_log(
        interaction.guild,
        f"⏳ **Member timed out**\nModerator: {interaction.user.mention}\nMember: {member.mention}\nDuration: {duration}\nReason: {reason}"
    )

    await interaction.response.send_message(f"✅ Timeout applied to {member}.", ephemeral=True)


@bot.tree.command(name="untimeout", description="Remove a member timeout")
@slash_authorized()
async def slash_untimeout(interaction: discord.Interaction, member: discord.Member):
    if not await bot_can_manage(member):
        return await interaction.response.send_message("❌ I cannot manage that member.", ephemeral=True)

    await member.timeout(None, reason="Timeout removed by Script Zone")

    await public_log(
        interaction.guild,
        f"🔓 **Timeout removed**\nModerator: {interaction.user.mention}\nMember: {member.mention}"
    )

    await interaction.response.send_message("✅ Timeout removed.", ephemeral=True)


@bot.tree.command(name="warnings", description="Check member warnings")
@slash_authorized()
async def slash_warnings(interaction: discord.Interaction, member: discord.Member):
    count = get_warnings(interaction.guild.id, member.id)

    await public_log(
        interaction.guild,
        f"📋 **Warnings checked**\nModerator: {interaction.user.mention}\nMember: {member.mention}\nWarnings: **{count}/4**"
    )

    await interaction.response.send_message(
        f"⚠️ {member.mention} has {count}/4 warnings.",
        ephemeral=True
    )


@bot.tree.command(name="secondchance", description="Reset warnings and remove timeout")
@slash_authorized()
async def slash_secondchance(interaction: discord.Interaction, member: discord.Member):
    clear_warnings(interaction.guild.id, member.id)

    if await bot_can_manage(member):
        try:
            await member.timeout(None, reason="Second chance")
        except discord.HTTPException:
            pass

    await public_log(
        interaction.guild,
        f"💜 **Second chance granted**\nModerator: {interaction.user.mention}\nMember: {member.mention}\nWarnings reset."
    )

    await interaction.response.send_message("💜 Second chance granted.", ephemeral=True)


@bot.tree.command(name="announce", description="Send an announcement")
@slash_authorized()
async def slash_announce(interaction: discord.Interaction, message: str):
    await interaction.channel.send(
        f"📢 **ANNOUNCEMENT**\n{message}",
        allowed_mentions=discord.AllowedMentions.none()
    )

    await public_log(
        interaction.guild,
        f"📢 **Announcement sent**\nModerator: {interaction.user.mention}\nChannel: {interaction.channel.mention}"
    )

    await interaction.response.send_message("✅ Announcement sent.", ephemeral=True)


@bot.tree.command(name="giverole", description="Give a role to a member")
@slash_authorized()
async def slash_giverole(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    if not await check_role(role, interaction.guild):
        return await interaction.response.send_message("❌ I cannot assign that role.", ephemeral=True)

    await member.add_roles(role, reason="Script Zone role command")

    await public_log(
        interaction.guild,
        f"🎭 **Role added**\nModerator: {interaction.user.mention}\nMember: {member.mention}\nRole: {role.mention}"
    )

    await interaction.response.send_message("✅ Role added.", ephemeral=True)


@bot.tree.command(name="removerole", description="Remove a role from a member")
@slash_authorized()
async def slash_removerole(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    if not await check_role(role, interaction.guild):
        return await interaction.response.send_message("❌ I cannot remove that role.", ephemeral=True)

    await member.remove_roles(role, reason="Script Zone role command")

    await public_log(
        interaction.guild,
        f"🎭 **Role removed**\nModerator: {interaction.user.mention}\nMember: {member.mention}\nRole: {role.mention}"
    )

    await interaction.response.send_message("✅ Role removed.", ephemeral=True)


@bot.tree.command(name="roles", description="View a member's roles")
@slash_authorized()
async def slash_roles(interaction: discord.Interaction, member: discord.Member):
    role_list = [
        role.mention for role in member.roles
        if role != interaction.guild.default_role
    ]

    result = ", ".join(role_list) if role_list else "No roles."

    await public_log(
        interaction.guild,
        f"🎭 **Member roles viewed**\nModerator: {interaction.user.mention}\nMember: {member.mention}"
    )

    await interaction.response.send_message(
        f"Roles of {member.mention}:\n{result}",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none()
    )


@bot.tree.command(name="imageaccess", description="Give temporary image access")
@slash_authorized()
async def slash_imageaccess(
    interaction: discord.Interaction,
    member: discord.Member,
    channel: discord.TextChannel,
    duration: str
):
    match = re.fullmatch(r"(\d+)(m|h|d)", duration.lower())

    if not match:
        return await interaction.response.send_message("Use `10m`, `2h`, or `1d`.", ephemeral=True)

    number = int(match.group(1))
    seconds = number * {
        "m": 60,
        "h": 3600,
        "d": 86400
    }[match.group(2)]

    if seconds < 60 or seconds > 7 * 86400:
        return await interaction.response.send_message("Duration must be from 1 minute to 7 days.", ephemeral=True)

    overwrite = channel.overwrites_for(member)

    with db_connect() as con:
        existing = con.execute("""
            SELECT original_attach FROM image_access
            WHERE guild_id=? AND channel_id=? AND user_id=?
        """, (interaction.guild.id, channel.id, member.id)).fetchone()

        original = (
            existing[0]
            if existing
            else original_permission_text(overwrite.attach_files)
        )

        overwrite.attach_files = True

        await channel.set_permissions(
            member,
            overwrite=overwrite,
            reason="Temporary image access"
        )

        con.execute("""
            INSERT OR REPLACE INTO image_access
            (guild_id, channel_id, user_id, expires, original_attach)
            VALUES (?, ?, ?, ?, ?)
        """, (
            interaction.guild.id,
            channel.id,
            member.id,
            time.time() + seconds,
            original
        ))

    await public_log(
        interaction.guild,
        f"🖼️ **Temporary image access granted**\nModerator: {interaction.user.mention}\nMember: {member.mention}\nChannel: {channel.mention}\nDuration: {duration}"
    )

    await interaction.response.send_message("✅ Temporary image access granted.", ephemeral=True)


@bot.tree.command(name="revokeimage", description="Revoke temporary image access")
@slash_authorized()
async def slash_revokeimage(
    interaction: discord.Interaction,
    member: discord.Member,
    channel: discord.TextChannel
):
    restored = await restore_image_access(
        interaction.guild,
        channel,
        member
    )

    if restored:
        await interaction.response.send_message("✅ Image access revoked.", ephemeral=True)
    else:
        await interaction.response.send_message("❌ No temporary image access record found.", ephemeral=True)


# ==================================================
# ERROR HANDLING
# ==================================================

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CheckFailure):
        return

    if isinstance(error, commands.MissingRequiredArgument):
        return await ctx.reply("❌ Missing command information. Use `@Bot help`.")

    if isinstance(error, commands.MemberNotFound):
        return await ctx.reply("❌ Member not found.")

    if isinstance(error, commands.RoleNotFound):
        return await ctx.reply("❌ Role not found.")

    if isinstance(error, commands.BadArgument):
        return await ctx.reply("❌ Invalid command information.")

    if isinstance(error, commands.CommandNotFound):
        return

    print("Command error:", error)

    await public_log(
        ctx.guild,
        f"❌ **Command error**\n"
        f"User: {ctx.author.mention}\n"
        f"Command: `{ctx.command}`"
    )

    await ctx.reply("❌ Something went wrong. Check the bot permissions.")


@bot.tree.error
async def on_app_command_error(interaction, error):
    if isinstance(error, app_commands.CheckFailure):
        message = "❌ Script Zone account only."

        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

        return

    print("Slash command error:", error)

    message = "❌ Something went wrong. Check the bot permissions."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


# ==================================================
# START BOT
# ==================================================

bot.run(TOKEN)
