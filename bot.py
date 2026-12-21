
import os
import re
import time
import sqlite3
import asyncio
import discord

from datetime import timedelta, datetime, timezone
from collections import defaultdict, deque
from discord.ext import commands, tasks
from discord import app_commands
from openai import OpenAI

# ==========================================
# CONFIGURATION
# ==========================================

TOKEN = os.getenv("DISCORD_TOKEN")
OPENAI_KEY = os.getenv("OPENAI_API_KEY")
AI_MODEL = os.getenv("AI_MODEL", "gpt-4.1-mini")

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

# Add your prohibited words here using commas
BAD_WORDS = [
    word.strip().lower()
    for word in os.getenv("BAD_WORDS", "").split(",")
    if word.strip()
]

# URL detection
URL_PATTERN = re.compile(
    r"(?i)(https?://|www\.|discord\.gg/|discord(?:app)?\.com/invite/|"
    r"\b[a-z0-9-]+\.(?:com|net|org|gg|io|dev|app|xyz|ph|site|"
    r"online|info|co|me|tv|link|cloud|github|pages)\b)"
)

spam_messages = defaultdict(lambda: deque())
last_questions = {}

# ==========================================
# DATABASE
# ==========================================

def setup_db():
    con = sqlite3.connect(DB)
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
            expires INTEGER,
            PRIMARY KEY (guild_id, channel_id, user_id)
        )
    """)
    con.commit()
    con.close()


def get_warnings(guild_id, user_id):
    con = sqlite3.connect(DB)
    row = con.execute(
        "SELECT count FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()
    con.close()
    return row[0] if row else 0


def set_warnings(guild_id, user_id, count):
    con = sqlite3.connect(DB)
    con.execute("""
        INSERT INTO warnings (guild_id, user_id, count)
        VALUES (?, ?, ?)
        ON CONFLICT(guild_id, user_id)
        DO UPDATE SET count=excluded.count
    """, (guild_id, user_id, count))
    con.commit()
    con.close()


# ==========================================
# PERMISSIONS
# ==========================================

def is_owner(ctx):
    return (
        ctx.guild is not None
        and ctx.author.id == ctx.guild.owner_id
    )


async def owner_slash(interaction: discord.Interaction):
    return (
        interaction.guild is not None
        and interaction.user.id == interaction.guild.owner_id
    )


async def public_log(guild, message):
    channel = discord.utils.get(
        guild.text_channels,
        name="moderation-logs"
    )

    if channel:
        try:
            await channel.send(message)
        except discord.HTTPException:
            pass


async def warning(member, reason):
    guild = member.guild
    count = get_warnings(guild.id, member.id) + 1
    set_warnings(guild.id, member.id, count)

    await public_log(
        guild,
        f"⚠️ **WARNING {count}/4**\n"
        f"Member: {member.mention}\n"
        f"Reason: {reason}"
    )

    try:
        await member.send(
            f"You received warning {count}/4 in {guild.name}.\n"
            f"Reason: {reason}"
        )
    except discord.HTTPException:
        pass

    if count >= 4:
        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached 4 moderation warnings"
            )
            await public_log(
                guild,
                f"⏳ **24-HOUR TIMEOUT**\n"
                f"Member: {member.mention}\n"
                f"Reason: Reached 4 warnings."
            )
        except discord.Forbidden:
            await public_log(
                guild,
                "⚠️ Could not timeout the member. Check bot permissions."
            )


# ==========================================
# BOT START
# ==========================================

@bot.event
async def on_ready():
    setup_db()

    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as e:
        print("Slash sync error:", e)

    print(f"Logged in as {bot.user}")
    print("SZ Agent is online!")


# ==========================================
# AUTOMATIC MODERATION
# ==========================================

@bot.event
async def on_message(message):

    if message.author.bot or not message.guild:
        return

    # Owner can send links and prohibited words.
    owner = message.author.id == message.guild.owner_id

    if not owner:

        # Block links
        if URL_PATTERN.search(message.content):
            try:
                await message.delete()
                await warning(message.author, "Unauthorized link sharing")
            except discord.Forbidden:
                pass
            return

        # Block configured bad words
        content = message.content.lower()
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
                await warning(message.author, "Prohibited language")
            except discord.Forbidden:
                pass
            return

        # Anti-spam: 3 messages in 8 seconds
        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        queue = spam_messages[key]

        while queue and now - queue[0][0] > 8:
            queue.popleft()

        queue.append((now, message))

        if len(queue) >= 3:
            to_delete = list(queue)
            queue.clear()

            for _, msg in to_delete:
                try:
                    await msg.delete()
                except discord.HTTPException:
                    pass

            await warning(message.author, "Repeated spam messages")
            return

    # Mention commands
    await bot.process_commands(message)

    # AI mention handling
    if bot.user in message.mentions and ai:
        command_words = (
            "clean", "clear", "kick", "ban", "timeout",
            "untimeout", "warnings", "secondchance",
            "announce", "imageaccess", "revokeimage", "help"
        )

        text = re.sub(r"<@!?\d+>", "", message.content).strip()
        first_word = text.split()[0].lower() if text else ""

        if first_word in command_words:
            return

        await answer_ai(message, text)


# ==========================================
# AI ASSISTANT
# ==========================================

async def answer_ai(message, question):

    if not question:
        await message.reply("Hello! Ask me anything about our server. 💜")
        return

    normalized = " ".join(question.lower().split())
    key = (message.guild.id, message.author.id)
    previous = last_questions.get(key)

    if previous and previous[0] == normalized and time.time() - previous[1] < 300:
        await message.reply(
            "Boss, nasagot ko na iyan kanina. 😂 "
            "Balikan mo muna ang previous answer ko!"
        )
        return

    last_questions[key] = (normalized, time.time())

    channels = [
        f"#{channel.name}"
        for channel in message.guild.text_channels
    ]

    server_info = ", ".join(channels)

    prompt = f"""
