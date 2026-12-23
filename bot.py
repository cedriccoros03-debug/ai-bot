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

# ================= CONFIG =================

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_USER_ID", "0"))
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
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

    return db.execute(
        "SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()[0]


def warning_count(guild_id, user_id):
    return db.execute(
        "SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()[0]


# ================= HELPERS =================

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
            "Owner-only command. Hindi ka authorized gumamit nito.",
            ephemeral=False
        )
        return False

    return True


async def send_public(interaction, message):
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=False)
    else:
        await interaction.response.send_message(
            message,
            ephemeral=False
        )


def get_member(guild, member_id):
    return guild.get_member(member_id)


async def apply_warning(guild, member, moderator, reason, channel=None):
    count = add_warning(
        guild.id,
        member.id,
        moderator.id,
        reason
    )

    await public_log(
        guild,
        f"⚠️ {member.mention} received warning **#{count}**.\n"
        f"Reason: {reason}\n"
        f"Moderator: {moderator.mention}",
        channel
    )

    if count == 4:
        if member.top_role >= guild.me.top_role:
            await public_log(
                guild,
                f"⚠️ Cannot timeout {member.mention}: check bot role hierarchy.",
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
                f"🔇 {member.mention} received an automatic 24-hour timeout after 4 warnings.",
                channel
            )
        except discord.Forbidden:
            await public_log(
                guild,
                "❌ Bot lacks permission to apply the automatic timeout.",
                channel
            )

    return count


# ================= ANTI-SPAM =================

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
    domain_match = re.search(
        r"https?://([^/]+)|www\.([^/]+)",
        url,
        re.IGNORECASE
    )

    if not domain_match:
        return False

    domain = (domain_match.group(1) or domain_match.group(2)).lower()

    return any(
        domain == allowed or domain.endswith("." + allowed)
        for allowed in ALLOWED_DOMAINS
    )


def has_forwarded_content(message):
    snapshots = getattr(message, "message_snapshots", None)
    return bool(snapshots)


async def moderate_message(message):
    if not message.guild:
        return

    if message.author.bot:
        return

    member = message.author
    reason = None

    # Forwarded message
    if has_forwarded_content(message):
        reason = "Forwarded messages are not allowed."

    # Discord invites and unauthorized links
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

    # Spam detection
    now = time.time()
    key = (message.guild.id, member.id)
    queue = spam_tracker[key]

    queue.append(now)

    while queue and now - queue[0] > 8:
        queue.popleft()

    if reason is None and len(queue) >= 3:
        reason = "Spam detected: 3 messages within 8 seconds."
        queue.clear()

    if reason:
        try:
            await message.delete()
        except discord.Forbidden:
            pass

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


# ================= SERVER AI =================

def server_context(guild):
    channels = "\n".join(
        f"- {channel.mention}: {channel.name}"
        for channel in guild.text_channels
    )

    roles = ", ".join(role.name for role in guild.roles)

    return f"""
You are SZ × BL AI Server Assistant.

You answer questions about this Discord server only.
Do not pretend to know information that is not provided.
If you do not know, say that the owner or staff can help.
Use Filipino or Taglish when appropriate.
Mention channels using their Discord channel mention format.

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

Moderation penalties may include warnings, message deletion,
timeouts, kicks and bans depending on the situation.
"""


async def ask_ai(guild, question):
    prompt = server_context(guild) + "\n\nMember question:\n" + question

    response = await ai.aio.models.generate_content(
        model=MODEL,
        contents=prompt
    )

    return response.text or "Hindi ako makasagot ngayon. Subukan ulit."


# ================= NATURAL LANGUAGE COMMANDS =================

async def natural_command(message):
    if not is_owner(message.author):
        return False

    content = re.sub(
        rf"<@!?{bot.user.id}>",
        "",
        message.content
    ).strip()

    guild = message.guild

    # KICK
    match = re.match(
        r"^kick\s+<@!?(\d+)>",
        content,
        re.IGNORECASE
    )

    if match:
        member = get_member(guild, int(match.group(1)))

        if not member:
            await message.channel.send("Hindi ko mahanap ang member.")
            return True

        if member.id == OWNER_ID or member.top_role >= guild.me.top_role:
            await message.channel.send("Hindi puwedeng i-kick ang member na iyon.")
            return True

        await member.kick(reason=f"Owner command by {message.author}")
        await message.channel.send(f"👢 {member.mention} was kicked.")
        await public_log(guild, f"👢 {member.mention} was kicked by {message.author.mention}.", message.channel)
        return True

    # BAN
    match = re.match(
        r"^ban\s+<@!?(\d+)>",
        content,
        re.IGNORECASE
    )

    if match:
        member = get_member(guild, int(match.group(1)))

        if not member or member.id == OWNER_ID or member.top_role >= guild.me.top_role:
            await message.channel.send("Hindi puwedeng i-ban ang target na iyon.")
            return True

        await member.ban(reason=f"Owner command by {message.author}")
        await message.channel.send(f"🔨 {member.mention} was banned.")
        await public_log(guild, f"🔨 {member.mention} was banned by {message.author.mention}.", message.channel)
        return True

    # WARN
    match = re.match(
        r"^warn\s+<@!?(\d+)>\s*(.*)",
        content,
        re.IGNORECASE
    )

    if match:
        member = get_member(guild, int(match.group(1)))

        if not member:
            await message.channel.send("Hindi ko mahanap ang member.")
            return True

        reason = match.group(2).strip() or "No reason provided."
        count = await apply_warning(guild, member, message.author, reason, message.channel)
        await message.channel.send(f"⚠️ {member.mention} now has **{count} warning(s)**.")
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

        overwrite = channel.overwrites_for(guild.default_role)
        overwrite.send_messages = False
        await channel.set_permissions(guild.default_role, overwrite=overwrite)
        await message.channel.send(f"🔒 {channel.mention} is now locked.")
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

        overwrite = channel.overwrites_for(guild.default_role)
        overwrite.send_messages = None
        await channel.set_permissions(guild.default_role, overwrite=overwrite)
        await message.channel.send(f"🔓 {channel.mention} is now unlocked.")
        return True

    # ANNOUNCEMENT: announce #channel | message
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

        await channel.send(
            f"📢 **ANNOUNCEMENT**\n\n{match.group(2)}"
        )
        await message.channel.send(f"Announcement posted in {channel.mention}.")
        return True

    return False


