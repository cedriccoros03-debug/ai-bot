
import os
import re
import time
import sqlite3
import asyncio
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord.ext import commands, tasks
from discord import app_commands
from google import genai

# ==========================================
# CONFIG
# ==========================================

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
OWNER_ID = int(os.getenv("OWNER_USER_ID", "0"))
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
DATABASE_PATH = os.getenv("DATABASE_PATH", "sz_admin.sqlite3")
LOG_CHANNEL_NAME = os.getenv("LOG_CHANNEL_NAME", "moderation-logs")

MUTED_ROLE_ID = int(os.getenv("MUTED_ROLE_ID", "0"))
ALLOWED_LINK_DOMAINS = [
    x.strip().lower()
    for x in os.getenv("ALLOWED_LINK_DOMAINS", "").split(",")
    if x.strip()
]
BAD_WORDS = [
    x.strip().lower()
    for x in os.getenv("BAD_WORDS", "").split(",")
    if x.strip()
]

SPAM_LIMIT = 3
SPAM_SECONDS = 8
MUTE_DAYS = 1000

if not TOKEN or not OWNER_ID:
    raise RuntimeError("Missing DISCORD_TOKEN or OWNER_USER_ID.")

ai = genai.Client(api_key=GEMINI_KEY) if GEMINI_KEY else None

# ==========================================
# DATABASE
# ==========================================

