
import os
import json
import sqlite3
import asyncio
import discord
from discord.ext import commands
from discord import app_commands
from datetime import timedelta
from openai import OpenAI

TOKEN = os.getenv("DISCORD_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN")

ai = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Warning database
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


def get_warnings(guild_id, user_id):
    row = db.execute(
        "SELECT count FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()
    return row[0] if row else 0


def change_warning(guild_id, user_id, amount):
    db.execute("""
    INSERT INTO warnings (guild_id, user_id, count)
    VALUES (?, ?, ?)
    ON CONFLICT(guild_id, user_id)
    DO UPDATE SET count = count + excluded.count
    """, (guild_id, user_id, amount))
    db.commit()


def reset_warnings(guild_id, user_id):
    db.execute(
        "DELETE FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    )
    db.commit()


async def confirm_action(message, description):
    await message.reply(
        f"⚠️ Confirm this action: **{description}**\n"
        "Reply `CONFIRM` within 20 seconds to continue."
    )

    def check(m):
        return (
            m.author.id == message.author.id
            and m.channel.id == message.channel.id
        )

    try:
        reply = await bot.wait_for(
            "message", check=check, timeout=20
        )
        return reply.content.strip().upper() == "CONFIRM"
    except asyncio.TimeoutError:
        return False


def allowed(member, permission):
    return member.guild_permissions.administrator or getattr(
        member.guild_permissions, permission, False
    )


async def ask_ai(text):
    if not ai:
        raise RuntimeError("OPENAI_API_KEY is missing")

    response = ai.responses.create(
        model="gpt-4.1-mini",
        instructions="""
You are SZ Agent, a Discord server assistant.

Return ONLY valid JSON with these fields:
action, amount, minutes, reason, reply.

Allowed actions:
chat, clear, kick, ban, timeout,
warn, warnings, secondchance,
addrole, removerole, lock, unlock.

Only select a moderation action when the user
clearly asks for it. Otherwise select chat.

amount: number of messages to clear, maximum 100.
minutes: timeout duration, maximum 40320.
reason: short reason.
reply: short response.
Do not invent user IDs or role names.
""",
        input=text
    )

    return json.loads(response.output_text)


@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"SZ AGENT ONLINE: {bot.user}")


@bot.tree.command(name="ping", description="Check bot status")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        "🟢 SZ Agent is online!"
    )


@bot.tree.command(name="ai", description="Chat with SZ Agent")
@app_commands.describe(message="Your message")
async def ai_chat(interaction: discord.Interaction, message: str):
    await interaction.response.defer()
    try:
        result = await asyncio.to_thread(ask_ai, message)
        if asyncio.iscoroutine(result):
            result = await result
        await interaction.followup.send(
            result.get("reply", "Hello! I'm SZ Agent.")
        )
    except Exception:
        await interaction.followup.send(
            "AI service unavailable. Please try again later."
        )


@bot.tree.command(name="help", description="Show SZ Agent commands")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**SZ AGENT COMMANDS**\n"
        "• /ping\n"
        "• /ai\n"
        "• Mention me to request an action\n"
        "• clear, kick, ban, timeout\n"
        "• warn, warnings, secondchance\n"
        "• addrole, removerole, lock, unlock"
    )