# ================= SLASH COMMANDS =================

@bot.tree.command(name="kick", description="Kick a member")
@app_commands.describe(member="Member to kick", reason="Reason")
async def slash_kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await owner_check(interaction):
        return

    if member.id == OWNER_ID or member.top_role >= interaction.guild.me.top_role:
        await send_public(interaction, "Hindi puwedeng i-kick ang target na iyon.")
        return

    await member.kick(reason=reason)
    await send_public(interaction, f"👢 {member.mention} was kicked. Reason: {reason}")
    await public_log(interaction.guild, f"👢 {member.mention} was kicked by {interaction.user.mention}.")


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.describe(member="Member to ban", reason="Reason")
async def slash_ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await owner_check(interaction):
        return

    if member.id == OWNER_ID or member.top_role >= interaction.guild.me.top_role:
        await send_public(interaction, "Hindi puwedeng i-ban ang target na iyon.")
        return

    await member.ban(reason=reason)
    await send_public(interaction, f"🔨 {member.mention} was banned. Reason: {reason}")
    await public_log(interaction.guild, f"🔨 {member.mention} was banned by {interaction.user.mention}.")


@bot.tree.command(name="warn", description="Give a member a warning")
async def slash_warn(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await owner_check(interaction):
        return

    count = await apply_warning(
        interaction.guild,
        member,
        interaction.user,
        reason
    )

    await send_public(interaction, f"⚠️ {member.mention} has **{count} warning(s)**.")


@bot.tree.command(name="warnings", description="Check a member's warning count")
async def slash_warnings(interaction: discord.Interaction, member: discord.Member):
    if not await owner_check(interaction):
        return

    count = warning_count(interaction.guild.id, member.id)
    await send_public(interaction, f"📋 {member.mention} has **{count} warning(s)**.")


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.describe(member="Member", minutes="Timeout duration in minutes", reason="Reason")
async def slash_timeout(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason provided"):
    if not await owner_check(interaction):
        return

    if member.id == OWNER_ID or member.top_role >= interaction.guild.me.top_role:
        await send_public(interaction, "Hindi puwedeng i-timeout ang target na iyon.")
        return

    await member.timeout(timedelta(minutes=minutes), reason=reason)
    await send_public(interaction, f"🔇 {member.mention} timed out for **{minutes} minutes**.")


@bot.tree.command(name="lock", description="Lock a channel")
async def slash_lock(interaction: discord.Interaction, channel: discord.TextChannel):
    if not await owner_check(interaction):
        return

    overwrite = channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = False
    await channel.set_permissions(interaction.guild.default_role, overwrite=overwrite)
    await send_public(interaction, f"🔒 {channel.mention} is now locked.")


@bot.tree.command(name="unlock", description="Unlock a channel")
async def slash_unlock(interaction: discord.Interaction, channel: discord.TextChannel):
    if not await owner_check(interaction):
        return

    overwrite = channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = None
    await channel.set_permissions(interaction.guild.default_role, overwrite=overwrite)
    await send_public(interaction, f"🔓 {channel.mention} is now unlocked.")


@bot.tree.command(name="announce", description="Post a public announcement")
async def slash_announce(interaction: discord.Interaction, channel: discord.TextChannel, message: str):
    if not await owner_check(interaction):
        return

    await channel.send(f"📢 **ANNOUNCEMENT**\n\n{message}")
    await send_public(interaction, f"Announcement posted in {channel.mention}.")


@bot.tree.command(name="allowpicture", description="Allow a member to send pictures in a channel")
async def slash_allowpicture(interaction: discord.Interaction, member: discord.Member, channel: discord.TextChannel):
    if not await owner_check(interaction):
        return

    overwrite = channel.overwrites_for(member)
    overwrite.attach_files = True
    await channel.set_permissions(member, overwrite=overwrite)
    await send_public(interaction, f"🖼️ {member.mention} can now send pictures in {channel.mention}.")


@bot.tree.command(name="denypicture", description="Deny a member from sending pictures in a channel")
async def slash_denypicture(interaction: discord.Interaction, member: discord.Member, channel: discord.TextChannel):
    if not await owner_check(interaction):
        return

    overwrite = channel.overwrites_for(member)
    overwrite.attach_files = False
    await channel.set_permissions(member, overwrite=overwrite)
    await send_public(interaction, f"🚫 Picture uploads denied for {member.mention} in {channel.mention}.")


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

    # Owner's natural-language commands
    if is_owner(message.author):
        handled = await natural_command(message)
        if handled:
            return
    else:
        await moderate_message(message)

    # AI answers when mentioned
    if bot.user in message.mentions:
        question = re.sub(
            rf"<@!?{bot.user.id}>",
            "",
            message.content
        ).strip()

        if question:
            async with message.channel.typing():
                try:
                    answer = await ask_ai(message.guild, question)
                    await message.reply(answer[:1900], mention_author=False)
                except Exception as error:
                    print("AI error:", error)
                    await message.reply(
                        "May problema sa AI service ngayon. Subukan ulit mamaya.",
                        mention_author=False
                    )

    await bot.process_commands(message)


# ================= START =================

bot.run(TOKEN)