db = sqlite3.connect(DATABASE_PATH)
db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER,
    user_id INTEGER,
    moderator_id INTEGER,
    reason TEXT,
    created_at REAL
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS authorized_users (
    guild_id INTEGER,
    user_id INTEGER,
    added_by INTEGER,
    created_at REAL,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS ai_users (
    guild_id INTEGER,
    user_id INTEGER,
    added_by INTEGER,
    created_at REAL,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS picture_users (
    guild_id INTEGER,
    user_id INTEGER,
    added_by INTEGER,
    created_at REAL,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS mute_expirations (
    guild_id INTEGER,
    user_id INTEGER,
    expires_at REAL,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.commit()

# ==========================================
# BOT SETUP
# ==========================================

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.messages = True
intents.message_content = True
intents.moderation = True

bot = commands.Bot(command_prefix="!", intents=intents)

spam_tracker = defaultdict(deque)

# ==========================================
# DATABASE HELPERS
# ==========================================

def is_owner(user):
    return user.id == OWNER_ID

def is_authorized(guild_id, user_id):
    if user_id == OWNER_ID:
        return True
    result = db.execute(
        "SELECT 1 FROM authorized_users WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()
    return result is not None

def is_ai_allowed(guild_id, user_id):
    return db.execute(
        "SELECT 1 FROM ai_users WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone() is not None

def picture_allowed(guild_id, user_id):
    return db.execute(
        "SELECT 1 FROM picture_users WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone() is not None

def get_warning_count(guild_id, user_id):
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

def add_mute_expiration(guild_id, user_id):
    expires = time.time() + MUTE_DAYS * 86400
    db.execute("""
        INSERT OR REPLACE INTO mute_expirations
        (guild_id, user_id, expires_at) VALUES (?, ?, ?)
    """, (guild_id, user_id, expires))
    db.commit()

def remove_mute_expiration(guild_id, user_id):
    db.execute(
        "DELETE FROM mute_expirations WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    )
    db.commit()

# ==========================================
# PERMISSIONS AND LOGS
# ==========================================

def can_moderate(guild, moderator, member):
    if member.id == guild.owner_id or member.id == OWNER_ID:
        return False
    if member.id == moderator.id:
        return False
    if member.top_role >= moderator.top_role:
        return False
    if member.top_role >= guild.me.top_role:
        return False
    return True

async def log_action(guild, text):
    channel = discord.utils.get(
        guild.text_channels, name=LOG_CHANNEL_NAME
    )
    if channel:
        try:
            await channel.send(text)
        except discord.Forbidden:
            pass

async def require_authorized(interaction):
    if not interaction.guild:
        return False
    if not is_authorized(interaction.guild.id, interaction.user.id):
        await interaction.response.send_message(
            "❌ You are not authorized to use this command.",
            ephemeral=True
        )
        return False
    return True

async def require_owner(interaction):
    if not is_owner(interaction.user):
        await interaction.response.send_message(
            "❌ Owner only command.",
            ephemeral=True
        )
        return False
    return True

async def check_target(interaction, member):
    if not can_moderate(interaction.guild, interaction.user, member):
        await interaction.followup.send(
            "❌ You cannot moderate this member because of role hierarchy or target restrictions.",
            ephemeral=True
        )
        return False
    return True

# ==========================================
# WARNING AND MUTED ROLE
# ==========================================

async def apply_warning(guild, member, moderator, reason):
    db.execute("""
        INSERT INTO warnings
        (guild_id, user_id, moderator_id, reason, created_at)
        VALUES (?, ?, ?, ?, ?)
    """, (guild.id, member.id, moderator.id, reason, time.time()))
    db.commit()

    count = get_warning_count(guild.id, member.id)

    await log_action(
        guild,
        f"⚠️ **Warning {count}/4**\n"
        f"Member: {member.mention}\n"
        f"Moderator: {moderator.mention}\n"
        f"Reason: {reason}"
    )

    if count >= 4:
        role = guild.get_role(MUTED_ROLE_ID) if MUTED_ROLE_ID else None

        if role:
            try:
                await member.add_roles(role, reason="Reached 4 warnings")
                add_mute_expiration(guild.id, member.id)
                await log_action(
                    guild,
                    f"🔇 {member.mention} received the Muted role for {MUTE_DAYS} days."
                )
                return f"⚠️ Warning {count}/4. Muted for {MUTE_DAYS} days."
            except discord.Forbidden:
                return "⚠️ Warning added, but I cannot assign the Muted role. Check my role permissions and hierarchy."

        return "⚠️ Warning added, but MUTED_ROLE_ID is not configured."

    return f"⚠️ Warning {count}/4 added."

async def give_second_chance(guild, member, moderator):
    if not is_authorized(guild.id, moderator.id):
        return "❌ You are not authorized."
    if member.id == moderator.id:
        return "❌ You cannot give yourself a Second Chance."
    if member.id in (guild.owner_id, OWNER_ID):
        return "❌ This member is protected."

    clear_warnings(guild.id, member.id)
    remove_mute_expiration(guild.id, member.id)

    try:
        await member.timeout(None, reason="Second Chance")
    except discord.Forbidden:
        pass

    role = guild.get_role(MUTED_ROLE_ID) if MUTED_ROLE_ID else None
    if role and role in member.roles:
        try:
            await member.remove_roles(role, reason="Second Chance")
        except discord.Forbidden:
            return "⚠️ Warnings cleared, but I cannot remove the Muted role."

    await log_action(
        guild,
        f"✨ Second Chance given to {member.mention} by {moderator.mention}."
    )
    return f"✨ Second Chance given to {member.mention}. Warnings cleared."

# ==========================================
# LINK AND CONTENT FILTER
# ==========================================

URL_PATTERN = re.compile(
    r"(https?://\S+|www\.\S+|discord\.gg/\S+|discord(?:app)?\.com/invite/\S+|"
    r"\b[a-zA-Z0-9-]+\.(?:com|net|org|gg|io|co|ph|xyz|me|site|app|dev)\b)",
    re.IGNORECASE
)

def is_discord_invite(text):
    return bool(re.search(
        r"(discord\.gg/|discord(?:app)?\.com/invite/)",
        text,
        re.IGNORECASE
    ))

def is_blocked_link(text):
    if is_discord_invite(text):
        return True

    links = URL_PATTERN.findall(text)
    if not links:
        return False

    if not ALLOWED_LINK_DOMAINS:
        return True

    for link in links:
        clean = link.lower().replace("https://", "").replace("http://", "")
        clean = clean.replace("www.", "").split("/")[0].split("?")[0]

        allowed = any(
            clean == domain or clean.endswith("." + domain)
            for domain in ALLOWED_LINK_DOMAINS
        )
        if not allowed:
            return True

    return False

def has_bad_word(text):
    lowered = text.lower()
    return any(word in lowered for word in BAD_WORDS)

# ==========================================
# AUTOMOD
# ==========================================

async def moderate_message(message):
    if not message.guild or message.author.bot:
        return

    if is_authorized(message.guild.id, message.author.id):
        return

    member = message.author

    # Block unauthorized attachments/images
    if message.attachments and not picture_allowed(
        message.guild.id, member.id
    ):
        try:
            await message.delete()
            await apply_warning(
                message.guild, member, message.guild.me,
                "Unauthorized attachment"
            )
        except discord.Forbidden:
            pass
        return

    # Block unauthorized links
    if is_blocked_link(message.content):
        try:
            await message.delete()
            await apply_warning(
                message.guild, member, message.guild.me,
                "Unauthorized link"
            )
        except discord.Forbidden:
            pass
        return

    # Bad-word filter
    if has_bad_word(message.content):
        try:
            await message.delete()
            await apply_warning(
                message.guild, member, message.guild.me,
                "Inappropriate language"
            )
        except discord.Forbidden:
            pass
        return

    # Repeated message detector
    normalized = " ".join(message.content.lower().split())
    if not normalized:
        return

    key = (message.guild.id, member.id)
    now = time.time()
    history = spam_tracker[key]

    while history and now - history[0][0] > SPAM_SECONDS:
        history.popleft()

    history.append((now, normalized, message))

    matching = [
        item for item in history
        if item[1] == normalized
    ]

    if len(matching) >= SPAM_LIMIT:
        spam_tracker[key].clear()

        for _, _, msg in matching:
            try:
                await msg.delete()
            except (discord.NotFound, discord.Forbidden):
                pass

        try:
            await member.timeout(
                timedelta(hours=24),
                reason="Repeated identical messages"
            )
            await log_action(
                message.guild,
                f"🚫 {member.mention} timed out for 24 hours due to repeated messages."
            )
        except discord.Forbidden:
            await log_action(
                message.guild,
                f"⚠️ Could not timeout {member.mention}; check bot permissions."
            )

# ==========================================
# MODERATION HELPERS
# ==========================================

async def delete_messages(channel, amount, before=None):
    amount = max(1, min(int(amount), 100))
    deleted = await channel.purge(
        limit=amount,
        before=before,
        reason="Message cleanup"
    )
    return len(deleted)

async def lock_channel(channel):
    overwrite = channel.overwrites_for(channel.guild.default_role)
    overwrite.send_messages = False
    await channel.set_permissions(
        channel.guild.default_role,
        overwrite=overwrite,
        reason="Channel locked"
    )

async def unlock_channel(channel):
    overwrite = channel.overwrites_for(channel.guild.default_role)
    overwrite.send_messages = None
    await channel.set_permissions(
        channel.guild.default_role,
        overwrite=overwrite,
        reason="Channel unlocked"
    )

# ==========================================
# OWNER ACCESS MANAGEMENT
# ==========================================

def set_access(table, guild_id, user_id, added_by, enabled):
    if enabled:
        db.execute(
            f"INSERT OR REPLACE INTO {table} VALUES (?, ?, ?, ?)",
            (guild_id, user_id, added_by, time.time())
        )
    else:
        db.execute(
            f"DELETE FROM {table} WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)
        )
    db.commit()

# ==========================================
# NATURAL MENTION COMMANDS
# ==========================================

async def execute_natural_command(message):
    guild = message.guild
    if not guild or not is_authorized(guild.id, message.author.id):
        return False

    content = re.sub(
        r"<@!?\d+>", "", message.content
    ).strip().lower()

    members = message.mentions
    target = members[0] if members else None

    # DELETE
    if re.search(r"\b(delete|clear|purge|burahin)\b", content):
        numbers = re.findall(r"\d+", content)
        amount = int(numbers[-1]) if numbers else 10
        amount = max(1, min(amount, 100))

        try:
            count = await delete_messages(
                message.channel, amount, before=message
            )
            try:
                await message.delete()
            except discord.Forbidden:
                pass
            response = await message.channel.send(
                f"🧹 Deleted {count} messages."
            )
            await asyncio.sleep(5)
            try:
                await response.delete()
            except discord.Forbidden:
                pass
        except discord.Forbidden:
            await message.reply("❌ I cannot delete messages here.")
        return True

    # LOCK / UNLOCK
    if re.search(r"\block\b", content):
        try:
            await lock_channel(message.channel)
            await message.reply("🔒 Channel locked.")
        except discord.Forbidden:
            await message.reply("❌ I cannot manage this channel.")
        return True

    if re.search(r"\bunlock\b", content):
        try:
            await unlock_channel(message.channel)
            await message.reply("🔓 Channel unlocked.")
        except discord.Forbidden:
            await message.reply("❌ I cannot manage this channel.")
        return True

    # OWNER-ONLY ACCESS COMMANDS
    owner_action = (
        "authorize", "unauthorize", "ai allow", "ai deny",
        "allowpicture", "denypicture"
    )
    if any(x in content for x in owner_action):
        if not is_owner(message.author):
            await message.reply("❌ Owner only command.")
            return True
        if not target:
            await message.reply("❌ Mention a member.")
            return True

        if "unauthorize" in content:
            set_access("authorized_users", guild.id, target.id, OWNER_ID, False)
            response = "Authorization removed."
        elif "authorize" in content:
            set_access("authorized_users", guild.id, target.id, OWNER_ID, True)
            response = "Member authorized."
        elif "ai allow" in content:
            set_access("ai_users", guild.id, target.id, OWNER_ID, True)
            response = "AI access enabled."
        elif "ai deny" in content:
            set_access("ai_users", guild.id, target.id, OWNER_ID, False)
            response = "AI access disabled."
        elif "allowpicture" in content:
            set_access("picture_users", guild.id, target.id, OWNER_ID, True)
            response = "Picture access enabled."
        else:
            set_access("picture_users", guild.id, target.id, OWNER_ID, False)
            response = "Picture access disabled."

        await message.reply(f"✅ {response}")
        return True

    if not target:
        return False

    if not can_moderate(guild, message.author, target):
        await message.reply("❌ You cannot moderate this member.")
        return True

    if "second chance" in content or "secondchance" in content:
        await message.reply(
            await give_second_chance(guild, target, message.author)
        )
    elif re.search(r"\bwarn\b", content):
        await message.reply(
            await apply_warning(
                guild, target, message.author, "Moderator warning"
            )
        )
    elif re.search(r"\bkick\b", content):
        try:
            await target.kick(reason=f"By {message.author}")
            await message.reply(f"👢 Kicked {target}.")
        except discord.Forbidden:
            await message.reply("❌ I cannot kick this member.")
    elif re.search(r"\bban\b", content):
        try:
            await target.ban(reason=f"By {message.author}")
            await message.reply(f"🔨 Banned {target}.")
        except discord.Forbidden:
            await message.reply("❌ I cannot ban this member.")
    elif re.search(r"\btimeout\b", content):
        numbers = re.findall(r"\d+", content)
        minutes = max(1, min(int(numbers[-1]) if numbers else 10, 40320))
        try:
            await target.timeout(
                timedelta(minutes=minutes),
                reason=f"By {message.author}"
            )
            await message.reply(
                f"⏳ {target.mention} timed out for {minutes} minutes."
            )
        except discord.Forbidden:
            await message.reply("❌ I cannot timeout this member.")
    elif "untimeout" in content or "remove timeout" in content:
        try:
            await target.timeout(None, reason=f"By {message.author}")
            await message.reply(f"✅ Timeout removed for {target.mention}.")
        except discord.Forbidden:
            await message.reply("❌ I cannot remove the timeout.")

    return True

# ==========================================
# SLASH COMMANDS
# ==========================================

@bot.tree.command(name="delete", description="Delete recent messages")
@app_commands.describe(amount="Number of messages, maximum 100")
async def slash_delete(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    if not await require_authorized(interaction):
        return
    if not interaction.channel.permissions_for(interaction.guild.me).manage_messages:
        await interaction.response.send_message(
            "❌ I need Manage Messages permission.", ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True)
    try:
        count = await delete_messages(interaction.channel, amount)
        await interaction.followup.send(
            f"🧹 Deleted {count} messages.", ephemeral=True
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "❌ I cannot delete messages.", ephemeral=True
        )

@bot.tree.command(name="warn", description="Warn a member")
async def slash_warn(interaction: discord.Interaction, member: discord.Member, reason: str = "Rule violation"):
    if not await require_authorized(interaction):
        return
    if not await check_target(interaction, member):
        return
    result = await apply_warning(
        interaction.guild, member, interaction.user, reason
    )
    await interaction.response.send_message(result, ephemeral=True)

@bot.tree.command(name="warnings", description="Check a member's warnings")
async def slash_warnings(interaction: discord.Interaction, member: discord.Member):
    if not await require_authorized(interaction):
        return
    count = get_warning_count(interaction.guild.id, member.id)
    await interaction.response.send_message(
        f"⚠️ {member.mention} has {count}/4 warnings.",
        ephemeral=True
    )

@bot.tree.command(name="secondchance", description="Clear warnings and remove mute")
async def slash_secondchance(interaction: discord.Interaction, member: discord.Member):
    if not await require_authorized(interaction):
        return
    if member.id == interaction.user.id:
        await interaction.response.send_message(
            "❌ You cannot give yourself a Second Chance.", ephemeral=True
        )
        return
    result = await give_second_chance(
        interaction.guild, member, interaction.user
    )
    await interaction.response.send_message(result, ephemeral=True)

@bot.tree.command(name="kick", description="Kick a member")
async def slash_kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await require_authorized(interaction):
        return
    if not await check_target(interaction, member):
        return
    try:
        await member.kick(reason=reason)
        await interaction.response.send_message(
            f"👢 Kicked {member}.", ephemeral=True
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ I cannot kick this member.", ephemeral=True
        )

@bot.tree.command(name="ban", description="Ban a member")
async def slash_ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not await require_authorized(interaction):
        return
    if not await check_target(interaction, member):
        return
    try:
        await member.ban(reason=reason)
        await interaction.response.send_message(
            f"🔨 Banned {member}.", ephemeral=True
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ I cannot ban this member.", ephemeral=True
        )

@bot.tree.command(name="timeout", description="Timeout a member")
async def slash_timeout(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason provided"):
    if not await require_authorized(interaction):
        return
    if not await check_target(interaction, member):
        return
    try:
        await member.timeout(timedelta(minutes=minutes), reason=reason)
        await interaction.response.send_message(
            f"⏳ Timed out {member.mention} for {minutes} minutes.",
            ephemeral=True
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ I cannot timeout this member.", ephemeral=True
        )

@bot.tree.command(name="untimeout", description="Remove a member timeout")
async def slash_untimeout(interaction: discord.Interaction, member: discord.Member):
    if not await require_authorized(interaction):
        return
    if not await check_target(interaction, member):
        return
    try:
        await member.timeout(None, reason="Timeout removed by staff")
        await interaction.response.send_message(
            f"✅ Timeout removed for {member.mention}.", ephemeral=True
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ I cannot remove this timeout.", ephemeral=True
        )

@bot.tree.command(name="lock", description="Lock this channel")
async def slash_lock(interaction: discord.Interaction):
    if not await require_authorized(interaction):
        return
    try:
        await lock_channel(interaction.channel)
        await interaction.response.send_message("🔒 Channel locked.")
    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ I cannot lock this channel.", ephemeral=True
        )

@bot.tree.command(name="unlock", description="Unlock this channel")
async def slash_unlock(interaction: discord.Interaction):
    if not await require_authorized(interaction):
        return
    try:
        await unlock_channel(interaction.channel)
        await interaction.response.send_message("🔓 Channel unlocked.")
    except discord.Forbidden:
        await interaction.response.send_message(
            "❌ I cannot unlock this channel.", ephemeral=True
        )

# ==========================================
# OWNER-ONLY SLASH COMMANDS
# ==========================================

async def owner_access_command(interaction, table, member, enabled, label):
    if not await require_owner(interaction):
        return
    set_access(
        table, interaction.guild.id, member.id, interaction.user.id, enabled
    )
    state = "enabled" if enabled else "disabled"
    await interaction.response.send_message(
        f"✅ {label} {state} for {member.mention}.",
        ephemeral=True
    )

@bot.tree.command(name="authorize", description="Authorize a moderator")
async def slash_authorize(interaction: discord.Interaction, member: discord.Member):
    await owner_access_command(
        interaction, "authorized_users", member, True, "Authorization"
    )

@bot.tree.command(name="unauthorize", description="Remove moderator authorization")
async def slash_unauthorize(interaction: discord.Interaction, member: discord.Member):
    await owner_access_command(
        interaction, "authorized_users", member, False, "Authorization"
    )

@bot.tree.command(name="ai_allow", description="Allow a member to use AI")
async def slash_ai_allow(interaction: discord.Interaction, member: discord.Member):
    await owner_access_command(interaction, "ai_users", member, True, "AI access")

@bot.tree.command(name="ai_deny", description="Deny a member AI access")
async def slash_ai_deny(interaction: discord.Interaction, member: discord.Member):
    await owner_access_command(interaction, "ai_users", member, False, "AI access")

@bot.tree.command(name="allowpicture", description="Allow a member to send pictures")
async def slash_allowpicture(interaction: discord.Interaction, member: discord.Member):
    await owner_access_command(
        interaction, "picture_users", member, True, "Picture access"
    )

@bot.tree.command(name="denypicture", description="Deny a member picture access")
async def slash_denypicture(interaction: discord.Interaction, member: discord.Member):
    await owner_access_command(
        interaction, "picture_users", member, False, "Picture access"
    )

@bot.tree.command(name="authorized", description="Show authorized moderators")
async def slash_authorized(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return
    rows = db.execute(
        "SELECT user_id FROM authorized_users WHERE guild_id=?",
        (interaction.guild.id,)
    ).fetchall()
    names = [f"<@{row[0]}>" for row in rows]
    await interaction.response.send_message(
        "👮 **Authorized members:**\n" + ("\n".join(names) if names else "None"),
        ephemeral=True
    )

# ==========================================
# MUTE EXPIRATION TASK
# ==========================================

@tasks.loop(minutes=10)
async def check_mute_expirations():
    now = time.time()
    rows = db.execute(
        "SELECT guild_id, user_id FROM mute_expirations WHERE expires_at<=?",
        (now,)
    ).fetchall()

    for guild_id, user_id in rows:
        guild = bot.get_guild(guild_id)
        if not guild:
            continue

        member = guild.get_member(user_id)
        role = guild.get_role(MUTED_ROLE_ID) if MUTED_ROLE_ID else None

        if member and role and role in member.roles:
            try:
                await member.remove_roles(role, reason="Mute duration expired")
            except discord.Forbidden:
                continue

        remove_mute_expiration(guild_id, user_id)

@check_mute_expirations.before_loop
async def before_mute_task():
    await bot.wait_until_ready()

# ==========================================
# AI CHAT
# ==========================================

async def ask_gemini(prompt):
    if not ai:
        return "AI service is not configured."
    try:
        result = await asyncio.to_thread(
            ai.models.generate_content,
            model=GEMINI_MODEL,
            contents=prompt
        )
        return result.text or "I could not generate a response."
    except Exception as error:
        print("GEMINI ERROR:", repr(error))
        return "May problema sa AI service ngayon. Subukan ulit mamaya."

# ==========================================
# EVENTS
# ==========================================

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} ({bot.user.id})")
    if not check_mute_expirations.is_running():
        check_mute_expirations.start()

@bot.event
async def on_message(message):
    if message.author.bot:
        return

    await moderate_message(message)

    if bot.user and bot.user in message.mentions:
        handled = await execute_natural_command(message)
        if handled:
            return

        if message.guild and is_ai_allowed(
            message.guild.id, message.author.id
        ):
            prompt = re.sub(
                r"<@!?\d+>", "", message.content
            ).strip()
            if prompt:
                answer = await ask_gemini(prompt)
                await message.reply(answer[:1900])

    await bot.process_commands(message)

# ==========================================
# SYNC AND START
# ==========================================

@bot.event
async def setup_hook():
    synced = await bot.tree.sync()
    print(f"Synced {len(synced)} slash commands.")

bot.run(TOKEN)
