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
from openai import OpenAI


# ==================================================
# SETTINGS
# ==================================================

TOKEN = os.getenv("DISCORD_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
AI_MODEL = os.getenv("AI_MODEL", "gpt-4.1-mini")

AUTHORIZED_USERNAME = "adorable_armadillo_06327"
LOG_CHANNEL_NAME = "moderation-logs"

MAX_WARNINGS = 4
AUTO_TIMEOUT_HOURS = 24

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing.")

ai = OpenAI(api_key=OPENAI_KEY) if OPENAI_KEY else None


# ==================================================
# DATABASE
# ==================================================

db = sqlite3.connect("sz_agent.sqlite3")

db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    guild_id INTEGER,
    user_id INTEGER,
    count INTEGER DEFAULT 0,
    PRIMARY KEY (guild_id, user_id)
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS image_access (
    guild_id INTEGER,
    channel_id INTEGER,
    user_id INTEGER,
    expires_at INTEGER,
    PRIMARY KEY (guild_id, channel_id, user_id)
)
""")

db.commit()


# ==================================================
# DISCORD BOT
# ==================================================

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(
    command_prefix=commands.when_mentioned,
    intents=intents,
    help_command=None
)


# ==================================================
# AUTHORIZATION
# ==================================================

def is_authorized(user):
    return user.name.casefold() == AUTHORIZED_USERNAME.casefold()


async def prefix_check(ctx):
    if not is_authorized(ctx.author):
        await ctx.send("❌ You are not authorized to use this command.")
        return False
    return True


async def slash_check(interaction):
    if not is_authorized(interaction.user):
        raise app_commands.CheckFailure("You are not authorized.")
    return True


def admin_only():
    return app_commands.check(slash_check)


# ==================================================
# PUBLIC LOGS AND RESPONSES
# ==================================================

async def public_log(guild, message):
    if not guild:
        return

    channel = discord.utils.get(
        guild.text_channels,
        name=LOG_CHANNEL_NAME
    )

    if channel:
        try:
            await channel.send(message)
        except discord.HTTPException:
            pass


async def public_reply(interaction, message):
    if interaction.response.is_done():
        await interaction.followup.send(
            message,
            ephemeral=False
        )
    else:
        await interaction.response.send_message(
            message,
            ephemeral=False
        )


# ==================================================
# WARNINGS
# ==================================================

def get_warnings(guild_id, user_id):
    row = db.execute(
        "SELECT count FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()

    return row[0] if row else 0


def set_warnings(guild_id, user_id, count):
    db.execute("""
    INSERT INTO warnings (guild_id, user_id, count)
    VALUES (?, ?, ?)
    ON CONFLICT(guild_id, user_id)
    DO UPDATE SET count=excluded.count
    """, (guild_id, user_id, count))

    db.commit()


async def add_warning(member, reason):
    count = get_warnings(
        member.guild.id,
        member.id
    ) + 1

    set_warnings(
        member.guild.id,
        member.id,
        count
    )

    await public_log(
        member.guild,
        f"⚠️ **Member Warning**\n"
        f"Member: {member.mention}\n"
        f"Reason: {reason}\n"
        f"Warnings: **{count}/{MAX_WARNINGS}**"
    )

    if count >= MAX_WARNINGS:
        try:
            await member.timeout(
                timedelta(hours=AUTO_TIMEOUT_HOURS),
                reason="Reached warning limit"
            )

            await public_log(
                member.guild,
                f"⏳ {member.mention} received an automatic "
                f"{AUTO_TIMEOUT_HOURS}-hour timeout."
            )

        except discord.HTTPException:
            await public_log(
                member.guild,
                f"❌ Could not automatically timeout {member.mention}."
            )

    return count


# ==================================================
# MODERATION PERMISSION CHECK
# ==================================================

async def can_moderate(guild, target, actor=None):
    if target.id == guild.owner_id:
        return False

    if target.id == bot.user.id:
        return False

    if actor and target.id == actor.id:
        return False

    if guild.me and target.top_role >= guild.me.top_role:
        return False

    return True


# ==================================================
# AUTOMATIC FILTERS
# ==================================================

LINK_PATTERN = re.compile(
    r"https?://\S+|www\.\S+|discord\.gg/\S+|discord(?:app)?\.com/invite/\S+",
    re.IGNORECASE
)

DEFAULT_BAD_WORDS = [
    "putangina",
    "tangina",
    "gago",
    "tanga",
    "fuck",
    "shit",
    "bitch",
    "asshole"
]

CUSTOM_BAD_WORDS = os.getenv("BAD_WORDS", "")

BAD_WORDS = DEFAULT_BAD_WORDS + [
    word.strip().casefold()
    for word in CUSTOM_BAD_WORDS.split(",")
    if word.strip()
]


def contains_bad_word(content):
    words = re.findall(r"[a-zA-Z0-9_]+", content.casefold())
    return any(word in BAD_WORDS for word in words)


message_history = defaultdict(deque)


def is_spamming(message):
    now = time.time()
    history = message_history[message.author.id]

    while history and now - history[0] > 8:
        history.popleft()

    history.append(now)

    return len(history) >= 4


# ==================================================
# AI
# ==================================================

async def ask_ai(prompt):
    if not ai:
        return "⚠️ AI is not configured."

    try:
        response = await asyncio.to_thread(
            ai.responses.create,
            model=AI_MODEL,
            input=prompt
        )

        return response.output_text[:1900]

    except Exception:
        return "⚠️ AI is temporarily unavailable."


# ==================================================
# BOT READY
# ==================================================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print("Command sync error:", error)


# ==================================================
# MESSAGE EVENT
# ==================================================

@bot.event
async def on_message(message):

    if message.author.bot:
        return

    # Authorized account can use commands without auto-filtering
    if is_authorized(message.author):
        await bot.process_commands(message)

    else:
        if message.guild:

            if LINK_PATTERN.search(message.content):
                try:
                    await message.delete()
                    await add_warning(
                        message.author,
                        "Posting links is not allowed."
                    )
                except discord.HTTPException:
                    pass
                return

            if contains_bad_word(message.content):
                try:
                    await message.delete()
                    await add_warning(
                        message.author,
                        "Prohibited language."
                    )
                except discord.HTTPException:
                    pass
                return

            if is_spamming(message):
                try:
                    await message.delete()
                    await add_warning(
                        message.author,
                        "Spam messages."
                    )
                except discord.HTTPException:
                    pass
                return

        await bot.process_commands(message)

    # Public AI response in the channel where bot was mentioned
    if bot.user in message.mentions:
        prompt = message.content.replace(
            f"<@{bot.user.id}>", ""
        ).replace(
            f"<@!{bot.user.id}>", ""
        ).strip()

        if prompt:
            answer = await ask_ai(prompt)
            await message.channel.send(answer)


# ==================================================
# HELP
# ==================================================

HELP_TEXT = """
**🤖 SZ AGENT COMMANDS**

**Moderation**
`@SZ AGENT clean 20`
`@SZ AGENT kick @member reason`
`@SZ AGENT ban @member reason`
`@SZ AGENT timeout @member 10 reason`
`@SZ AGENT untimeout @member`
`@SZ AGENT warn @member reason`
`@SZ AGENT warnings @member`
`@SZ AGENT secondchance @member`

**Roles**
`@SZ AGENT giverole @member @role`
`@SZ AGENT removerole @member @role`
`@SZ AGENT roles`

**Other**
`@SZ AGENT announce message`
`@SZ AGENT imageaccess @member 10`
`@SZ AGENT revokeimage @member`

You can also use the slash commands.

Mention the bot to ask the AI a question.
"""


@bot.command(name="help")
async def help_command(ctx):
    if await prefix_check(ctx):
        await ctx.send(HELP_TEXT)


@bot.tree.command(name="help", description="Show bot commands")
@admin_only()
async def slash_help(interaction):
    await public_reply(interaction, HELP_TEXT)


# ==================================================
# CLEAN
# ==================================================

@bot.command()
async def clean(ctx, amount: int = 10):
    if not await prefix_check(ctx):
        return

    amount = max(1, min(amount, 100))

    try:
        deleted = await ctx.channel.purge(limit=amount + 1)
        count = max(0, len(deleted) - 1)

        await ctx.send(f"🧹 Deleted **{count}** messages.")

        await public_log(
            ctx.guild,
            f"🧹 {ctx.author.mention} cleaned {count} messages in {ctx.channel.mention}."
        )

    except discord.Forbidden:
        await ctx.send("❌ Missing Manage Messages permission.")


@bot.tree.command(name="clean", description="Delete messages")
@admin_only()
async def slash_clean(interaction, amount: int = 10):
    amount = max(1, min(amount, 100))

    await interaction.response.defer(ephemeral=False)

    try:
        deleted = await interaction.channel.purge(limit=amount)

        await interaction.followup.send(
            f"🧹 Deleted **{len(deleted)}** messages.",
            ephemeral=False
        )

        await public_log(
            interaction.guild,
            f"🧹 {interaction.user.mention} cleaned {len(deleted)} messages in {interaction.channel.mention}."
        )

    except discord.Forbidden:
        await interaction.followup.send(
            "❌ Missing Manage Messages permission.",
            ephemeral=False
        )


# ==================================================
# KICK
# ==================================================

@bot.command()
async def kick(ctx, member: discord.Member, *, reason="No reason provided"):
    if not await prefix_check(ctx):
        return

    if not await can_moderate(ctx.guild, member, ctx.author):
        return await ctx.send("❌ I cannot moderate this member.")

    try:
        await member.kick(reason=reason)
        await ctx.send(f"👢 {member} has been kicked.")

        await public_log(
            ctx.guild,
            f"👢 {member} was kicked. Reason: {reason}"
        )

    except discord.Forbidden:
        await ctx.send("❌ Missing Kick Members permission.")


@bot.tree.command(name="kick", description="Kick a member")
@admin_only()
async def slash_kick(interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await can_moderate(interaction.guild, member, interaction.user):
        return await public_reply(interaction, "❌ I cannot moderate this member.")

    try:
        await member.kick(reason=reason)
        await public_reply(interaction, f"👢 {member} has been kicked.")

        await public_log(
            interaction.guild,
            f"👢 {member} was kicked. Reason: {reason}"
        )

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Kick Members permission.")


# ==================================================
# BAN
# ==================================================

@bot.command()
async def ban(ctx, member: discord.Member, *, reason="No reason provided"):
    if not await prefix_check(ctx):
        return

    if not await can_moderate(ctx.guild, member, ctx.author):
        return await ctx.send("❌ I cannot moderate this member.")

    try:
        await member.ban(reason=reason)
        await ctx.send(f"🔨 {member} has been banned.")

        await public_log(
            ctx.guild,
            f"🔨 {member} was banned. Reason: {reason}"
        )

    except discord.Forbidden:
        await ctx.send("❌ Missing Ban Members permission.")


@bot.tree.command(name="ban", description="Ban a member")
@admin_only()
async def slash_ban(interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await can_moderate(interaction.guild, member, interaction.user):
        return await public_reply(interaction, "❌ I cannot moderate this member.")

    try:
        await member.ban(reason=reason)
        await public_reply(interaction, f"🔨 {member} has been banned.")

        await public_log(
            interaction.guild,
            f"🔨 {member} was banned. Reason: {reason}"
        )

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Ban Members permission.")


# ==================================================
# TIMEOUT / UNTIMEOUT
# ==================================================

@bot.command()
async def timeout(ctx, member: discord.Member, minutes: int = 10, *, reason="No reason provided"):
    if not await prefix_check(ctx):
        return

    if not await can_moderate(ctx.guild, member, ctx.author):
        return await ctx.send("❌ I cannot moderate this member.")

    minutes = max(1, min(minutes, 40320))

    try:
        await member.timeout(timedelta(minutes=minutes), reason=reason)
        await ctx.send(f"⏳ {member.mention} timed out for {minutes} minutes.")

        await public_log(
            ctx.guild,
            f"⏳ {member} timed out for {minutes} minutes. Reason: {reason}"
        )

    except discord.Forbidden:
        await ctx.send("❌ Missing Moderate Members permission.")


@bot.command()
async def untimeout(ctx, member: discord.Member):
    if not await prefix_check(ctx):
        return

    try:
        await member.timeout(None)
        await ctx.send(f"✅ Timeout removed for {member.mention}.")

        await public_log(
            ctx.guild,
            f"✅ Timeout removed for {member}."
        )

    except discord.Forbidden:
        await ctx.send("❌ Missing Moderate Members permission.")


@bot.tree.command(name="timeout", description="Timeout a member")
@admin_only()
async def slash_timeout(interaction, member: discord.Member, minutes: int = 10, reason: str = "No reason provided"):
    if not await can_moderate(interaction.guild, member, interaction.user):
        return await public_reply(interaction, "❌ I cannot moderate this member.")

    minutes = max(1, min(minutes, 40320))

    try:
        await member.timeout(timedelta(minutes=minutes), reason=reason)
        await public_reply(interaction, f"⏳ {member.mention} timed out for {minutes} minutes.")

        await public_log(
            interaction.guild,
            f"⏳ {member} timed out for {minutes} minutes. Reason: {reason}"
        )

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Moderate Members permission.")


@bot.tree.command(name="untimeout", description="Remove timeout")
@admin_only()
async def slash_untimeout(interaction, member: discord.Member):
    try:
        await member.timeout(None)
        await public_reply(interaction, f"✅ Timeout removed for {member.mention}.")

        await public_log(
            interaction.guild,
            f"✅ Timeout removed for {member}."
        )

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Moderate Members permission.")


# ==================================================
# WARNINGS
# ==================================================

@bot.command()
async def warn(ctx, member: discord.Member, *, reason="No reason provided"):
    if not await prefix_check(ctx):
        return

    count = await add_warning(member, reason)
    await ctx.send(f"⚠️ {member.mention} now has {count}/4 warnings.")


@bot.command()
async def warnings(ctx, member: discord.Member = None):
    if not await prefix_check(ctx):
        return

    member = member or ctx.author
    count = get_warnings(ctx.guild.id, member.id)

    await ctx.send(f"⚠️ {member.mention} has {count}/4 warnings.")


@bot.command()
async def secondchance(ctx, member: discord.Member):
    if not await prefix_check(ctx):
        return

    set_warnings(ctx.guild.id, member.id, 0)

    await ctx.send(f"✅ Warnings reset for {member.mention}.")
    await public_log(ctx.guild, f"✅ Warnings reset for {member}.")


@bot.tree.command(name="warn", description="Give a warning")
@admin_only()
async def slash_warn(interaction, member: discord.Member, reason: str = "No reason provided"):
    count = await add_warning(member, reason)
    await public_reply(interaction, f"⚠️ {member.mention} now has {count}/4 warnings.")


@bot.tree.command(name="warnings", description="Check warnings")
@admin_only()
async def slash_warnings(interaction, member: discord.Member):
    count = get_warnings(interaction.guild.id, member.id)
    await public_reply(interaction, f"⚠️ {member.mention} has {count}/4 warnings.")


@bot.tree.command(name="secondchance", description="Reset warnings")
@admin_only()
async def slash_secondchance(interaction, member: discord.Member):
    set_warnings(interaction.guild.id, member.id, 0)

    await public_reply(interaction, f"✅ Warnings reset for {member.mention}.")
    await public_log(interaction.guild, f"✅ Warnings reset for {member}.")


# ==================================================
# ANNOUNCE
# ==================================================

@bot.command()
async def announce(ctx, *, message):
    if not await prefix_check(ctx):
        return

    await ctx.send(f"📢 **ANNOUNCEMENT**\n{message}")

    await public_log(
        ctx.guild,
        f"📢 Announcement sent by {ctx.author.mention}."
    )


@bot.tree.command(name="announce", description="Send announcement")
@admin_only()
async def slash_announce(interaction, message: str):
    await public_reply(interaction, f"📢 **ANNOUNCEMENT**\n{message}")

    await public_log(
        interaction.guild,
        f"📢 Announcement sent by {interaction.user.mention}."
    )


# ==================================================
# ROLES
# ==================================================

@bot.command()
async def giverole(ctx, member: discord.Member, role: discord.Role):
    if not await prefix_check(ctx):
        return

    try:
        await member.add_roles(role)
        await ctx.send(f"✅ Added {role.mention} to {member.mention}.")

        await public_log(
            ctx.guild,
            f"✅ Role {role.name} added to {member}."
        )

    except discord.Forbidden:
        await ctx.send("❌ I cannot manage that role.")


@bot.command()
async def removerole(ctx, member: discord.Member, role: discord.Role):
    if not await prefix_check(ctx):
        return

    try:
        await member.remove_roles(role)
        await ctx.send(f"✅ Removed {role.mention} from {member.mention}.")

        await public_log(
            ctx.guild,
            f"✅ Role {role.name} removed from {member}."
        )

    except discord.Forbidden:
        await ctx.send("❌ I cannot manage that role.")


@bot.command()
async def roles(ctx):
    if not await prefix_check(ctx):
        return

    role_list = [
        role.name
        for role in reversed(ctx.guild.roles)
        if role.name != "@everyone"
    ]

    await ctx.send(
        "**📋 SERVER ROLES**\n" +
        ("\n".join(role_list[:80]) if role_list else "No roles found.")
    )


@bot.tree.command(name="giverole", description="Give a role")
@admin_only()
async def slash_giverole(interaction, member: discord.Member, role: discord.Role):
    try:
        await member.add_roles(role)
        await public_reply(interaction, f"✅ Added {role.mention} to {member.mention}.")
        await public_log(interaction.guild, f"✅ Role {role.name} added to {member}.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ I cannot manage that role.")


@bot.tree.command(name="removerole", description="Remove a role")
@admin_only()
async def slash_removerole(interaction, member: discord.Member, role: discord.Role):
    try:
        await member.remove_roles(role)
        await public_reply(interaction, f"✅ Removed {role.mention} from {member.mention}.")
        await public_log(interaction.guild, f"✅ Role {role.name} removed from {member}.")
    except discord.Forbidden:
        await public_reply(interaction, "❌ I cannot manage that role.")


@bot.tree.command(name="roles", description="Show server roles")
@admin_only()
async def slash_roles(interaction):
    role_list = [
        role.name
        for role in reversed(interaction.guild.roles)
        if role.name != "@everyone"
    ]

    await public_reply(
        interaction,
        "**📋 SERVER ROLES**\n" +
        ("\n".join(role_list[:80]) if role_list else "No roles found.")
    )


# ==================================================
# TEMPORARY IMAGE ACCESS
# ==================================================

async def restore_image_access(guild_id, channel_id, user_id):
    await bot.wait_until_ready()

    while True:
        row = db.execute("""
        SELECT expires_at FROM image_access
        WHERE guild_id=? AND channel_id=? AND user_id=?
        """, (guild_id, channel_id, user_id)).fetchone()

        if not row:
            return

        remaining = row[0] - int(time.time())

        if remaining <= 0:
            break

        await asyncio.sleep(min(remaining, 60))

    guild = bot.get_guild(guild_id)
    channel = guild.get_channel(channel_id) if guild else None
    member = guild.get_member(user_id) if guild else None

    if channel and member:
        try:
            await channel.set_permissions(
                member,
                attach_files=None,
                reason="Temporary image permission expired"
            )
        except discord.HTTPException:
            pass

    db.execute("""
    DELETE FROM image_access
    WHERE guild_id=? AND channel_id=? AND user_id=?
    """, (guild_id, channel_id, user_id))
    db.commit()

    if guild:
        await public_log(
            guild,
            f"🖼️ Picture access expired for <@{user_id}> in <#{channel_id}>."
        )


@bot.command()
async def imageaccess(ctx, member: discord.Member, minutes: int = 10):
    if not await prefix_check(ctx):
        return

    minutes = max(1, min(minutes, 10080))
    expires = int(time.time()) + minutes * 60

    try:
        await ctx.channel.set_permissions(
            member,
            attach_files=True,
            reason="Temporary picture access"
        )

        db.execute("""
        INSERT INTO image_access (guild_id, channel_id, user_id, expires_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(guild_id, channel_id, user_id)
        DO UPDATE SET expires_at=excluded.expires_at
        """, (ctx.guild.id, ctx.channel.id, member.id, expires))

        db.commit()

        asyncio.create_task(
            restore_image_access(
                ctx.guild.id,
                ctx.channel.id,
                member.id
            )
        )

        await ctx.send(
            f"🖼️ {member.mention} can send pictures in this channel for {minutes} minutes."
        )

        await public_log(
            ctx.guild,
            f"🖼️ Picture access granted to {member} for {minutes} minutes."
        )

    except discord.Forbidden:
        await ctx.send("❌ Missing Manage Channels permission.")


@bot.command()
async def revokeimage(ctx, member: discord.Member):
    if not await prefix_check(ctx):
        return

    try:
        await ctx.channel.set_permissions(
            member,
            attach_files=None,
            reason="Picture access revoked"
        )

        db.execute("""
        DELETE FROM image_access
        WHERE guild_id=? AND channel_id=? AND user_id=?
        """, (ctx.guild.id, ctx.channel.id, member.id))

        db.commit()

        await ctx.send(f"🚫 Picture access revoked for {member.mention}.")
        await public_log(ctx.guild, f"🚫 Picture access revoked for {member}.")

    except discord.Forbidden:
        await ctx.send("❌ Missing Manage Channels permission.")


@bot.tree.command(name="imageaccess", description="Temporarily allow picture uploads")
@admin_only()
async def slash_imageaccess(interaction, member: discord.Member, minutes: int = 10):
    minutes = max(1, min(minutes, 10080))
    expires = int(time.time()) + minutes * 60

    try:
        await interaction.channel.set_permissions(
            member,
            attach_files=True,
            reason="Temporary picture access"
        )

        db.execute("""
        INSERT INTO image_access (guild_id, channel_id, user_id, expires_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(guild_id, channel_id, user_id)
        DO UPDATE SET expires_at=excluded.expires_at
        """, (interaction.guild.id, interaction.channel.id, member.id, expires))

        db.commit()

        asyncio.create_task(
            restore_image_access(
                interaction.guild.id,
                interaction.channel.id,
                member.id
            )
        )

        await public_reply(
            interaction,
            f"🖼️ {member.mention} can send pictures for {minutes} minutes."
        )

        await public_log(
            interaction.guild,
            f"🖼️ Picture access granted to {member} for {minutes} minutes."
        )

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Manage Channels permission.")


@bot.tree.command(name="revokeimage", description="Revoke picture upload permission")
@admin_only()
async def slash_revokeimage(interaction, member: discord.Member):
    try:
        await interaction.channel.set_permissions(
            member,
            attach_files=None,
            reason="Picture access revoked"
        )

        db.execute("""
        DELETE FROM image_access
        WHERE guild_id=? AND channel_id=? AND user_id=?
        """, (interaction.guild.id, interaction.channel.id, member.id))

        db.commit()

        await public_reply(
            interaction,
            f"🚫 Picture access revoked for {member.mention}."
        )

        await public_log(
            interaction.guild,
            f"🚫 Picture access revoked for {member}."
        )

    except discord.Forbidden:
        await public_reply(interaction, "❌ Missing Manage Channels permission.")


# ==================================================
# ERROR HANDLING
# ==================================================

@bot.tree.error
async def slash_error(interaction, error):
    if isinstance(error, app_commands.CheckFailure):
        message = "❌ You are not authorized to use this command."
    else:
        message = "❌ Something went wrong while running this command."
        print("Slash command error:", repr(error))

    await public_reply(interaction, message)


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return

    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("❌ Missing command information. Check the help command.")
        return

    if isinstance(error, commands.BadArgument):
        await ctx.send("❌ Invalid member, role, or number.")
        return

    print("Prefix command error:", repr(error))
    await ctx.send("❌ Something went wrong while running this command.")


# ==================================================
# START BOT
# ==================================================

bot.run(TOKEN)
