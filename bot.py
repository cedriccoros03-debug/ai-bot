
import os
import re
import time
import sqlite3
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord.ext import commands
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()

# ================= CONFIG =================

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_USER_ID", "0"))
LOG_CHANNEL = os.getenv("LOG_CHANNEL_NAME", "moderation-logs")

ALLOWED_DOMAINS = [
    x.strip().lower()
    for x in os.getenv("ALLOWED_LINK_DOMAINS", "").split(",")
    if x.strip()
]

BAD_WORDS = [
    x.strip().lower()
    for x in os.getenv("BAD_WORDS", "").split(",")
    if x.strip()
]

if not TOKEN or not OWNER_ID:
    raise RuntimeError("Set DISCORD_TOKEN and OWNER_USER_ID.")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    help_command=None
)

# ================= DATABASE =================

db = sqlite3.connect("sz_admin.sqlite3")

db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    user_id INTEGER,
    moderator_id INTEGER,
    reason TEXT,
    created_at TEXT
)
""")
db.commit()


def add_warning(guild_id, user_id, moderator_id, reason):
    db.execute(
        """INSERT INTO warnings
        (guild_id, user_id, moderator_id, reason, created_at)
        VALUES (?, ?, ?, ?, ?)""",
        (
            guild_id,
            user_id,
            moderator_id,
            reason,
            discord.utils.utcnow().isoformat()
        )
    )
    db.commit()
    return warning_count(guild_id, user_id)


def warning_count(guild_id, user_id):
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


# ================= HELPERS =================

def is_owner(user):
    return user.id == OWNER_ID


def bot_member(guild):
    return guild.me


async def public_log(guild, message, fallback=None):
    channel = discord.utils.get(
        guild.text_channels,
        name=LOG_CHANNEL
    )

    if channel is None:
        channel = fallback

    if channel:
        try:
            await channel.send(message)
        except discord.HTTPException:
            pass


async def owner_check(interaction):
    if not interaction.guild:
        await interaction.response.send_message(
            "This command can only be used in a server.",
            ephemeral=False
        )
        return False

    if not is_owner(interaction.user):
        await interaction.response.send_message(
            "Hindi ka authorized gumamit ng admin command.",
            ephemeral=False
        )
        return False

    return True


async def send_public(interaction, message):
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


def get_member(guild, member_id):
    return guild.get_member(member_id)


def can_moderate(guild, member):
    me = bot_member(guild)

    if me is None:
        return False

    if member.id == OWNER_ID:
        return False

    if member.id == guild.owner_id:
        return False

    if member.id == me.id:
        return False

    if member.top_role >= me.top_role:
        return False

    return True


# ================= WARNING SYSTEM =================

async def apply_warning(
    guild,
    member,
    moderator,
    reason="Warning",
    channel=None
):
    count = add_warning(
        guild.id,
        member.id,
        moderator.id,
        reason
    )

    await public_log(
        guild,
        f"⚠️ **WARNING ISSUED**\n"
        f"Member: {member.mention}\n"
        f"Reason: **{reason}**\n"
        f"Warning count: **{count}**\n"
        f"Moderator: {moderator.mention}",
        channel
    )

    if count == 4:
        if not can_moderate(guild, member):
            await public_log(
                guild,
                f"⚠️ {member.mention} reached 4 warnings, "
                "but the bot cannot timeout this member because of role hierarchy.",
                channel
            )
            return count

        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached 4 warnings"
            )

            await public_log(
                guild,
                f"🔇 {member.mention} received an automatic "
                "**24-hour timeout** after reaching 4 warnings.",
                channel
            )

        except discord.Forbidden:
            await public_log(
                guild,
                "❌ Bot lacks permission to apply automatic timeout.",
                channel
            )

        except discord.HTTPException:
            pass

    return count


# ================= AUTOMOD =================

spam_tracker = defaultdict(deque)
last_spam_warning = {}

URL_RE = re.compile(
    r"https?://[^\s<>]+|www\.[^\s<>]+",
    re.IGNORECASE
)

INVITE_RE = re.compile(
    r"(discord\.gg/|discord\.com/invite/|discordapp\.com/invite/)",
    re.IGNORECASE
)


def is_allowed_link(url):
    if not ALLOWED_DOMAINS:
        return False

    domain_match = re.search(
        r"(?:https?://|www\.)([^/\s?#]+)",
        url,
        re.IGNORECASE
    )

    if not domain_match:
        return False

    domain = domain_match.group(1).lower().split(":")[0]

    return any(
        domain == allowed or domain.endswith("." + allowed)
        for allowed in ALLOWED_DOMAINS
    )


def has_forwarded_content(message):
    snapshots = getattr(
        message,
        "message_snapshots",
        None
    )
    return bool(snapshots)


async def moderate_message(message):
    if not message.guild or message.author.bot:
        return

    member = message.author
    guild = message.guild
    reason = None

    # Forwarded messages
    if has_forwarded_content(message):
        reason = "Forwarded messages are not allowed."

    # Unauthorized links and Discord invites
    if reason is None:
        links = URL_RE.findall(message.content)

        for link in links:
            if INVITE_RE.search(link) or not is_allowed_link(link):
                reason = "Unauthorized link or Discord invite."
                break

    # Bad words
    if reason is None and BAD_WORDS:
        lowered = message.content.lower()

        if any(word in lowered for word in BAD_WORDS):
            reason = "Inappropriate language."

    # Spam: 3 messages within 8 seconds
    now = time.time()
    key = (guild.id, member.id)
    queue = spam_tracker[key]

    queue.append((now, message))

    while queue and now - queue[0][0] > 8:
        queue.popleft()

    spam_messages = []

    if len(queue) >= 3:
        if reason is None:
            reason = "Spam detected."

        spam_messages = [item[1] for item in queue]
        queue.clear()

    # Delete violating messages
    if reason:
        if spam_messages:
            for spam_message in spam_messages:
                try:
                    await spam_message.delete()
                except discord.HTTPException:
                    pass
        else:
            try:
                await message.delete()
            except discord.HTTPException:
                pass

        # One warning per violation/burst
        last = last_spam_warning.get(key, 0)

        if reason == "Spam detected." and now - last <= 10:
            return

        if reason == "Spam detected.":
            last_spam_warning[key] = now

        await apply_warning(
            guild,
            member,
            bot.user,
            reason,
            message.channel
        )


# ================= OWNER TEXT COMMANDS =================

async def natural_command(message):
    if not is_owner(message.author):
        return False

    if not bot.user:
        return False

    content = re.sub(
        rf"<@!?{bot.user.id}>",
        "",
        message.content
    ).strip()

    guild = message.guild

    # WARN
    match = re.match(
        r"^(?:warn|warning)\s+<@!?(\d+)>",
        content,
        re.IGNORECASE
    )

    if match:
        member = get_member(guild, int(match.group(1)))

        if not member:
            await message.channel.send("Hindi ko mahanap ang member.")
            return True

        count = await apply_warning(
            guild, member, message.author,
            "Manual warning", message.channel
        )

        await message.channel.send(
            f"⚠️ {member.mention} has **{count} warning(s)**."
        )
        return True

    # KICK
    match = re.match(
        r"^kick\s+<@!?(\d+)>",
        content,
        re.IGNORECASE
    )

    if match:
        member = get_member(guild, int(match.group(1)))

        if not member or not can_moderate(guild, member):
            await message.channel.send("Hindi puwedeng i-kick ang member na iyon.")
            return True

        try:
            await member.kick(reason=f"Owner command by {message.author}")
            await message.channel.send(f"👢 {member.mention} was kicked.")
        except discord.Forbidden:
            await message.channel.send("❌ Walang permission ang bot na mag-kick.")

        return True

    # BAN
    match = re.match(
        r"^ban\s+<@!?(\d+)>",
        content,
        re.IGNORECASE
    )

    if match:
        member = get_member(guild, int(match.group(1)))

        if not member or not can_moderate(guild, member):
            await message.channel.send("Hindi puwedeng i-ban ang member na iyon.")
            return True

        try:
            await member.ban(reason=f"Owner command by {message.author}")
            await message.channel.send(f"🔨 {member.mention} was banned.")
        except discord.Forbidden:
            await message.channel.send("❌ Walang permission ang bot na mag-ban.")

        return True

    # MUTE / TIMEOUT
    match = re.match(
        r"^(?:mute|timeout)\s+<@!?(\d+)>(?:\s+(\d+))?",
        content,
        re.IGNORECASE
    )

    if match:
        member = get_member(guild, int(match.group(1)))
        minutes = int(match.group(2) or 60)

        if not member or not can_moderate(guild, member):
            await message.channel.send("Hindi puwedeng i-mute ang member na iyon.")
            return True

        if minutes < 1 or minutes > 40320:
            await message.channel.send("Duration must be between 1 and 40320 minutes.")
            return True

        try:
            await member.timeout(
                timedelta(minutes=minutes),
                reason=f"Owner command by {message.author}"
            )
            await message.channel.send(
                f"🔇 {member.mention} muted for **{minutes} minutes**."
            )
        except discord.Forbidden:
            await message.channel.send("❌ Walang permission ang bot na mag-mute.")

        return True

    # UNMUTE / UNTIMEOUT
    match = re.match(
        r"^(?:unmute|untimeout|un\s+mute|un\s+timeout)\s+<@!?(\d+)>",
        content,
        re.IGNORECASE
    )

    if match:
        member = get_member(guild, int(match.group(1)))

        if not member:
            await message.channel.send("Hindi ko mahanap ang member.")
            return True

        if not can_moderate(guild, member):
            await message.channel.send(
                "Hindi puwedeng alisin ang timeout ng member na iyon."
            )
            return True

        try:
            await member.timeout(
                None,
                reason=f"Timeout removed by {message.author}"
            )

            await message.channel.send(
                f"🔊 Timeout removed for {member.mention}."
            )

            await public_log(
                guild,
                f"🔊 Timeout removed from {member.mention} "
                f"by {message.author.mention}.",
                message.channel
            )

        except discord.Forbidden:
            await message.channel.send(
                "❌ Walang permission ang bot na mag-untimeout."
            )

        return True

    # SECOND CHANCE
    match = re.match(
        r"^second\s*chance\s+<@!?(\d+)>",
        content,
        re.IGNORECASE
    )

    if match:
        member = get_member(guild, int(match.group(1)))

        if not member:
            await message.channel.send("Hindi ko mahanap ang member.")
            return True

        clear_warnings(guild.id, member.id)

        try:
            if member.is_timed_out():
                await member.timeout(
                    None,
                    reason="Second chance granted by owner"
                )
        except discord.Forbidden:
            await message.channel.send(
                "Na-reset ang warnings, pero hindi naalis ang timeout."
            )
            return True

        await message.channel.send(
            f"💜 {member.mention} received a second chance. "
            "Warnings have been reset."
        )
        return True

    # LOCK
    match = re.match(
        r"^(?:i-)?lock\s+(<#\d+>)",
        content,
        re.IGNORECASE
    )

    if match:
        channel_id = int(re.search(r"\d+", match.group(1)).group())
        channel = guild.get_channel(channel_id)

        if not isinstance(channel, discord.TextChannel):
            await message.channel.send("Hindi ko mahanap ang text channel.")
            return True

        try:
            overwrite = channel.overwrites_for(guild.default_role)
            overwrite.send_messages = False

            await channel.set_permissions(
                guild.default_role,
                overwrite=overwrite
            )

            await message.channel.send(f"🔒 {channel.mention} is now locked.")
        except discord.Forbidden:
            await message.channel.send("❌ Missing Manage Channels permission.")

        return True

    # UNLOCK
    match = re.match(
        r"^(?:i-)?unlock\s+(<#\d+>)",
        content,
        re.IGNORECASE
    )

    if match:
        channel_id = int(re.search(r"\d+", match.group(1)).group())
        channel = guild.get_channel(channel_id)

        if not isinstance(channel, discord.TextChannel):
            await message.channel.send("Hindi ko mahanap ang text channel.")
            return True

        try:
            overwrite = channel.overwrites_for(guild.default_role)
            overwrite.send_messages = None

            await channel.set_permissions(
                guild.default_role,
                overwrite=overwrite
            )

            await message.channel.send(f"🔓 {channel.mention} is now unlocked.")
        except discord.Forbidden:
            await message.channel.send("❌ Missing Manage Channels permission.")

        return True

    # ANNOUNCE
    match = re.match(
        r"^announce\s+(<#\d+>)\s*\|\s*(.+)",
        content,
        re.IGNORECASE | re.DOTALL
    )

    if match:
        channel_id = int(re.search(r"\d+", match.group(1)).group())
        channel = guild.get_channel(channel_id)

        if not isinstance(channel, discord.TextChannel):
            await message.channel.send("Hindi ko mahanap ang channel.")
            return True

        try:
            await channel.send(
                f"📢 **ANNOUNCEMENT**\n\n{match.group(2)}"
            )
            await message.channel.send(
                f"Announcement posted in {channel.mention}."
            )
        except discord.Forbidden:
            await message.channel.send("❌ Missing permission in target channel.")

        return True

    return False


# ================= SLASH COMMANDS =================

@bot.tree.command(name="kick", description="Kick a member")
async def slash_kick(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await owner_check(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await send_public(interaction, "Hindi puwedeng i-kick ang target na iyon.")
        return

    try:
        await member.kick(reason=reason)
        await send_public(interaction, f"👢 {member.mention} was kicked.")
    except discord.Forbidden:
        await send_public(interaction, "❌ Bot lacks permission to kick.")


@bot.tree.command(name="ban", description="Ban a member")
async def slash_ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await owner_check(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await send_public(interaction, "Hindi puwedeng i-ban ang target na iyon.")
        return

    try:
        await member.ban(reason=reason)
        await send_public(interaction, f"🔨 {member.mention} was banned.")
    except discord.Forbidden:
        await send_public(interaction, "❌ Bot lacks permission to ban.")


@bot.tree.command(name="warn", description="Give a member a warning")
async def slash_warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "Manual warning"
):
    if not await owner_check(interaction):
        return

    count = await apply_warning(
        interaction.guild,
        member,
        interaction.user,
        reason
    )

    await send_public(
        interaction,
        f"⚠️ {member.mention} has **{count} warning(s)**."
    )


@bot.tree.command(name="warnings", description="Check warning count")
async def slash_warnings(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await owner_check(interaction):
        return

    count = warning_count(interaction.guild.id, member.id)

    await send_public(
        interaction,
        f"📋 {member.mention} has **{count} warning(s)**."
    )


@bot.tree.command(name="secondchance", description="Reset a member's warnings")
async def slash_secondchance(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await owner_check(interaction):
        return

    clear_warnings(interaction.guild.id, member.id)

    try:
        if member.is_timed_out():
            await member.timeout(
                None,
                reason="Second chance granted by owner"
            )
    except discord.Forbidden:
        await send_public(
            interaction,
            "Warnings reset, but I could not remove the timeout."
        )
        return

    await send_public(
        interaction,
        f"💜 {member.mention} received a second chance. Warnings reset."
    )


@bot.tree.command(name="timeout", description="Timeout a member")
async def slash_timeout(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320]
):
    if not await owner_check(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await send_public(interaction, "Hindi puwedeng i-timeout ang target na iyon.")
        return

    try:
        await member.timeout(
            timedelta(minutes=minutes),
            reason=f"Owner command by {interaction.user}"
        )

        await send_public(
            interaction,
            f"🔇 {member.mention} timed out for **{minutes} minutes**."
        )
    except discord.Forbidden:
        await send_public(interaction, "❌ Bot lacks permission to timeout.")


@bot.tree.command(name="untimeout", description="Remove a member's timeout")
async def slash_untimeout(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await owner_check(interaction):
        return

    if not can_moderate(interaction.guild, member):
        await send_public(interaction, "Hindi puwedeng alisin ang timeout ng target na iyon.")
        return

    try:
        await member.timeout(
            None,
            reason=f"Timeout removed by {interaction.user}"
        )

        await send_public(
            interaction,
            f"🔊 Timeout removed for {member.mention}."
        )
    except discord.Forbidden:
        await send_public(interaction, "❌ Bot lacks permission to remove timeout.")


@bot.tree.command(name="lock", description="Lock a channel")
async def slash_lock(
    interaction: discord.Interaction,
    channel: discord.TextChannel
):
    if not await owner_check(interaction):
        return

    try:
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = False

        await channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite
        )

        await send_public(interaction, f"🔒 {channel.mention} is now locked.")
    except discord.Forbidden:
        await send_public(interaction, "❌ Missing Manage Channels permission.")


@bot.tree.command(name="unlock", description="Unlock a channel")
async def slash_unlock(
    interaction: discord.Interaction,
    channel: discord.TextChannel
):
    if not await owner_check(interaction):
        return

    try:
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.send_messages = None

        await channel.set_permissions(
            interaction.guild.default_role,
            overwrite=overwrite
        )

        await send_public(interaction, f"🔓 {channel.mention} is now unlocked.")
    except discord.Forbidden:
        await send_public(interaction, "❌ Missing Manage Channels permission.")


@bot.tree.command(name="announce", description="Post an announcement")
async def slash_announce(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    message: str
):
    if not await owner_check(interaction):
        return

    try:
        await channel.send(f"📢 **ANNOUNCEMENT**\n\n{message}")
        await send_public(interaction, f"Announcement posted in {channel.mention}.")
    except discord.Forbidden:
        await send_public(interaction, "❌ Missing permission in target channel.")


@bot.tree.command(name="allowpicture", description="Allow picture uploads")
async def slash_allowpicture(
    interaction: discord.Interaction,
    member: discord.Member,
    channel: discord.TextChannel
):
    if not await owner_check(interaction):
        return

    try:
        overwrite = channel.overwrites_for(member)
        overwrite.attach_files = True

        await channel.set_permissions(member, overwrite=overwrite)

        await send_public(
            interaction,
            f"🖼️ {member.mention} can now send pictures in {channel.mention}."
        )
    except discord.Forbidden:
        await send_public(interaction, "❌ Missing Manage Channels permission.")


@bot.tree.command(name="denypicture", description="Deny picture uploads")
async def slash_denypicture(
    interaction: discord.Interaction,
    member: discord.Member,
    channel: discord.TextChannel
):
    if not await owner_check(interaction):
        return

    try:
        overwrite = channel.overwrites_for(member)
        overwrite.attach_files = False

        await channel.set_permissions(member, overwrite=overwrite)

        await send_public(
            interaction,
            f"🚫 Picture uploads denied for {member.mention} in {channel.mention}."
        )
    except discord.Forbidden:
        await send_public(interaction, "❌ Missing Manage Channels permission.")


# ================= EVENTS =================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as error:
        print("Slash sync error:", error)


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    # Owner commands through bot mention
    if is_owner(message.author):
        handled = await natural_command(message)

        if handled:
            return

    # Everyone else's messages go through automod
    else:
        await moderate_message(message)

    await bot.process_commands(message)


# ================= START =================

bot.run(TOKEN)
