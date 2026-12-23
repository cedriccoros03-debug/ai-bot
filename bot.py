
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
from google import genai

load_dotenv()

# ============================================================
# SZ x BL AI ADMIN BOT
# ============================================================

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_USER_ID", "0"))
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
LOG_CHANNEL = os.getenv("LOG_CHANNEL_NAME", "moderation-logs")
DATABASE_PATH = os.getenv("DATABASE_PATH", "sz_admin.sqlite3")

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

if not TOKEN or not OWNER_ID or not GEMINI_KEY:
    raise RuntimeError(
        "Set DISCORD_TOKEN, OWNER_USER_ID and GEMINI_API_KEY."
    )

ai = genai.Client(api_key=GEMINI_KEY)

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    help_command=None
)

# ============================================================
# DATABASE
# ============================================================

db = sqlite3.connect(DATABASE_PATH)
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

db.execute("""
CREATE TABLE IF NOT EXISTS apologies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    message TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    created_at TEXT
)
""")
db.commit()


def add_warning(guild_id, user_id, moderator_id, reason):
    db.execute(
        """
        INSERT INTO warnings
        (guild_id, user_id, moderator_id, reason, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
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
        """
        SELECT COUNT(*) FROM warnings
        WHERE guild_id=? AND user_id=?
        """,
        (guild_id, user_id)
    ).fetchone()[0]


# ============================================================
# HELPERS
# ============================================================

def is_owner(user):
    return user.id == OWNER_ID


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
    if not is_owner(interaction.user):
        await interaction.response.send_message(
            "❌ Owner-only command. Hindi ka authorized.",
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


async def apply_warning(guild, member, moderator, reason, channel=None):
    count = add_warning(
        guild.id,
        member.id,
        moderator.id,
        reason
    )

    await public_log(
        guild,
        f"⚠️ **WARNING #{count}**\n"
        f"Member: {member.mention}\n"
        f"Reason: {reason}\n"
        f"Moderator: {moderator.mention}",
        channel
    )

    if count == 4:
        if member.id == OWNER_ID or member.top_role >= guild.me.top_role:
            await public_log(
                guild,
                f"❌ Cannot timeout {member.mention}: check bot role hierarchy.",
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
                f"🔇 {member.mention} received an automatic 24-hour timeout."
            )

        except discord.Forbidden:
            await public_log(
                guild,
                "❌ Bot lacks Moderate Members permission.",
                channel
            )

    return count


# ============================================================
# ANTI-SPAM / LINKS / FORWARDS
# ============================================================

spam_tracker = defaultdict(deque)
last_spam_warning = {}

URL_RE = re.compile(
    r"https?://\S+|www\.\S+",
    re.IGNORECASE
)

INVITE_RE = re.compile(
    r"(discord\.gg/|discord\.com/invite/|discordapp\.com/invite/)",
    re.IGNORECASE
)


def is_allowed_link(url):
    match = re.search(
        r"https?://([^/]+)|www\.([^/]+)",
        url,
        re.IGNORECASE
    )

    if not match:
        return False

    domain = (match.group(1) or match.group(2)).lower()

    return any(
        domain == allowed or domain.endswith("." + allowed)
        for allowed in ALLOWED_DOMAINS
    )


def has_forwarded_content(message):
    return bool(
        getattr(message, "message_snapshots", None)
    )


async def moderate_message(message):
    if not message.guild or message.author.bot:
        return False

    member = message.author
    key = (message.guild.id, member.id)
    now = time.time()

    reason = None

    # Forwarded message
    if has_forwarded_content(message):
        reason = "Forwarded messages are not allowed."

    # Links and Discord invites
    if reason is None:
        for link in URL_RE.findall(message.content):
            if INVITE_RE.search(link) or not is_allowed_link(link):
                reason = "Unauthorized link or Discord invite."
                break

    # Bad words
    if reason is None and BAD_WORDS:
        lowered = message.content.lower()
        if any(word in lowered for word in BAD_WORDS):
            reason = "Inappropriate language."

    # Spam: 3 messages within 8 seconds
    queue = spam_tracker[key]
    queue.append((now, message))

    while queue and now - queue[0][0] > 8:
        queue.popleft()

    if reason is None and len(queue) >= 3:
        reason = "Spam detected: 3 messages within 8 seconds."
        spam_messages = [item[1] for item in queue]
        queue.clear()

        # Delete the detected spam messages
        for spam_message in spam_messages:
            try:
                await spam_message.delete()
            except discord.HTTPException:
                pass

    elif reason:
        try:
            await message.delete()
        except discord.Forbidden:
            await public_log(
                message.guild,
                "❌ Cannot delete a message. Bot needs Manage Messages permission.",
                message.channel
            )

    if reason:
        last = last_spam_warning.get(key, 0)

        if now - last > 10:
            last_spam_warning[key] = now

            await apply_warning(
                message.guild,
                member,
                bot.user,
                reason,
                message.channel
            )

        return True

    return False


# ============================================================
# SERVER AI
# ============================================================

def server_context(guild):
    channels = "\n".join(
        f"- {channel.mention}: {channel.name}"
        for channel in guild.text_channels
    )

    roles = ", ".join(role.name for role in guild.roles)

    return f"""
You are SZ x BL AI Server Assistant.

Answer questions about this Discord server only.
Do not invent server information.
Use Filipino or Taglish when appropriate.
Mention channels using actual Discord channel mentions.

SERVER: {guild.name}

CHANNELS:
{channels}

ROLES:
{roles}

SERVER RULES:
1. Respect everyone.
2. No spamming.
3. No unauthorized links or Discord invites.
4. No advertising without permission.
5. No NSFW or harmful content.
6. Use the correct channels.
7. No impersonation.
8. Follow staff instructions.
9. No scams or phishing.
10. Follow Discord Terms and Community Guidelines.

You can explain server rules but cannot execute admin actions.
Only the owner can execute moderation commands.
"""


async def ask_ai(guild, question):
    prompt = server_context(guild) + "\n\nMember question:\n" + question

    response = await ai.aio.models.generate_content(
        model=MODEL,
        contents=prompt
    )

    return response.text or "Hindi ako makasagot ngayon. Subukan ulit."


# ============================================================
# NATURAL LANGUAGE COMMANDS
# ============================================================

async def natural_command(message):
    if not is_owner(message.author):
        return False

    content = re.sub(
        rf"<@!?{bot.user.id}>",
        "",
        message.content
    ).strip()

    guild = message.guild

    # SECOND CHANCE
    match = re.match(
        r"^(?:give\s+a\s+second\s+chance|second\s+chance)\s+<@!?(\d+)>",
        content,
        re.IGNORECASE
    )

    if match:
        member = guild.get_member(int(match.group(1)))

        if not member:
            await message.channel.send("❌ Hindi ko mahanap ang member.")
            return True

        pending = db.execute(
            """
            SELECT id FROM apologies
            WHERE guild_id=? AND user_id=? AND status='pending'
            ORDER BY id DESC LIMIT 1
            """,
            (guild.id, member.id)
        ).fetchone()

        if not pending:
            await message.channel.send(
                f"❌ Walang pending apology si {member.mention}."
            )
            return True

        db.execute(
            "DELETE FROM warnings WHERE guild_id=? AND user_id=?",
            (guild.id, member.id)
        )

        db.execute(
            "UPDATE apologies SET status='approved' WHERE id=?",
            (pending[0],)
        )

        db.commit()

        await message.channel.send(
            f"💜 **SECOND CHANCE APPROVED!**\n"
            f"Member: {member.mention}\n"
            f"Warnings cleared.\n"
            f"Approved by: {message.author.mention}"
        )

        try:
            await member.send(
                f"💜 Your apology in **{guild.name}** has been accepted. "
                "You have received a second chance!"
            )
        except discord.Forbidden:
            pass

        return True

    # KICK
    match = re.match(
        r"^kick\s+<@!?(\d+)>",
        content,
        re.IGNORECASE
    )

    if match:
        member = guild.get_member(int(match.group(1)))

        if not member:
            await message.channel.send("Hindi ko mahanap ang member.")
            return True

        if member.id == OWNER_ID or member.top_role >= guild.me.top_role:
            await message.channel.send("Hindi puwedeng i-kick ang target.")
            return True

        try:
            await member.kick(reason=f"Owner command by {message.author}")
            await message.channel.send(f"👢 {member.mention} was kicked.")
        except discord.Forbidden:
            await message.channel.send("❌ Bot lacks Kick Members permission.")

        return True

    # BAN
    match = re.match(
        r"^ban\s+<@!?(\d+)>",
        content,
        re.IGNORECASE
    )

    if match:
        member = guild.get_member(int(match.group(1)))

        if not member or member.id == OWNER_ID or member.top_role >= guild.me.top_role:
            await message.channel.send("Hindi puwedeng i-ban ang target.")
            return True

        try:
            await member.ban(reason=f"Owner command by {message.author}")
            await message.channel.send(f"🔨 {member.mention} was banned.")
        except discord.Forbidden:
            await message.channel.send("❌ Bot lacks Ban Members permission.")

        return True

    # WARN
    match = re.match(
        r"^warn\s+<@!?(\d+)>\s*(.*)",
        content,
        re.IGNORECASE
    )

    if match:
        member = guild.get_member(int(match.group(1)))

        if not member:
            await message.channel.send("Hindi ko mahanap ang member.")
            return True

        reason = match.group(2).strip() or "No reason provided."

        count = await apply_warning(
            guild,
            member,
            message.author,
            reason,
            message.channel
        )

        await message.channel.send(
            f"⚠️ {member.mention} now has **{count} warning(s)**."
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

        if not channel:
            await message.channel.send("Hindi ko mahanap ang channel.")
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
            await message.channel.send("❌ Bot lacks Manage Channels permission.")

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

        if not channel:
            await message.channel.send("Hindi ko mahanap ang channel.")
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
            await message.channel.send("❌ Bot lacks Manage Channels permission.")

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

        if not channel:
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
            await message.channel.send(
                "❌ Bot cannot send messages in that channel."
            )

        return True

    return False


# ============================================================
# SLASH COMMANDS: KICK / BAN / WARN / WARNINGS
# ============================================================

@bot.tree.command(name="kick", description="Kick a member")
async def slash_kick(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await owner_check(interaction):
        return

    if member.id == OWNER_ID or member.top_role >= interaction.guild.me.top_role:
        await send_public(interaction, "Hindi puwedeng i-kick ang target.")
        return

    try:
        await member.kick(reason=reason)
        await send_public(interaction, f"👢 {member.mention} was kicked. Reason: {reason}")
    except discord.Forbidden:
        await send_public(interaction, "❌ Bot lacks Kick Members permission.")


@bot.tree.command(name="ban", description="Ban a member")
async def slash_ban(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await owner_check(interaction):
        return

    if member.id == OWNER_ID or member.top_role >= interaction.guild.me.top_role:
        await send_public(interaction, "Hindi puwedeng i-ban ang target.")
        return

    try:
        await member.ban(reason=reason)
        await send_public(interaction, f"🔨 {member.mention} was banned. Reason: {reason}")
    except discord.Forbidden:
        await send_public(interaction, "❌ Bot lacks Ban Members permission.")


@bot.tree.command(name="warn", description="Give a member a warning")
async def slash_warn(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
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


@bot.tree.command(name="warnings", description="Check a member's warning count")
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


# ============================================================
# TIMEOUT
# ============================================================

@bot.tree.command(name="timeout", description="Timeout a member")
async def slash_timeout(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str = "No reason provided"
):
    if not await owner_check(interaction):
        return

    if member.id == OWNER_ID or member.top_role >= interaction.guild.me.top_role:
        await send_public(interaction, "Hindi puwedeng i-timeout ang target.")
        return

    try:
        await member.timeout(
            timedelta(minutes=minutes),
            reason=reason
        )

        await send_public(
            interaction,
            f"🔇 {member.mention} timed out for **{minutes} minutes**."
        )

    except discord.Forbidden:
        await send_public(
            interaction,
            "❌ Bot lacks Moderate Members permission."
        )


# ============================================================
# LOCK / UNLOCK
# ============================================================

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
        await send_public(interaction, "❌ Bot lacks Manage Channels permission.")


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
        await send_public(interaction, "❌ Bot lacks Manage Channels permission.")


# ============================================================
# ANNOUNCE
# ============================================================

@bot.tree.command(name="announce", description="Post a public announcement")
async def slash_announce(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    message: str
):
    if not await owner_check(interaction):
        return

    try:
        await channel.send(f"📢 **ANNOUNCEMENT**\n\n{message}")

        await send_public(
            interaction,
            f"Announcement posted in {channel.mention}."
        )

    except discord.Forbidden:
        await send_public(
            interaction,
            "❌ Bot cannot send messages in that channel. Check View Channel and Send Messages."
        )


# ============================================================
# CLEAN
# ============================================================

@bot.tree.command(
    name="clean",
    description="Delete recent messages"
)
@app_commands.describe(
    amount="Number of messages to delete (1-100)"
)
async def slash_clean(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100]
):
    if not await owner_check(interaction):
        return

    permissions = interaction.channel.permissions_for(
        interaction.guild.me
    )

    if not permissions.manage_messages:
        await send_public(
            interaction,
            "❌ Bot needs Manage Messages permission in this channel."
        )
        return

    await interaction.response.defer(ephemeral=False)

    try:
        deleted = await interaction.channel.purge(
            limit=amount,
            check=lambda message: not message.pinned
        )

        await interaction.followup.send(
            f"🧹 Successfully deleted **{len(deleted)} messages**.",
            ephemeral=False
        )

    except discord.Forbidden:
        await interaction.followup.send(
            "❌ Bot cannot delete messages. Check Manage Messages permission.",
            ephemeral=False
        )


# ============================================================
# APOLOGY
# ============================================================

@bot.tree.command(
    name="apology",
    description="Submit an apology to the server owner"
)
@app_commands.describe(
    message="Write your apology to the server owner"
)
async def slash_apology(
    interaction: discord.Interaction,
    message: str
):
    if len(message.strip()) < 10:
        await send_public(
            interaction,
            "Please write a longer apology."
        )
        return

    if len(message) > 1500:
        await send_public(
            interaction,
            "Your apology is too long. Maximum is 1500 characters."
        )
        return

    existing = db.execute(
        """
        SELECT id FROM apologies
        WHERE guild_id=? AND user_id=? AND status='pending'
        """,
        (interaction.guild.id, interaction.user.id)
    ).fetchone()

    if existing:
        await send_public(
            interaction,
            "You already have a pending apology. Please wait for the owner."
        )
        return

    cursor = db.execute(
        """
        INSERT INTO apologies
        (guild_id, user_id, message, status, created_at)
        VALUES (?, ?, ?, 'pending', ?)
        """,
        (
            interaction.guild.id,
            interaction.user.id,
            message,
            discord.utils.utcnow().isoformat()
        )
    )

    db.commit()
    apology_id = cursor.lastrowid

    try:
        owner = await bot.fetch_user(OWNER_ID)

        await owner.send(
            f"💜 **NEW APOLOGY SUBMISSION**\n"
            f"Server: {interaction.guild.name}\n"
            f"Member: {interaction.user} ({interaction.user.id})\n"
            f"Apology ID: `{apology_id}`\n\n"
            f"**Apology:**\n{message}\n\n"
            f"Approve using:\n"
            f"`/secondchance member:@{interaction.user.name}`"
        )

    except discord.Forbidden:
        pass
    except discord.HTTPException:
        pass

    await send_public(
        interaction,
        "💜 Your apology has been submitted. Please wait for owner approval."
    )


# ============================================================
# SECOND CHANCE
# ============================================================

@bot.tree.command(
    name="secondchance",
    description="Approve a member's apology and reset warnings"
)
async def slash_secondchance(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await owner_check(interaction):
        return

    if member.id == OWNER_ID:
        await send_public(
            interaction,
            "You cannot approve a second chance for yourself."
        )
        return

    pending = db.execute(
        """
        SELECT id FROM apologies
        WHERE guild_id=? AND user_id=? AND status='pending'
        ORDER BY id DESC LIMIT 1
        """,
        (interaction.guild.id, member.id)
    ).fetchone()

    if not pending:
        await send_public(
            interaction,
            f"❌ No pending apology found for {member.mention}."
        )
        return

    db.execute(
        """
        DELETE FROM warnings
        WHERE guild_id=? AND user_id=?
        """,
        (interaction.guild.id, member.id)
    )

    db.execute(
        """
        UPDATE apologies
        SET status='approved'
        WHERE id=?
        """,
        (pending[0],)
    )

    db.commit()

    await send_public(
        interaction,
        f"💜 **SECOND CHANCE APPROVED!**\n"
        f"Member: {member.mention}\n"
        f"Previous warnings cleared.\n"
        f"Approved by: {interaction.user.mention}"
    )

    try:
        await member.send(
            f"💜 Your apology in **{interaction.guild.name}** "
            "has been accepted. You have received a second chance!"
        )
    except discord.Forbidden:
        pass


# ============================================================
# PICTURE PERMISSIONS
# ============================================================

@bot.tree.command(
    name="allowpicture",
    description="Allow a member to send pictures in a channel"
)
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

        await channel.set_permissions(
            member,
            overwrite=overwrite
        )

        await send_public(
            interaction,
            f"🖼️ {member.mention} can now send pictures in {channel.mention}."
        )

    except discord.Forbidden:
        await send_public(interaction, "❌ Bot lacks Manage Channels permission.")


@bot.tree.command(
    name="denypicture",
    description="Deny a member from sending pictures in a channel"
)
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

        await channel.set_permissions(
            member,
            overwrite=overwrite
        )

        await send_public(
            interaction,
            f"🚫 Picture uploads denied for {member.mention} in {channel.mention}."
        )

    except discord.Forbidden:
        await send_public(interaction, "❌ Bot lacks Manage Channels permission.")


# ============================================================
# EVENTS
# ============================================================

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

    # Owner commands first
    if is_owner(message.author):
        handled = await natural_command(message)

        if handled:
            return

    else:
        deleted = await moderate_message(message)

        if deleted:
            return

    # AI server assistant when mentioned
    if bot.user in message.mentions:
        question = re.sub(
            rf"<@!?{bot.user.id}>",
            "",
            message.content
        ).strip()

        if question:
            async with message.channel.typing():
                try:
                    answer = await ask_ai(
                        message.guild,
                        question
                    )

                    await message.reply(
                        answer[:1900],
                        mention_author=False
                    )

                except Exception as error:
                    print("AI error:", error)

                    await message.reply(
                        "May problema sa AI service ngayon. Subukan ulit mamaya.",
                        mention_author=False
                    )

    await bot.process_commands(message)


# ============================================================
# ERROR HANDLER
# ============================================================

@bot.tree.error
async def on_app_command_error(interaction, error):
    original = getattr(error, "original", error)

    print("Slash command error:", repr(original))

    message = (
        "❌ May error sa command. Check bot permissions at Railway logs."
    )

    try:
        await send_public(interaction, message)
    except discord.HTTPException:
        pass


# ============================================================
# START
# ============================================================

bot.run(TOKEN)
