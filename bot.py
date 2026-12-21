
import os
import re
import sqlite3
from datetime import timedelta
from urllib.parse import urlparse

import discord
from discord.ext import commands
from discord import app_commands


# ==============================
# SZ AGENT CONFIGURATION
# ==============================

TOKEN = os.getenv("DISCORD_TOKEN")

if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN")

BLOCKED_DOMAINS = {
    "bit.ly",
    "tinyurl.com",
}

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
    "bitch",
}

INVITE_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?"
    r"(?:discord\.gg|discord\.com/invite|discordapp\.com/invite)/[^\s]+",
    re.IGNORECASE
)

URL_PATTERN = re.compile(
    r"(?:https?://|www\.)[^\s<>()]+",
    re.IGNORECASE
)

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)


# ==============================
# DATABASE
# ==============================

db = sqlite3.connect("warnings.db")

db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    guild_id INTEGER,
    user_id INTEGER,
    count INTEGER DEFAULT 0,
    PRIMARY KEY (guild_id, user_id)
)
""")

db.commit()


def get_count(guild_id, user_id):
    row = db.execute(
        "SELECT count FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()

    return row[0] if row else 0


def add_warning(guild_id, user_id):
    db.execute("""
        INSERT INTO warnings VALUES (?, ?, 1)
        ON CONFLICT(guild_id, user_id)
        DO UPDATE SET count=count+1
    """, (guild_id, user_id))

    db.commit()


def reset_warning(guild_id, user_id):
    db.execute(
        "DELETE FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    )

    db.commit()


# ==============================
# PERMISSION CHECKS
# ==============================

def has_permission(member, permission):
    return (
        member.guild_permissions.administrator
        or getattr(member.guild_permissions, permission, False)
    )


async def moderate_check(message, target, permission):
    guild = message.guild
    actor = message.author
    me = guild.me

    if not has_permission(actor, permission):
        await message.reply(
            f"❌ You need {permission.replace('_', ' ').title()} permission."
        )
        return False

    if target.id == actor.id or target == guild.owner:
        await message.reply(
            "❌ You cannot target yourself or the server owner."
        )
        return False

    if me is None or target.top_role >= me.top_role:
        await message.reply("❌ The bot's role is not high enough.")
        return False

    if actor != guild.owner and target.top_role >= actor.top_role:
        await message.reply("❌ Target has an equal or higher role.")
        return False

    return True


async def slash_check(interaction, member, permission):
    guild = interaction.guild
    actor = interaction.user
    me = guild.me

    if not has_permission(actor, permission):
        await interaction.response.send_message(
            "❌ Missing required permission.",
            ephemeral=True
        )
        return False

    if member == actor or member == guild.owner:
        await interaction.response.send_message(
            "❌ You cannot target yourself or the server owner.",
            ephemeral=True
        )
        return False

    if me is None or member.top_role >= me.top_role:
        await interaction.response.send_message(
            "❌ Bot role hierarchy prevents this action.",
            ephemeral=True
        )
        return False

    if actor != guild.owner and member.top_role >= actor.top_role:
        await interaction.response.send_message(
            "❌ Target has an equal or higher role.",
            ephemeral=True
        )
        return False

    return True


def get_target(message):
    return next(
        (
            member for member in message.mentions
            if bot.user and member.id != bot.user.id
        ),
        None
    )


async def confirm(message, action):
    await message.reply(
        f"Confirm **{action}**? Type `CONFIRM` within 20 seconds."
    )

    def check(m):
        return (
            m.author.id == message.author.id
            and m.channel.id == message.channel.id
        )

    try:
        answer = await bot.wait_for(
            "message",
            check=check,
            timeout=20
        )
        return answer.content.strip().upper() == "CONFIRM"

    except TimeoutError:
        return False


# ==============================
# AUTOMATIC MODERATION
# ==============================

def find_blocked_domain(content):
    for link in URL_PATTERN.findall(content):
        link = link.rstrip(".,!?;:")

        if link.lower().startswith("www."):
            link = "https://" + link

        host = urlparse(link).hostname

        if not host:
            continue

        host = host.lower().removeprefix("www.")

        for domain in BLOCKED_DOMAINS:
            if host == domain or host.endswith("." + domain):
                return domain

    return None


def detect_violation(content):
    if INVITE_PATTERN.search(content):
        return "Discord invite links are not allowed."

    blocked = find_blocked_domain(content)

    if blocked:
        return f"This link is prohibited: {blocked}"

    normalized = re.sub(
        r"[^a-z0-9]",
        "",
        content.lower()
    )

    for word in BAD_WORDS:
        clean_word = re.sub(r"[^a-z0-9]", "", word.lower())

        if clean_word and clean_word in normalized:
            return "Inappropriate language is not allowed."

    return None


async def automatic_moderation(message):
    # Moderators with Manage Messages are exempt.
    if has_permission(message.author, "manage_messages"):
        return False

    violation = detect_violation(message.content)

    if not violation:
        return False

    try:
        await message.delete()

        add_warning(message.guild.id, message.author.id)

        count = get_count(message.guild.id, message.author.id)

        await message.channel.send(
            f"⚠️ {message.author.mention}\n"
            f"Your message was removed.\n"
            f"Reason: {violation}\n"
            f"Warning count: **{count}**",
            delete_after=12
        )

    except discord.Forbidden:
        print("Missing Manage Messages permission.")

    return True


# ==============================
# BOT READY
# ==============================

@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except discord.HTTPException as error:
        print(f"Command sync error: {error}")

    print(f"SZ AGENT ONLINE: {bot.user}")


# ==============================
# HELP AND PING
# ==============================

@bot.tree.command(name="ping", description="Check SZ Agent status")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        "🟢 SZ Agent is online!"
    )


@bot.tree.command(name="help", description="Show SZ Agent commands")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**🛡️ SZ AGENT COMMANDS**\n\n"
        "**Moderation**\n"
        "`/warn` – Warn member\n"
        "`/warnings` – Check warnings\n"
        "`/secondchance` – Reset warnings\n"
        "`/kick` – Kick member\n"
        "`/ban` – Ban member\n"
        "`/timeout` – Timeout member\n"
        "`/untimeout` – Remove timeout\n"
        "`/clear` – Clear messages\n"
        "`/lock` – Lock channel\n"
        "`/unlock` – Unlock channel\n"
        "`/addrole` – Add role\n"
        "`/removerole` – Remove role\n\n"
        "**Automatic Protection**\n"
        "• Discord invite links\n"
        "• Configured prohibited links\n"
        "• Configured inappropriate words\n"
        "• Automatic delete and warning\n\n"
        "Use `/help` to view commands."
    )


# ==============================
# CLEAR
# ==============================

@bot.tree.command(name="clear", description="Clear messages")
@app_commands.guild_only()
@app_commands.describe(amount="Number of messages, 1 to 100")
async def clear_slash(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100]
):
    if not has_permission(interaction.user, "manage_messages"):
        await interaction.response.send_message(
            "❌ You need Manage Messages permission.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    deleted = await interaction.channel.purge(limit=amount)

    await interaction.followup.send(
        f"🧹 Cleared {len(deleted)} messages.",
        ephemeral=True
    )


# ==============================
# WARNINGS
# ==============================

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.guild_only()
async def warn_slash(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await slash_check(
        interaction, member, "moderate_members"
    ):
        return

    add_warning(interaction.guild.id, member.id)

    await interaction.response.send_message(
        f"⚠️ {member.mention} received a warning.\n"
        f"Reason: {reason}\n"
        f"Total warnings: {get_count(interaction.guild.id, member.id)}"
    )


@bot.tree.command(name="warnings", description="Check member warnings")
@app_commands.guild_only()
async def warnings_slash(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not has_permission(interaction.user, "moderate_members"):
        await interaction.response.send_message(
            "❌ Missing Moderate Members permission.",
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"📋 {member.mention} has "
        f"{get_count(interaction.guild.id, member.id)} warning(s)."
    )


@bot.tree.command(name="secondchance", description="Reset member warnings")
@app_commands.guild_only()
async def secondchance_slash(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await slash_check(
        interaction, member, "moderate_members"
    ):
        return

    reset_warning(interaction.guild.id, member.id)

    await interaction.response.send_message(
        f"✅ Warnings reset for {member.mention}."
    )


# ==============================
# KICK AND BAN
# ==============================

@bot.tree.command(name="kick", description="Kick a member")
@app_commands.guild_only()
async def kick_slash(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "SZ Agent moderation"
):
    if not await slash_check(interaction, member, "kick_members"):
        return

    await member.kick(reason=reason)

    await interaction.response.send_message(
        f"👢 {member.mention} was kicked."
    )


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.guild_only()
async def ban_slash(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "SZ Agent moderation"
):
    if not await slash_check(interaction, member, "ban_members"):
        return

    await member.ban(reason=reason)

    await interaction.response.send_message(
        f"🔨 {member.mention} was banned."
    )


# ==============================
# TIMEOUT
# ==============================

@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.guild_only()
@app_commands.describe(minutes="Duration in minutes, 1 to 40320")
async def timeout_slash(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320]
):
    if not await slash_check(
        interaction, member, "moderate_members"
    ):
        return

    await member.timeout(
        timedelta(minutes=minutes),
        reason="SZ Agent moderation"
    )

    await interaction.response.send_message(
        f"⏳ {member.mention} timed out for {minutes} minutes."
    )


@bot.tree.command(name="untimeout", description="Remove member timeout")
@app_commands.guild_only()
async def untimeout_slash(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await slash_check(
        interaction, member, "moderate_members"
    ):
        return

    await member.timeout(
        None,
        reason="SZ Agent - Timeout removed"
    )

    await interaction.response.send_message(
        f"✅ Timeout removed from {member.mention}."
    )


# ==============================
# CHANNEL LOCK AND UNLOCK
# ==============================

@bot.tree.command(name="lock", description="Lock this channel")
@app_commands.guild_only()
async def lock_slash(interaction: discord.Interaction):
    if not has_permission(interaction.user, "manage_channels"):
        await interaction.response.send_message(
            "❌ Missing Manage Channels permission.",
            ephemeral=True
        )
        return

    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )
    overwrite.send_messages = False

    await interaction.channel.set_permissions(
        interaction.guild.default_role,
        overwrite=overwrite
    )

    await interaction.response.send_message("🔒 Channel locked.")


@bot.tree.command(name="unlock", description="Unlock this channel")
@app_commands.guild_only()
async def unlock_slash(interaction: discord.Interaction):
    if not has_permission(interaction.user, "manage_channels"):
        await interaction.response.send_message(
            "❌ Missing Manage Channels permission.",
            ephemeral=True
        )
        return

    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )
    overwrite.send_messages = None

    await interaction.channel.set_permissions(
        interaction.guild.default_role,
        overwrite=overwrite
    )

    await interaction.response.send_message("🔓 Channel unlocked.")


# ==============================
# ROLE MANAGEMENT
# ==============================

async def role_action(interaction, member, role, add):
    actor = interaction.user
    guild = interaction.guild
    me = guild.me

    if not has_permission(actor, "manage_roles"):
        await interaction.response.send_message(
            "❌ Missing Manage Roles permission.",
            ephemeral=True
        )
        return

    if (
        me is None
        or role.is_default()
        or role.managed
        or role >= me.top_role
        or member.top_role >= me.top_role
        or (actor != guild.owner and role >= actor.top_role)
        or (actor != guild.owner and member.top_role >= actor.top_role)
    ):
        await interaction.response.send_message(
            "❌ Role hierarchy prevents this action.",
            ephemeral=True
        )
        return

    if add:
        await member.add_roles(role)
        result = "Added"
    else:
        await member.remove_roles(role)
        result = "Removed"

    await interaction.response.send_message(
        f"✅ {result} **{role.name}** "
        f"{'to' if add else 'from'} {member.mention}."
    )


@bot.tree.command(name="addrole", description="Give a role to a member")
@app_commands.guild_only()
async def addrole_slash(
    interaction: discord.Interaction,
    member: discord.Member,
    role: discord.Role
):
    await role_action(interaction, member, role, True)


@bot.tree.command(name="removerole", description="Remove a role from a member")
@app_commands.guild_only()
async def removerole_slash(
    interaction: discord.Interaction,
    member: discord.Member,
    role: discord.Role
):
    await role_action(interaction, member, role, False)


# ==============================
# MENTION COMMANDS + AUTO MODERATION
# ==============================

@bot.event
async def on_message(message):
    if message.author.bot:
        return

    if not message.guild:
        await bot.process_commands(message)
        return

    # Automatic link and profanity protection.
    if await automatic_moderation(message):
        return

    # Mention commands.
    if not bot.user or bot.user not in message.mentions:
        await bot.process_commands(message)
        return

    text = re.sub(
        r"<@!?\d+>",
        "",
        message.content
    ).strip().lower()

    words = text.split()

    if not words:
        await message.reply(
            "Hello! I'm SZ Agent. Use `/help` to see commands."
        )
        return

    action = words[0]

    if len(words) > 1 and words[:2] == ["second", "chance"]:
        action = "secondchance"

    if "timeout" in words and any(
        word in words
        for word in ("tanggalin", "alisin", "remove", "untimeout")
    ):
        action = "untimeout"

    if action == "warning":
        action = "warn"

    if action in ("clear", "clean", "cleaning"):
        if not has_permission(message.author, "manage_messages"):
            await message.reply(
                "❌ You need Manage Messages permission."
            )
            return

        amount = 10

        for word in words:
            if word.isdigit():
                amount = max(1, min(int(word), 100))
                break

        if not await confirm(message, f"clear {amount} messages"):
            await message.reply("Cancelled.")
            return

        deleted = await message.channel.purge(limit=amount + 1)

        await message.channel.send(
            f"🧹 Cleared {max(0, len(deleted) - 1)} messages.",
            delete_after=5
        )
        return

    if action in ("lock", "unlock"):
        if not has_permission(message.author, "manage_channels"):
            await message.reply(
                "❌ You need Manage Channels permission."
            )
            return

        overwrite = message.channel.overwrites_for(
            message.guild.default_role
        )

        overwrite.send_messages = (
            False if action == "lock" else None
        )

        await message.channel.set_permissions(
            message.guild.default_role,
            overwrite=overwrite
        )

        await message.reply(
            "🔒 Channel locked."
            if action == "lock"
            else "🔓 Channel unlocked."
        )
        return

    target = get_target(message)

    target_actions = (
        "kick", "ban", "timeout", "untimeout",
        "warn", "warnings", "secondchance",
        "addrole", "removerole"
    )

    if action in target_actions and target is None:
        await message.reply(
            "❌ Please mention the member too."
        )
        return

    if action in ("kick", "ban"):
        permission = (
            "kick_members"
            if action == "kick"
            else "ban_members"
        )

        if not await moderate_check(message, target, permission):
            return

        if not await confirm(message, f"{action} {target}"):
            await message.reply("Cancelled.")
            return

        if action == "kick":
            await target.kick(
                reason="SZ Agent moderator command"
            )
        else:
            await target.ban(
                reason="SZ Agent moderator command"
            )

        await message.reply(
            f"✅ {target.mention} has been {action}ed."
        )
        return

    if action == "timeout":
        if not await moderate_check(
            message, target, "moderate_members"
        ):
            return

        minutes = 10

        for word in words:
            if word.isdigit():
                minutes = max(1, min(int(word), 40320))
                break

        await target.timeout(
            timedelta(minutes=minutes),
            reason="SZ Agent moderator command"
        )

        await message.reply(
            f"⏳ {target.mention} timed out for {minutes} minutes."
        )
        return

    if action == "untimeout":
        if not await moderate_check(
            message, target, "moderate_members"
        ):
            return

        await target.timeout(
            None,
            reason="SZ Agent - Timeout removed"
        )

        await message.reply(
            f"✅ Timeout removed from {target.mention}."
        )
        return

    if action in ("warn", "warnings", "secondchance"):
        if not await moderate_check(
            message, target, "moderate_members"
        ):
            return

        if action == "warn":
            add_warning(message.guild.id, target.id)

            await message.reply(
                f"⚠️ {target.mention} received a warning. "
                f"Total: {get_count(message.guild.id, target.id)}."
            )

        elif action == "warnings":
            await message.reply(
                f"📋 {target.mention} has "
                f"{get_count(message.guild.id, target.id)} warning(s)."
            )

        else:
            reset_warning(message.guild.id, target.id)

            await message.reply(
                f"✅ Warnings reset for {target.mention}."
            )

        return

    if action in ("addrole", "removerole"):
        if not has_permission(message.author, "manage_roles"):
            await message.reply(
                "❌ You need Manage Roles permission."
            )
            return

        if not message.role_mentions:
            await message.reply(
                "Mention the member and the role."
            )
            return

        role = message.role_mentions[0]
        me = message.guild.me

        if (
            me is None
            or role.is_default()
            or role.managed
            or role >= me.top_role
            or target.top_role >= me.top_role
            or (
                message.author != message.guild.owner
                and role >= message.author.top_role
            )
            or (
                message.author != message.guild.owner
                and target.top_role >= message.author.top_role
            )
        ):
            await message.reply(
                "❌ Role hierarchy prevents this action."
            )
            return

        if action == "addrole":
            await target.add_roles(role)

            await message.reply(
                f"✅ Added **{role.name}** to {target.mention}."
            )
        else:
            await target.remove_roles(role)

            await message.reply(
                f"✅ Removed **{role.name}** from {target.mention}."
            )

        return

    await message.reply(
        "I can follow preset commands without paid AI. "
        "Use `/help` to see available commands."
    )


# ==============================
# START BOT
# ==============================

bot.run(TOKEN)
