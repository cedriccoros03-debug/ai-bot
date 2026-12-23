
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
from google import genai

# ================= CONFIG =================

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
OWNER_ID = int(os.getenv("OWNER_USER_ID", "0"))
LOG_CHANNEL_NAME = os.getenv("LOG_CHANNEL_NAME", "moderation-logs")

GEMINI_MODEL = os.getenv(
    "GEMINI_MODEL", "gemini-2.5-flash"
)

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

if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN")

if not GEMINI_KEY:
    raise RuntimeError("Missing GEMINI_API_KEY")

ai = genai.Client(api_key=GEMINI_KEY)

# ================= DATABASE =================

db = sqlite3.connect("sz_admin.sqlite3")
db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    guild_id INTEGER,
    user_id INTEGER,
    count INTEGER DEFAULT 0,
    PRIMARY KEY (guild_id, user_id)
)
""")

db.execute("""
CREATE TABLE IF NOT EXISTS ai_access (
    guild_id INTEGER,
    user_id INTEGER,
    PRIMARY KEY (guild_id, user_id)
)
""")

db.commit()

def get_warnings(guild_id, user_id):
    row = db.execute(
        "SELECT count FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()
    return row[0] if row else 0

def add_warning(guild_id, user_id):
    count = get_warnings(guild_id, user_id) + 1
    db.execute("""
    INSERT OR REPLACE INTO warnings
    (guild_id, user_id, count) VALUES (?, ?, ?)
    """, (guild_id, user_id, count))
    db.commit()
    return count

# ================= BOT =================

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.messages = True

bot = commands.Bot(command_prefix="!", intents=intents)

spam_tracker = defaultdict(deque)
picture_access = set()

def is_owner(user):
    return user.id == OWNER_ID

def is_admin(user):
    return user.guild_permissions.administrator or is_owner(user)

async def log_action(guild, message):
    if not guild:
        return
    channel = discord.utils.get(
        guild.text_channels, name=LOG_CHANNEL_NAME
    )
    if channel:
        try:
            await channel.send(message)
        except discord.HTTPException:
            pass

async def warn_member(member, reason):
    count = add_warning(member.guild.id, member.id)

    await log_action(
        member.guild,
        f"⚠️ {member.mention} received warning #{count}. Reason: {reason}"
    )

    try:
        await member.send(
            f"You received warning #{count} in {member.guild.name}. "
            f"Reason: {reason}"
        )
    except discord.HTTPException:
        pass

    if count >= 4:
        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Reached four warnings"
            )
            await log_action(
                member.guild,
                f"🔇 {member.mention} timed out for 24 hours."
            )
        except discord.HTTPException:
            pass

# ================= AUTOMOD =================

URL_PATTERN = re.compile(
    r"https?://[^\s<>]+|www\.[^\s<>]+",
    re.IGNORECASE
)

INVITE_PATTERN = re.compile(
    r"(discord\.gg/|discord\.com/invite/)",
    re.IGNORECASE
)

def allowed_link(url):
    if INVITE_PATTERN.search(url):
        return False

    if not ALLOWED_DOMAINS:
        return False

    clean = url.lower().replace("https://", "").replace("http://", "")
    host = clean.split("/")[0].split(":")[0]

    return any(
        host == domain or host.endswith("." + domain)
        for domain in ALLOWED_DOMAINS
    )

async def moderate_message(message):
    if not message.guild or message.author.bot:
        return

    if is_admin(message.author):
        return

    reason = None

    if message.reference and message.reference.message_id:
        reason = "Forwarded messages are not allowed"

    elif INVITE_PATTERN.search(message.content):
        reason = "Discord invites are not allowed"

    else:
        links = URL_PATTERN.findall(message.content)
        if any(not allowed_link(link) for link in links):
            reason = "Unauthorized link"

    if not reason and BAD_WORDS:
        words = re.findall(r"\b\w+\b", message.content.lower())
        if any(word in BAD_WORDS for word in words):
            reason = "Prohibited language"

    if not reason:
        now = time.monotonic()
        key = (message.guild.id, message.author.id)
        history = spam_tracker[key]
        history.append(now)

        while history and now - history[0] > 8:
            history.popleft()

        if len(history) >= 3:
            reason = "Spam detected"
            history.clear()

    if not reason and message.attachments:
        if message.author.id not in picture_access:
            reason = "Picture permission not granted"

    if reason:
        try:
            await message.delete()
        except discord.HTTPException:
            pass

        await warn_member(message.author, reason)

# ================= AI =================

async def ask_gemini(prompt):
    def generate():
        return ai.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt
        )

    response = await asyncio.to_thread(generate)
    return response.text or "No response received."

# ================= EVENTS =================

@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} commands")
    except Exception as error:
        print("Sync error:", error)

    print(f"Bot online: {bot.user}")

@bot.event
async def on_message(message):
    if message.author.bot:
        return

    await moderate_message(message)

    if message.guild and bot.user in message.mentions:
        if message.author.id == OWNER_ID:
            prompt = message.content.replace(
                f"<@{bot.user.id}>", ""
            ).strip()

            if prompt:
                try:
                    answer = await ask_gemini(prompt)
                    await message.reply(answer[:1900])
                except Exception:
                    await message.reply(
                        "May problema sa AI service ngayon. Subukan ulit mamaya."
                    )

    await bot.process_commands(message)

# ================= AI ACCESS =================

@bot.tree.command(name="ai_allow", description="Allow a member to use AI")
@app_commands.checks.has_permissions(administrator=True)
async def ai_allow(interaction: discord.Interaction, member: discord.Member):
    db.execute(
        "INSERT OR IGNORE INTO ai_access VALUES (?, ?)",
        (interaction.guild_id, member.id)
    )
    db.commit()
    await interaction.response.send_message(
        f"✅ {member.mention} can use AI."
    )

@bot.tree.command(name="ai_deny", description="Remove AI access")
@app_commands.checks.has_permissions(administrator=True)
async def ai_deny(interaction: discord.Interaction, member: discord.Member):
    db.execute(
        "DELETE FROM ai_access WHERE guild_id=? AND user_id=?",
        (interaction.guild_id, member.id)
    )
    db.commit()
    await interaction.response.send_message(
        f"AI access removed from {member.mention}."
    )

@bot.tree.command(name="ai", description="Ask Gemini AI")
@app_commands.describe(question="Your question")
async def ai_command(interaction: discord.Interaction, question: str):
    allowed = db.execute(
        "SELECT 1 FROM ai_access WHERE guild_id=? AND user_id=?",
        (interaction.guild_id, interaction.user.id)
    ).fetchone()

    if not allowed and not is_owner(interaction.user):
        await interaction.response.send_message(
            "❌ You do not have permission to use AI.",
            ephemeral=True
        )
        return

    await interaction.response.defer(thinking=True)

    try:
        answer = await ask_gemini(question)
        await interaction.followup.send(answer[:1900])
    except Exception:
        await interaction.followup.send(
            "May problema sa AI service ngayon. Subukan ulit mamaya."
        )

# ================= MODERATION =================

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str):
    count = await warn_member(member, reason)
    await interaction.response.send_message(
        f"⚠️ {member.mention} warned. Total: {count}"
    )

@bot.tree.command(name="warnings", description="Check member warnings")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    count = get_warnings(interaction.guild_id, member.id)
    await interaction.response.send_message(
        f"⚠️ {member.mention} has {count} warning(s)."
    )

@bot.tree.command(name="secondchance", description="Reset member warnings")
@app_commands.checks.has_permissions(moderate_members=True)
async def secondchance(interaction: discord.Interaction, member: discord.Member):
    db.execute(
        "DELETE FROM warnings WHERE guild_id=? AND user_id=?",
        (interaction.guild_id, member.id)
    )
    db.commit()
    await interaction.response.send_message(
        f"✅ Warnings reset for {member.mention}."
    )

@bot.tree.command(name="kick", description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason"):
    await member.kick(reason=reason)
    await interaction.response.send_message(
        f"👢 {member.mention} kicked. Reason: {reason}"
    )

@bot.tree.command(name="ban", description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason"):
    await member.ban(reason=reason)
    await interaction.response.send_message(
        f"🔨 {member.mention} banned. Reason: {reason}"
    )

@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout_member(interaction: discord.Interaction, member: discord.Member, minutes: int = 60):
    minutes = max(1, min(minutes, 40320))
    await member.timeout(timedelta(minutes=minutes))
    await interaction.response.send_message(
        f"🔇 {member.mention} timed out for {minutes} minutes."
    )

@bot.tree.command(name="untimeout", description="Remove timeout")
@app_commands.checks.has_permissions(moderate_members=True)
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    await member.timeout(None)
    await interaction.response.send_message(
        f"✅ Timeout removed for {member.mention}."
    )

# ================= PICTURE ACCESS =================

@bot.tree.command(name="allowpicture", description="Allow member to send pictures")
@app_commands.checks.has_permissions(manage_messages=True)
async def allowpicture(interaction: discord.Interaction, member: discord.Member):
    picture_access.add(member.id)
    await interaction.response.send_message(
        f"🖼️ Picture access allowed for {member.mention}."
    )

@bot.tree.command(name="denypicture", description="Remove picture permission")
@app_commands.checks.has_permissions(manage_messages=True)
async def denypicture(interaction: discord.Interaction, member: discord.Member):
    picture_access.discard(member.id)
    await interaction.response.send_message(
        f"Picture access removed for {member.mention}."
    )

# ================= CHANNEL COMMANDS =================

@bot.tree.command(name="lock", description="Lock a channel")
@app_commands.checks.has_permissions(manage_channels=True)
async def lock(interaction: discord.Interaction):
    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )
    overwrite.send_messages = False
    await interaction.channel.set_permissions(
        interaction.guild.default_role, overwrite=overwrite
    )
    await interaction.response.send_message("🔒 Channel locked.")

@bot.tree.command(name="unlock", description="Unlock a channel")
@app_commands.checks.has_permissions(manage_channels=True)
async def unlock(interaction: discord.Interaction):
    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )
    overwrite.send_messages = None
    await interaction.channel.set_permissions(
        interaction.guild.default_role, overwrite=overwrite
    )
    await interaction.response.send_message("🔓 Channel unlocked.")

@bot.tree.command(name="announce", description="Send an announcement")
@app_commands.checks.has_permissions(manage_messages=True)
async def announce(interaction: discord.Interaction, channel: discord.TextChannel, message: str):
    await channel.send(message)
    await interaction.response.send_message(
        "✅ Announcement sent.", ephemeral=True
    )

# ================= START =================

bot.run(TOKEN)
