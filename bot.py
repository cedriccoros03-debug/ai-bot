
import os
import re
import sqlite3
import discord

from datetime import timedelta
from discord.ext import commands
from discord import app_commands

# =====================================
# CONFIG
# =====================================

TOKEN = os.getenv("DISCORD_TOKEN")

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing!")

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

# =====================================
# DATABASE
# =====================================

db = sqlite3.connect("warnings.db")

db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    guild_id INTEGER,
    user_id INTEGER,
    moderator_id INTEGER,
    reason TEXT
)
""")
db.commit()


def add_warning(guild, user, moderator, reason):
    db.execute(
        "INSERT INTO warnings VALUES (?, ?, ?, ?)",
        (guild, user, moderator, reason)
    )
    db.commit()


def get_warnings(guild, user):
    result = db.execute(
        "SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
        (guild, user)
    ).fetchone()
    return result[0]


def clear_warnings(guild, user):
    db.execute(
        "DELETE FROM warnings WHERE guild_id=? AND user_id=?",
        (guild, user)
    )
    db.commit()


# =====================================
# PERMISSIONS
# =====================================

def is_moderator(member):
    p = member.guild_permissions
    return (
        p.administrator
        or p.manage_messages
        or p.moderate_members
    )


def can_manage_target(guild, actor, target):
    if target.id == guild.owner_id:
        return False
    if target.id == actor.id:
        return False
    if target.top_role >= actor.top_role:
        return False
    if target.top_role >= guild.me.top_role:
        return False
    return True


async def respond(interaction, text, ephemeral=True):
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=ephemeral)
    else:
        await interaction.response.send_message(text, ephemeral=ephemeral)


# =====================================
# LINK AND WORD FILTER
# =====================================

LINK_PATTERN = re.compile(
    r"(?i)(?:https?://|www\.)\S+|"
    r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?"
)

BAD_WORDS = {
    "putangina",
    "putang ina",
    "gago",
    "tanga",
    "bobo",
    "ulol",
    "pakyu",
    "fuck",
    "shit",
    "bitch"
}


def has_link(content):
    return bool(LINK_PATTERN.search(content))


def has_bad_word(content):
    normalized = re.sub(r"[^a-z0-9]", "", content.lower())

    return any(
        re.sub(r"[^a-z0-9]", "", word) in normalized
        for word in BAD_WORDS
    )


async def automatic_moderation(message):
    if not message.guild or message.author.bot:
        return False

    # Admins and Manage Messages moderators can post links.
    if (
        message.author.guild_permissions.administrator
        or message.author.guild_permissions.manage_messages
    ):
        return False

    if has_link(message.content):
        try:
            await message.delete()
            await message.channel.send(
                f"{message.author.mention}, links are not allowed here.",
                delete_after=6
            )
        except discord.Forbidden:
            print("Cannot delete link: missing permission.")
        except discord.HTTPException as error:
            print(f"Link filter error: {error}")

        return True

    if has_bad_word(message.content):
        try:
            await message.delete()

            add_warning(
                message.guild.id,
                message.author.id,
                bot.user.id,
                "Automatic language filter"
            )

            await message.channel.send(
                f"{message.author.mention}, please follow the server rules.",
                delete_after=6
            )

        except discord.Forbidden:
            print("Cannot delete message: missing permission.")
        except discord.HTTPException as error:
            print(f"Word filter error: {error}")

        return True

    return False


# =====================================
# EVENTS
# =====================================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} commands.")
    except Exception as error:
        print(f"Sync error: {error}")


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    if await automatic_moderation(message):
        return

    if bot.user not in message.mentions:
        return

    if not is_moderator(message.author):
        await message.reply(
            "You are not authorized to use moderation commands."
        )
        return

    content = message.content
    content = content.replace(f"<@{bot.user.id}>", "")
    content = content.replace(f"<@!{bot.user.id}>", "")

    parts = content.strip().split()

    if not parts:
        return

    command = parts[0].lower()

    targets = [
        m for m in message.mentions
        if m.id != bot.user.id
    ]

    # PING
    if command == "ping":
        await message.reply("Pong! SZ Agent is online.")

    # HELP
    elif command == "help":
        await message.reply(
            "**SZ Agent Commands**\n"
            "ping, help, clear, warn, warnings, secondchance,\n"
            "kick, ban, timeout, untimeout, lock, unlock,\n"
            "addrole, removerole, kickbot"
        )

    # CLEAR
    elif command == "clear":
        if not message.author.guild_permissions.manage_messages:
            return await message.reply("Manage Messages permission required.")

        if len(parts) < 2 or not parts[1].isdigit():
            return await message.reply("Usage: @SZ Agent clear 10")

        amount = min(int(parts[1]), 100)
        deleted = await message.channel.purge(limit=amount + 1)

        await message.channel.send(
            f"Deleted {max(0, len(deleted) - 1)} messages.",
            delete_after=5
        )

    # WARN
    elif command == "warn":
        if not targets:
            return await message.reply("Usage: @SZ Agent warn @member reason")

        target = targets[0]
        reason = " ".join(parts[2:]) or "No reason provided"

        add_warning(
            message.guild.id,
            target.id,
            message.author.id,
            reason
        )

        await message.reply(f"{target.mention} has been warned.")

    # WARNINGS
    elif command == "warnings":
        if not targets:
            return await message.reply("Usage: @SZ Agent warnings @member")

        target = targets[0]
        count = get_warnings(message.guild.id, target.id)

        await message.reply(
            f"{target.mention} has {count} warning(s)."
        )

    # SECOND CHANCE
    elif command == "secondchance":
        if not targets:
            return await message.reply(
                "Usage: @SZ Agent secondchance @member"
            )

        target = targets[0]
        clear_warnings(message.guild.id, target.id)

        await message.reply(
            f"Warnings cleared for {target.mention}."
        )

    # KICK / BAN / TIMEOUT
    elif command in ("kick", "ban", "timeout", "untimeout"):
        if not targets:
            return await message.reply(
                f"Usage: @SZ Agent {command} @member"
            )

        target = targets[0]

        if not can_manage_target(message.guild, message.author, target):
            return await message.reply("Role hierarchy prevents this action.")

        if command == "kick":
            if not message.author.guild_permissions.kick_members:
                return await message.reply("Kick Members permission required.")

            await target.kick(reason=f"By {message.author}")
            await message.reply(f"{target} was kicked.")

        elif command == "ban":
            if not message.author.guild_permissions.ban_members:
                return await message.reply("Ban Members permission required.")

            await target.ban(reason=f"By {message.author}")
            await message.reply(f"{target} was banned.")

        elif command == "timeout":
            if not message.author.guild_permissions.moderate_members:
                return await message.reply("Moderate Members permission required.")

            await target.timeout(
                timedelta(minutes=10),
                reason=f"By {message.author}"
            )
            await message.reply(f"{target.mention} timed out for 10 minutes.")

        elif command == "untimeout":
            if not message.author.guild_permissions.moderate_members:
                return await message.reply("Moderate Members permission required.")

            await target.timeout(None)
            await message.reply(f"Timeout removed for {target.mention}.")

    # LOCK / UNLOCK
    elif command in ("lock", "unlock"):
        if not message.author.guild_permissions.manage_channels:
            return await message.reply("Manage Channels permission required.")

        overwrite = message.channel.overwrites_for(
            message.guild.default_role
        )

        overwrite.send_messages = False if command == "lock" else None

        await message.channel.set_permissions(
            message.guild.default_role,
            overwrite=overwrite
        )

        await message.reply(f"Channel {command}ed.")

    # ADDROLE / REMOVEROLE
    elif command in ("addrole", "removerole"):
        if not message.author.guild_permissions.manage_roles:
            return await message.reply("Manage Roles permission required.")

        if not targets or not message.role_mentions:
            return await message.reply(
                f"Usage: @SZ Agent {command} @member @role"
            )

        target = targets[0]
        role = message.role_mentions[0]

        if role >= message.guild.me.top_role:
            return await message.reply("My role is too low.")

        if role >= message.author.top_role:
            return await message.reply("Your role is too low.")

        if command == "addrole":
            await target.add_roles(role)
            await message.reply(f"Added {role.name} to {target.mention}.")
        else:
            await target.remove_roles(role)
            await message.reply(f"Removed {role.name} from {target.mention}.")

    # KICK BOT
    elif command == "kickbot":
        if not message.author.guild_permissions.administrator:
            return await message.reply("Administrator permission required.")

        if not targets:
            return await message.reply("Usage: @SZ Agent kickbot @bot")

        target = targets[0]

        if not target.bot:
            return await message.reply("That member is not a bot.")

        if not can_manage_target(message.guild, message.author, target):
            return await message.reply("Role hierarchy prevents this action.")

        await target.kick(reason=f"Removed by {message.author}")
        await message.reply(f"Bot {target.name} has been removed.")


# =====================================
# SLASH COMMANDS
# =====================================

@bot.tree.command(name="ping", description="Check bot status")
async def slash_ping(interaction: discord.Interaction):
    await respond(interaction, "Pong! SZ Agent is online.", False)


@bot.tree.command(name="help", description="Show commands")
async def slash_help(interaction: discord.Interaction):
    await respond(
        interaction,
        "Commands: /ping /help /clear /warn /warnings "
        "/secondchance /kick /ban /timeout /untimeout "
        "/lock /unlock /addrole /removerole /kickbot"
    )


@bot.tree.command(name="clear", description="Delete messages")
async def slash_clear(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100]
):
    if not interaction.user.guild_permissions.manage_messages:
        return await respond(interaction, "Not authorized.")

    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)

    await interaction.followup.send(
        f"Deleted {len(deleted)} messages.",
        ephemeral=True
    )


@bot.tree.command(name="warn", description="Warn a member")
async def slash_warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not is_moderator(interaction.user):
        return await respond(interaction, "Not authorized.")

    add_warning(
        interaction.guild.id,
        member.id,
        interaction.user.id,
        reason
    )
    await respond(interaction, f"{member.mention} has been warned.")


@bot.tree.command(name="warnings", description="Check member warnings")
async def slash_warnings(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not is_moderator(interaction.user):
        return await respond(interaction, "Not authorized.")

    count = get_warnings(interaction.guild.id, member.id)
    await respond(interaction, f"{member.mention} has {count} warning(s).")


@bot.tree.command(name="secondchance", description="Clear warnings")
async def slash_secondchance(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not is_moderator(interaction.user):
        return await respond(interaction, "Not authorized.")

    clear_warnings(interaction.guild.id, member.id)
    await respond(interaction, f"Warnings cleared for {member.mention}.")


@bot.tree.command(name="kick", description="Kick a member")
async def slash_kick(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    actor = interaction.user

    if not actor.guild_permissions.kick_members:
        return await respond(interaction, "Kick Members permission required.")

    if not can_manage_target(interaction.guild, actor, member):
        return await respond(interaction, "Role hierarchy prevents this action.")

    await member.kick(reason=reason)
    await respond(interaction, f"{member} was kicked.")


@bot.tree.command(name="ban", description="Ban a member")
async def slash_ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    actor = interaction.user

    if not actor.guild_permissions.ban_members:
        return await respond(interaction, "Ban Members permission required.")

    if not can_manage_target(interaction.guild, actor, member):
        return await respond(interaction, "Role hierarchy prevents this action.")

    await member.ban(reason=reason)
    await respond(interaction, f"{member} was banned.")


@bot.tree.command(name="timeout", description="Timeout a member")
async def slash_timeout(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320]
):
    actor = interaction.user

    if not actor.guild_permissions.moderate_members:
        return await respond(interaction, "Moderate Members permission required.")

    if not can_manage_target(interaction.guild, actor, member):
        return await respond(interaction, "Role hierarchy prevents this action.")

    await member.timeout(timedelta(minutes=minutes))
    await respond(interaction, f"{member.mention} timed out for {minutes} minutes.")


@bot.tree.command(name="untimeout", description="Remove timeout")
async def slash_untimeout(
    interaction: discord.Interaction,
    member: discord.Member
):
    actor = interaction.user

    if not actor.guild_permissions.moderate_members:
        return await respond(interaction, "Moderate Members permission required.")

    if not can_manage_target(interaction.guild, actor, member):
        return await respond(interaction, "Role hierarchy prevents this action.")

    await member.timeout(None)
    await respond(interaction, f"Timeout removed for {member.mention}.")


@bot.tree.command(name="lock", description="Lock this channel")
async def slash_lock(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )
    overwrite.send_messages = False

    await interaction.channel.set_permissions(
        interaction.guild.default_role,
        overwrite=overwrite
    )
    await respond(interaction, "Channel locked.")


@bot.tree.command(name="unlock", description="Unlock this channel")
async def slash_unlock(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_channels:
        return await respond(interaction, "Manage Channels permission required.")

    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )
    overwrite.send_messages = None

    await interaction.channel.set_permissions(
        interaction.guild.default_role,
        overwrite=overwrite
    )
    await respond(interaction, "Channel unlocked.")


@bot.tree.command(name="addrole", description="Give a role to a member")
async def slash_addrole(
    interaction: discord.Interaction,
    member: discord.Member,
    role: discord.Role
):
    actor = interaction.user

    if not actor.guild_permissions.manage_roles:
        return await respond(interaction, "Manage Roles permission required.")

    if role >= actor.top_role or role >= interaction.guild.me.top_role:
        return await respond(interaction, "Role hierarchy prevents this action.")

    await member.add_roles(role)
    await respond(interaction, f"Added {role.name} to {member.mention}.")


@bot.tree.command(name="removerole", description="Remove a role")
async def slash_removerole(
    interaction: discord.Interaction,
    member: discord.Member,
    role: discord.Role
):
    actor = interaction.user

    if not actor.guild_permissions.manage_roles:
        return await respond(interaction, "Manage Roles permission required.")

    if role >= actor.top_role or role >= interaction.guild.me.top_role:
        return await respond(interaction, "Role hierarchy prevents this action.")

    await member.remove_roles(role)
    await respond(interaction, f"Removed {role.name} from {member.mention}.")


@bot.tree.command(name="kickbot", description="Remove a bot from the server")
async def slash_kickbot(
    interaction: discord.Interaction,
    member: discord.Member
):
    actor = interaction.user

    if not actor.guild_permissions.administrator:
        return await respond(interaction, "Administrator permission required.")

    if not member.bot:
        return await respond(interaction, "That member is not a bot.")

    if member.id == bot.user.id:
        return await respond(interaction, "I cannot kick myself.")

    if member.top_role >= interaction.guild.me.top_role:
        return await respond(interaction, "My role is too low.")

    await member.kick(reason=f"Removed by {actor}")
    await respond(interaction, f"Bot {member.name} has been removed.")


# =====================================
# START BOT
# =====================================

bot.run(TOKEN)