@bot.event
async def on_message(message):
    if message.author.bot:
        return

    if bot.user not in message.mentions:
        await bot.process_commands(message)
        return

    if not message.guild:
        return

    content = message.content
    content = content.replace(f"<@{bot.user.id}>", "")
    content = content.replace(f"<@!{bot.user.id}>", "")
    content = content.strip()

    if not content:
        await message.reply("Hello! What can I do for you?")
        return

    try:
        result = await asyncio.to_thread(ask_ai, content)
        if asyncio.iscoroutine(result):
            result = await result
        action = result.get("action", "chat")
    except Exception as error:
        print("AI ERROR:", error)
        await message.reply(
            "Sorry, AI service unavailable. Try again later."
        )
        return

    guild = message.guild
    author = message.author
    members = [
        m for m in message.mentions
        if m.id != bot.user.id and not m.bot
    ]
    roles = message.role_mentions
    target = members[0] if members else None
    reason = result.get("reason") or "Requested by moderator"

    if action == "chat":
        await message.reply(result.get("reply", "How can I help?"))
        return

    if action == "clear":
        if not allowed(author, "manage_messages"):
            await message.reply("You need Manage Messages permission.")
            return

        amount = max(1, min(int(result.get("amount") or 10), 100))

        if not await confirm_action(message, f"clear {amount} messages"):
            await message.reply("Cancelled.")
            return

        deleted = await message.channel.purge(limit=amount + 1)
        await message.channel.send(
            f"🧹 Cleared {max(0, len(deleted)-1)} messages.",
            delete_after=5
        )
        return

    if action in ("kick", "ban", "timeout", "warn",
                  "warnings", "secondchance",
                  "addrole", "removerole") and not target:
        await message.reply("Please mention the member too.")
        return

    if target and target.id == author.id:
        await message.reply("You cannot target yourself.")
        return

    if action in ("kick", "ban", "timeout", "warn",
                  "secondchance", "addrole", "removerole"):
        if not isinstance(author, discord.Member):
            return

        if target.top_role >= guild.me.top_role:
            await message.reply("My role is not high enough for that member.")
            return

        if target.top_role >= author.top_role and author != guild.owner:
            await message.reply("You cannot moderate a member with an equal or higher role.")
            return

    if action == "kick":
        if not allowed(author, "kick_members"):
            await message.reply("You need Kick Members permission.")
            return

        if not await confirm_action(message, f"kick {target}"):
            await message.reply("Kick cancelled.")
            return

        await target.kick(reason=reason)
        await message.reply(f"👢 Kicked {target.mention}.")

    elif action == "ban":
        if not allowed(author, "ban_members"):
            await message.reply("You need Ban Members permission.")
            return

        if not await confirm_action(message, f"ban {target}"):
            await message.reply("Ban cancelled.")
            return

        await target.ban(reason=reason)
        await message.reply(f"🔨 Banned {target.mention}.")

    elif action == "timeout":
        if not allowed(author, "moderate_members"):
            await message.reply("You need Moderate Members permission.")
            return

        minutes = max(1, min(int(result.get("minutes") or 5), 40320))
        await target.timeout(timedelta(minutes=minutes), reason=reason)
        await message.reply(f"⏳ Timed out {target.mention} for {minutes} minutes.")

    elif action == "warn":
        if not allowed(author, "moderate_members"):
            await message.reply("You need Moderate Members permission.")
            return

        change_warning(guild.id, target.id, 1)
        count = get_warnings(guild.id, target.id)
        await message.reply(f"⚠️ {target.mention} has {count} warning(s).")

    elif action == "warnings":
        if not allowed(author, "moderate_members"):
            await message.reply("You need Moderate Members permission.")
            return

        count = get_warnings(guild.id, target.id)
        await message.reply(f"📋 {target.mention} has {count} warning(s).")

    elif action == "secondchance":
        if not allowed(author, "moderate_members"):
            await message.reply("You need Moderate Members permission.")
            return

        reset_warnings(guild.id, target.id)
        await message.reply(f"✅ Warnings reset for {target.mention}.")

    elif action in ("addrole", "removerole"):
        if not allowed(author, "manage_roles"):
            await message.reply("You need Manage Roles permission.")
            return

        if not roles:
            await message.reply("Please mention the role too.")
            return

        role = roles[0]

        if role >= guild.me.top_role or role >= author.top_role:
            await message.reply("That role is above your or my role.")
            return

        if action == "addrole":
            await target.add_roles(role)
            await message.reply(f"✅ Added {role.name} to {target.mention}.")
        else:
            await target.remove_roles(role)
            await message.reply(f"✅ Removed {role.name} from {target.mention}.")

    elif action in ("lock", "unlock"):
        if not allowed(author, "manage_channels"):
            await message.reply("You need Manage Channels permission.")
            return

        overwrite = message.channel.overwrites_for(guild.default_role)
        overwrite.send_messages = False if action == "lock" else None
        await message.channel.set_permissions(
            guild.default_role, overwrite=overwrite
        )

        await message.reply(
            "🔒 Channel locked." if action == "lock"
            else "🔓 Channel unlocked."
        )

    else:
        await message.reply("I couldn't identify that command.")


bot.run(TOKEN)