You are SZ Agent, a helpful Discord community assistant.

Answer in the language the member uses.
You can guide members around their Discord server.

Actual server text channels:
{server_info}

Never invent a channel name.
If you cannot identify the correct channel, tell the member to ask the server owner.
Give clear, friendly, useful answers.
Do not insult members for asking questions.
"""

    try:
        async with message.channel.typing():
            response = await asyncio.to_thread(
                ai.responses.create,
                model=AI_MODEL,
                instructions=prompt,
                input=question
            )

        answer = response.output_text or "Sorry, I couldn't generate an answer."
        await message.reply(answer[:1900])

    except Exception as e:
        print("AI error:", e)
        await message.reply("Sorry, the AI is temporarily unavailable.")


# ==========================================
# MENTION COMMANDS - OWNER ONLY
# ==========================================

@bot.command()
async def help(ctx):
    if not ctx.guild:
        return

    embed = discord.Embed(
        title="💜 SZ Agent Commands",
        description="Owner-only moderation commands.",
        color=discord.Color.purple()
    )

    embed.add_field(
        name="Cleaning",
        value="@SZ Agent clean 10",
        inline=False
    )
    embed.add_field(
        name="Kick",
        value="@SZ Agent kick @member reason",
        inline=False
    )
    embed.add_field(
        name="Ban",
        value="@SZ Agent ban @member reason",
        inline=False
    )
    embed.add_field(
        name="Timeout",
        value="@SZ Agent timeout @member 1d",
        inline=False
    )
    embed.add_field(
        name="Remove timeout",
        value="@SZ Agent untimeout @member",
        inline=False
    )
    embed.add_field(
        name="Warnings",
        value="@SZ Agent warnings @member",
        inline=False
    )
    embed.add_field(
        name="Second Chance",
        value="@SZ Agent second chance @member",
        inline=False
    )
    embed.add_field(
        name="Image Access",
        value="@SZ Agent imageaccess @member 10m",
        inline=False
    )
    embed.add_field(
        name="AI Assistant",
        value="@SZ Agent your question",
        inline=False
    )

    await ctx.send(embed=embed)


@bot.command()
async def clean(ctx, amount: int = 10):
    if not is_owner(ctx):
        return await ctx.reply("❌ Owner only.")

    amount = max(1, min(amount, 100))
    deleted = await ctx.channel.purge(limit=amount + 1)

    await ctx.send(
        f"🧹 **Chat Cleaned!**\n"
        f"Cleaned by: {ctx.author.mention}\n"
        f"Messages removed: {len(deleted) - 1}",
        delete_after=10
    )

    await public_log(
        ctx.guild,
        f"🧹 {ctx.author.mention} cleaned {len(deleted)-1} messages."
    )


@bot.command()
async def kick(ctx, member: discord.Member, *, reason="No reason given"):
    if not is_owner(ctx):
        return await ctx.reply("❌ Owner only.")

    if member.id == ctx.guild.owner_id or member.top_role >= ctx.author.top_role:
        return await ctx.reply("Cannot kick this member.")

    await member.kick(reason=reason)
    await public_log(ctx.guild, f"👢 {member} was kicked. Reason: {reason}")
    await ctx.send(f"👢 Kicked **{member}**.")


@bot.command()
async def ban(ctx, member: discord.Member, *, reason="No reason given"):
    if not is_owner(ctx):
        return await ctx.reply("❌ Owner only.")

    if member.id == ctx.guild.owner_id or member.top_role >= ctx.author.top_role:
        return await ctx.reply("Cannot ban this member.")

    await member.ban(reason=reason)
    await public_log(ctx.guild, f"🔨 {member} was banned. Reason: {reason}")
    await ctx.send(f"🔨 Banned **{member}**.")


@bot.command()
async def timeout(ctx, member: discord.Member, duration="1d"):
    if not is_owner(ctx):
        return await ctx.reply("❌ Owner only.")

    if member.id == ctx.guild.owner_id or member.top_role >= ctx.author.top_role:
        return await ctx.reply("Cannot timeout this member.")

    match = re.fullmatch(r"(\d+)(m|h|d)", duration.lower())
    if not match:
        return await ctx.reply("Use 10m, 2h, or 1d.")

    amount = int(match.group(1))
    unit = match.group(2)

    seconds = amount * {"m": 60, "h": 3600, "d": 86400}[unit]

    if seconds > 28 * 86400:
        return await ctx.reply("Maximum timeout is 28 days.")

    await member.timeout(timedelta(seconds=seconds))
    await public_log(ctx.guild, f"⏳ {member.mention} timed out for {duration}.")
    await ctx.send(f"⏳ Timed out {member.mention} for {duration}.")


@bot.command()
async def untimeout(ctx, member: discord.Member):
    if not is_owner(ctx):
        return await ctx.reply("❌ Owner only.")

    await member.timeout(None, reason="Owner removed timeout")
    await public_log(ctx.guild, f"🔓 Timeout removed for {member.mention}.")
    await ctx.send(f"🔓 Timeout removed for {member.mention}.")


@bot.command()
async def warnings(ctx, member: discord.Member):
    if not is_owner(ctx):
        return await ctx.reply("❌ Owner only.")

    count = get_warnings(ctx.guild.id, member.id)
    await ctx.send(f"⚠️ {member.mention} has **{count}/4 warnings**.")


@bot.command()
async def secondchance(ctx, member: discord.Member):
    if not is_owner(ctx):
        return await ctx.reply("❌ Owner only.")

    set_warnings(ctx.guild.id, member.id, 0)
    await member.timeout(None, reason="Second chance granted by owner")

    await public_log(
        ctx.guild,
        f"💜 **SECOND CHANCE**\n"
        f"Member: {member.mention}\n"
        f"Warnings cleared and timeout removed.\n"
        f"Granted by: {ctx.author.mention}"
    )
    await ctx.send(f"💜 Second chance given to {member.mention}!")


@bot.command()
async def announce(ctx, channel: discord.TextChannel, *, message):
    if not is_owner(ctx):
        return await ctx.reply("❌ Owner only.")

    embed = discord.Embed(
        title="📢 SERVER ANNOUNCEMENT",
        description=message,
        color=discord.Color.purple(),
        timestamp=datetime.now(timezone.utc)
    )
    embed.set_footer(text=f"Posted by {ctx.author}")

    await channel.send(embed=embed)
    await ctx.send("✅ Announcement published!")


# ==========================================
# TEMPORARY IMAGE ACCESS
# ==========================================

def parse_duration(value):
    match = re.fullmatch(r"(\d+)(m|h|d)", value.lower())
    if not match:
        return None

    amount = int(match.group(1))
    unit = match.group(2)
    seconds = amount * {"m": 60, "h": 3600, "d": 86400}[unit]

    if seconds > 7 * 86400:
        return None

    return seconds


async def restore_image_access(guild_id, channel_id, user_id):
    con = sqlite3.connect(DB)
    row = con.execute(
        """SELECT expires FROM image_access
        WHERE guild_id=? AND channel_id=? AND user_id=?""",
        (guild_id, channel_id, user_id)
    ).fetchone()
    con.close()

    if not row:
        return

    wait = max(0, row[0] - int(time.time()))
    await asyncio.sleep(wait)

    guild = bot.get_guild(guild_id)
    if not guild:
        return

    channel = guild.get_channel(channel_id)
    member = guild.get_member(user_id)

    if channel and member:
        overwrite = channel.overwrites_for(member)
        overwrite.attach_files = False
        try:
            await channel.set_permissions(member, overwrite=overwrite)
        except discord.HTTPException:
            pass

    con = sqlite3.connect(DB)
    con.execute(
        "DELETE FROM image_access WHERE guild_id=? AND channel_id=? AND user_id=?",
        (guild_id, channel_id, user_id)
    )
    con.commit()
    con.close()


@bot.command()
async def imageaccess(ctx, member: discord.Member, duration="10m"):
    if not is_owner(ctx):
        return await ctx.reply("❌ Owner only.")

    seconds = parse_duration(duration)
    if seconds is None:
        return await ctx.reply("Use 10m, 1h, or 1d. Maximum 7 days.")

    overwrite = ctx.channel.overwrites_for(member)
    overwrite.attach_files = True
    await ctx.channel.set_permissions(member, overwrite=overwrite)

    con = sqlite3.connect(DB)
    con.execute(
        """INSERT OR REPLACE INTO image_access
        (guild_id, channel_id, user_id, expires)
        VALUES (?, ?, ?, ?)""",
        (ctx.guild.id, ctx.channel.id, member.id, int(time.time()) + seconds)
    )
    con.commit()
    con.close()

    asyncio.create_task(
        restore_image_access(ctx.guild.id, ctx.channel.id, member.id)
    )

    await public_log(
        ctx.guild,
        f"🖼️ {member.mention} received temporary image access "
        f"for {duration} in {ctx.channel.mention}."
    )
    await ctx.send(f"🖼️ Image access granted to {member.mention} for {duration}.")


@bot.command()
async def revokeimage(ctx, member: discord.Member):
    if not is_owner(ctx):
        return await ctx.reply("❌ Owner only.")

    overwrite = ctx.channel.overwrites_for(member)
    overwrite.attach_files = False
    await ctx.channel.set_permissions(member, overwrite=overwrite)

    con = sqlite3.connect(DB)
    con.execute(
        "DELETE FROM image_access WHERE guild_id=? AND channel_id=? AND user_id=?",
        (ctx.guild.id, ctx.channel.id, member.id)
    )
    con.commit()
    con.close()

    await public_log(ctx.guild, f"🖼️ Image access revoked for {member.mention}.")
    await ctx.send(f"Image access revoked for {member.mention}.")


# ==========================================
# SLASH COMMANDS - OWNER ONLY
# ==========================================

@bot.tree.command(name="clean", description="Clean messages")
@app_commands.describe(amount="Number of messages to remove")
async def slash_clean(interaction: discord.Interaction, amount: int = 10):
    if not await owner_slash(interaction):
        return await interaction.response.send_message("Owner only.", ephemeral=True)

    amount = max(1, min(amount, 100))
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)

    await interaction.followup.send(f"🧹 Removed {len(deleted)} messages.")
    await public_log(interaction.guild, f"🧹 {interaction.user.mention} cleaned {len(deleted)} messages.")


@bot.tree.command(name="kick", description="Kick a member")
async def slash_kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason given"):
    if not await owner_slash(interaction):
        return await interaction.response.send_message("Owner only.", ephemeral=True)

    if member.id == interaction.guild.owner_id or member.top_role >= interaction.user.top_role:
        return await interaction.response.send_message("Cannot kick this member.", ephemeral=True)

    await member.kick(reason=reason)
    await interaction.response.send_message(f"👢 Kicked {member}.")
    await public_log(interaction.guild, f"👢 {member} kicked. Reason: {reason}")


@bot.tree.command(name="ban", description="Ban a member")
async def slash_ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason given"):
    if not await owner_slash(interaction):
        return await interaction.response.send_message("Owner only.", ephemeral=True)

    if member.id == interaction.guild.owner_id or member.top_role >= interaction.user.top_role:
        return await interaction.response.send_message("Cannot ban this member.", ephemeral=True)

    await member.ban(reason=reason)
    await interaction.response.send_message(f"🔨 Banned {member}.")
    await public_log(interaction.guild, f"🔨 {member} banned. Reason: {reason}")


@bot.tree.command(name="timeout", description="Timeout a member")
async def slash_timeout(interaction: discord.Interaction, member: discord.Member, duration: str = "1d"):
    if not await owner_slash(interaction):
        return await interaction.response.send_message("Owner only.", ephemeral=True)

    match = re.fullmatch(r"(\d+)(m|h|d)", duration.lower())
    if not match:
        return await interaction.response.send_message("Use 10m, 2h, or 1d.", ephemeral=True)

    seconds = int(match.group(1)) * {"m": 60, "h": 3600, "d": 86400}[match.group(2)]
    if seconds > 28 * 86400:
        return await interaction.response.send_message("Maximum 28 days.", ephemeral=True)

    await member.timeout(timedelta(seconds=seconds))
    await interaction.response.send_message(f"⏳ Timed out {member.mention}.")
    await public_log(interaction.guild, f"⏳ {member.mention} timed out for {duration}.")


@bot.tree.command(name="warnings", description="Check member warnings")
async def slash_warnings(interaction: discord.Interaction, member: discord.Member):
    if not await owner_slash(interaction):
        return await interaction.response.send_message("Owner only.", ephemeral=True)

    count = get_warnings(interaction.guild.id, member.id)
    await interaction.response.send_message(f"{member.mention}: {count}/4 warnings.")


@bot.tree.command(name="secondchance", description="Clear warnings and remove timeout")
async def slash_secondchance(interaction: discord.Interaction, member: discord.Member):
    if not await owner_slash(interaction):
        return await interaction.response.send_message("Owner only.", ephemeral=True)

    set_warnings(interaction.guild.id, member.id, 0)
    await member.timeout(None, reason="Second chance by owner")
    await interaction.response.send_message(f"💜 Second chance granted to {member.mention}!")
    await public_log(interaction.guild, f"💜 Second chance granted to {member.mention}.")


@bot.tree.command(name="announce", description="Send a server announcement")
async def slash_announce(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    title: str,
    message: str
):
    if not await owner_slash(interaction):
        return await interaction.response.send_message("Owner only.", ephemeral=True)

    embed = discord.Embed(
        title=title,
        description=message,
        color=discord.Color.purple()
    )
    embed.set_footer(text=f"Posted by {interaction.user}")

    await channel.send(embed=embed)
    await interaction.response.send_message("📢 Announcement published!")


@bot.tree.command(name="imageaccess", description="Give temporary image permission")
async def slash_imageaccess(
    interaction: discord.Interaction,
    member: discord.Member,
    duration: str = "10m"
):
    if not await owner_slash(interaction):
        return await interaction.response.send_message("Owner only.", ephemeral=True)

    seconds = parse_duration(duration)
    if seconds is None:
        return await interaction.response.send_message("Use 10m, 1h, or 1d.", ephemeral=True)

    channel = interaction.channel
    overwrite = channel.overwrites_for(member)
    overwrite.attach_files = True
    await channel.set_permissions(member, overwrite=overwrite)

    con = sqlite3.connect(DB)
    con.execute(
        "INSERT OR REPLACE INTO image_access VALUES (?, ?, ?, ?)",
        (interaction.guild.id, channel.id, member.id, int(time.time()) + seconds)
    )
    con.commit()
    con.close()

    asyncio.create_task(
        restore_image_access(interaction.guild.id, channel.id, member.id)
    )

    await interaction.response.send_message(f"🖼️ Image access granted to {member.mention} for {duration}.")
    await public_log(interaction.guild, f"🖼️ Image access granted to {member.mention} for {duration}.")


# ==========================================
# RESTART RECOVERY
# ==========================================

@bot.event
async def setup_hook():
    setup_db()

    con = sqlite3.connect(DB)
    rows = con.execute(
        "SELECT guild_id, channel_id, user_id FROM image_access"
    ).fetchall()
    con.close()

    for guild_id, channel_id, user_id in rows:
        asyncio.create_task(
            restore_image_access(guild_id, channel_id, user_id)
        )


# ==========================================
# RUN
# ==========================================

bot.run(TOKEN)
