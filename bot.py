
import os
import time
import sqlite3
import datetime
from collections import defaultdict, deque

import discord
from discord.ext import commands
from discord import app_commands
from openai import OpenAI

TOKEN = os.getenv("DISCORD_TOKEN")
AI_KEY = os.getenv("OPENAI_API_KEY")

if not TOKEN or not AI_KEY:
    raise RuntimeError("Missing DISCORD_TOKEN or OPENAI_API_KEY")

ai = OpenAI(api_key=AI_KEY)

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

MAX_WARNINGS = 4
db = sqlite3.connect("sz_agent.db")

db.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    guild_id INTEGER,
    user_id INTEGER,
    count INTEGER DEFAULT 0,
    PRIMARY KEY (guild_id, user_id)
)
""")
db.commit()

spam_messages = defaultdict(deque)
spam_cooldowns = {}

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

def can_moderate(interaction, member):
    if member.id in (interaction.user.id, interaction.guild.owner_id):
        return False
    return (
        member.top_role < interaction.user.top_role
        and member.top_role < interaction.guild.me.top_role
    )

async def give_warning(member, reason):
    count = get_warnings(member.guild.id, member.id) + 1
    set_warnings(member.guild.id, member.id, count)

    try:
        await member.send(
            f"⚠️ Warning {count}/{MAX_WARNINGS} in "
            f"{member.guild.name}\nReason: {reason}"
        )
    except discord.Forbidden:
        pass

    if count >= MAX_WARNINGS:
        try:
            await member.kick(reason="Reached 4 warnings: " + reason)
            return f"🚪 {member.mention} reached 4 warnings and was kicked."
        except discord.Forbidden:
            return f"⚠️ {member.mention} reached 4 warnings, but I cannot kick them."

    return f"⚠️ {member.mention}: Warning {count}/{MAX_WARNINGS}. {reason}"


@bot.event
async def on_ready():
    synced = await bot.tree.sync()
    print(f"SZ AGENT ONLINE: {bot.user}")
    print(f"Registered {len(synced)} commands")


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    if message.author.guild_permissions.manage_messages:
        await bot.process_commands(message)
        return

    key = (message.guild.id, message.author.id)
    now = time.monotonic()
    recent = spam_messages[key]
    recent.append(now)

    while recent and now - recent[0] > 8:
        recent.popleft()

    if len(recent) >= 5:
        recent.clear()

        if now - spam_cooldowns.get(key, 0) >= 20:
            spam_cooldowns[key] = now

            try:
                await message.delete()
            except (discord.Forbidden, discord.NotFound):
                pass

            result = await give_warning(
                message.author, "Automatic spam detection"
            )

            try:
                await message.channel.send(result, delete_after=10)
            except discord.Forbidden:
                pass

    await bot.process_commands(message)


@bot.tree.command(name="ping", description="Check bot status")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("💜 SZ AGENT is online!")


@bot.tree.command(name="ai", description="Chat with SZ Agent AI")
async def ai_chat(interaction: discord.Interaction, message: str):
    await interaction.response.defer(thinking=True)
    try:
        response = ai.responses.create(
            model="gpt-4.1-mini",
            instructions="You are SZ AGENT, a helpful Discord AI assistant.",
            input=message
        )
        await interaction.followup.send(
            (response.output_text or "No response received.")[:1900]
        )
    except Exception as error:
        print("AI error:", error)
        await interaction.followup.send("AI service unavailable.")


@bot.tree.command(name="emoji", description="Get emoji suggestions")
async def emoji(interaction: discord.Interaction, topic: str):
    await interaction.response.defer(thinking=True)
    try:
        response = ai.responses.create(
            model="gpt-4.1-mini",
            instructions="Suggest 8 relevant emojis with short labels.",
            input=topic
        )
        await interaction.followup.send(
            (response.output_text or "No emojis found.")[:1900]
        )
    except Exception as error:
        print("Emoji error:", error)
        await interaction.followup.send("Emoji assistant unavailable.")


@bot.tree.command(name="warn", description="Warn a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str):
    if not can_moderate(interaction, member):
        await interaction.response.send_message("Cannot moderate that member.", ephemeral=True)
        return
    await interaction.response.send_message(await give_warning(member, reason))


@bot.tree.command(name="warnings", description="Check member warnings")
@app_commands.checks.has_permissions(moderate_members=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    count = get_warnings(interaction.guild_id, member.id)
    await interaction.response.send_message(
        f"⚠️ {member.mention}: {count}/{MAX_WARNINGS} warnings."
    )


@bot.tree.command(name="secondchance", description="Reset member warnings")
@app_commands.checks.has_permissions(administrator=True)
async def secondchance(interaction: discord.Interaction, member: discord.Member):
    set_warnings(interaction.guild_id, member.id, 0)
    spam_messages.pop((interaction.guild_id, member.id), None)
    await interaction.response.send_message(
        f"💜 Second chance granted to {member.mention}. Warnings reset to 0."
    )


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not can_moderate(interaction, member):
        await interaction.response.send_message("Cannot kick that member.", ephemeral=True)
        return
    try:
        await member.kick(reason=reason)
        await interaction.response.send_message(f"🚪 Kicked {member.mention}.")
    except discord.Forbidden:
        await interaction.response.send_message("Missing kick permission.", ephemeral=True)


@bot.tree.command(name="ban", description="Ban a member")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if not can_moderate(interaction, member):
        await interaction.response.send_message("Cannot ban that member.", ephemeral=True)
        return
    try:
        await member.ban(reason=reason)
        await interaction.response.send_message(f"🔨 Banned {member.mention}.")
    except discord.Forbidden:
        await interaction.response.send_message("Missing ban permission.", ephemeral=True)


@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout_member(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason provided"):
    if not can_moderate(interaction, member):
        await interaction.response.send_message("Cannot timeout that member.", ephemeral=True)
        return
    try:
        until = discord.utils.utcnow() + datetime.timedelta(minutes=minutes)
        await member.timeout(until, reason=reason)
        await interaction.response.send_message(f"⏳ Timed out {member.mention} for {minutes} minutes.")
    except discord.Forbidden:
        await interaction.response.send_message("Missing timeout permission.", ephemeral=True)


@bot.tree.command(name="clear", description="Delete messages")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"🧹 Deleted {len(deleted)} messages.")


@bot.tree.command(name="addrole", description="Give a role to a member")
@app_commands.checks.has_permissions(manage_roles=True)
async def addrole(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    if role.is_default() or role.managed or role >= interaction.guild.me.top_role or role >= interaction.user.top_role:
        await interaction.response.send_message("Role hierarchy prevents this action.", ephemeral=True)
        return
    try:
        await member.add_roles(role, reason=f"Assigned by {interaction.user}")
        await interaction.response.send_message(f"✅ Added {role.mention} to {member.mention}.")
    except discord.Forbidden:
        await interaction.response.send_message("Missing role permission.", ephemeral=True)


@bot.tree.command(name="removerole", description="Remove a role from a member")
@app_commands.checks.has_permissions(manage_roles=True)
async def removerole(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    if role.is_default() or role.managed or role >= interaction.guild.me.top_role or role >= interaction.user.top_role:
        await interaction.response.send_message("Role hierarchy prevents this action.", ephemeral=True)
        return
    try:
        await member.remove_roles(role, reason=f"Removed by {interaction.user}")
        await interaction.response.send_message(f"✅ Removed {role.mention} from {member.mention}.")
    except discord.Forbidden:
        await interaction.response.send_message("Missing role permission.", ephemeral=True)


@bot.tree.command(name="lock", description="Lock this channel")
@app_commands.checks.has_permissions(manage_channels=True)
async def lock(interaction: discord.Interaction):
    overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = False
    await interaction.channel.set_permissions(interaction.guild.default_role, overwrite=overwrite)
    await interaction.response.send_message("🔒 Channel locked.")


@bot.tree.command(name="unlock", description="Unlock this channel")
@app_commands.checks.has_permissions(manage_channels=True)
async def unlock(interaction: discord.Interaction):
    overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = None
    await interaction.channel.set_permissions(interaction.guild.default_role, overwrite=overwrite)
    await interaction.response.send_message("🔓 Channel unlocked.")


@bot.tree.command(name="help", description="Show all SZ Agent commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="💜 SZ AI AGENT COMMANDS",
        description=(
            "**AI**\n"
            "`/ai` `/emoji` `/ping`\n\n"
            "**Moderation**\n"
            "`/warn` `/warnings` `/secondchance`\n"
            "`/kick` `/ban` `/timeout` `/clear`\n\n"
            "**Roles & Channels**\n"
            "`/addrole` `/removerole` `/lock` `/unlock`"
        ),
        color=discord.Color.purple()
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.error
async def command_error(interaction, error):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You don't have permission to use this command."
    else:
        print("Command error:", error)
        message = "Something went wrong. Check bot logs."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


bot.run(TOKEN)
