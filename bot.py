
import os
import re
import sqlite3
import discord
from discord.ext import commands
from discord import app_commands
from datetime import timedelta

TOKEN = os.getenv("DISCORD_TOKEN")

if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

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


def has_permission(member, permission):
    return (
        member.guild_permissions.administrator
        or getattr(member.guild_permissions, permission, False)
    )


def get_target(message):
    return next(
        (m for m in message.mentions
         if bot.user and m.id != bot.user.id),
        None
    )


async def confirm(message, action):
    await message.reply(
        f"Confirm mo ba ang **{action}**? "
        "I-type ang `CONFIRM` sa loob ng 20 seconds."
    )

    def check(m):
        return (
            m.author.id == message.author.id
            and m.channel.id == message.channel.id
        )

    try:
        answer = await bot.wait_for(
            "message", check=check, timeout=20
        )
        return answer.content.strip().upper() == "CONFIRM"
    except TimeoutError:
        return False


async def moderate_check(message, target, permission):
    guild = message.guild
    actor = message.author
    me = guild.me

    if not has_permission(actor, permission):
        await message.reply(f"❌ Kailangan mo ng {permission.replace('_', ' ').title()} permission.")
        return False

    if target.id == actor.id or target == guild.owner:
        await message.reply("❌ Hindi puwedeng i-target ang sarili mo o ang server owner.")
        return False

    if me is None or target.top_role >= me.top_role:
        await message.reply("❌ Hindi sapat ang role position ng bot.")
        return False

    if actor != guild.owner and target.top_role >= actor.top_role:
        await message.reply("❌ Mas mataas o kapantay ang role ng target.")
        return False

    return True


@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"SZ AGENT ONLINE: {bot.user}")


@bot.tree.command(name="ping", description="Check SZ Agent status")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("🟢 SZ Agent is online!")


@bot.tree.command(name="help", description="Show SZ Agent commands")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**SZ AGENT – FREE MODE**\n"
        "Mention me with:\n"
        "• `clear` – clean messages\n"
        "• `kick @member` – kick member\n"
        "• `ban @member` – ban member\n"
        "• `timeout @member 10` – timeout for 10 minutes\n"
        "• `warn @member` – give warning\n"
        "• `warnings @member` – check warnings\n"
        "• `second chance @member` – reset warnings\n"
        "• `addrole @member @role` – add role\n"
        "• `removerole @member @role` – remove role\n"
        "• `lock` / `unlock` – channel control\n"
        "\nSlash commands: `/ping`, `/help`, `/clear`"
    )


@bot.tree.command(name="clear", description="Clear messages")
@app_commands.describe(amount="Number of messages, 1 to 100")
async def clear_slash(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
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


@bot.event
async def on_message(message):
    if message.author.bot:
        return

    if bot.user not in message.mentions or not message.guild:
        await bot.process_commands(message)
        return

    text = message.content
    text = re.sub(r"<@!?\d+>", "", text).strip().lower()
    words = text.split()

    if not words:
        await message.reply("Hello! I'm SZ Agent. Use `/help` to see my commands.")
        return

    action = words[0]
    if len(words) > 1 and words[:2] == ["second", "chance"]:
        action = "secondchance"

    if action in ("clear", "clean", "cleaning"):
        if not has_permission(message.author, "manage_messages"):
            await message.reply("❌ You need Manage Messages permission.")
            return

        amount = 10
        if len(words) > 1 and words[1].isdigit():
            amount = max(1, min(int(words[1]), 100))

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
            await message.reply("❌ You need Manage Channels permission.")
            return

        overwrite = message.channel.overwrites_for(
            message.guild.default_role
        )
        overwrite.send_messages = action == "lock"
        await message.channel.set_permissions(
            message.guild.default_role,
            overwrite=overwrite
        )
        await message.reply(
            "🔒 Channel locked." if action == "lock"
            else "🔓 Channel unlocked."
        )
        return

    target = get_target(message)

    if action in (
        "kick", "ban", "timeout", "warn",
        "warnings", "secondchance", "addrole", "removerole"
    ) and target is None:
        await message.reply("❌ Please mention the member too.")
        return

    if action in ("kick", "ban"):
        permission = "kick_members" if action == "kick" else "ban_members"
        if not await moderate_check(message, target, permission):
            return

        if not await confirm(message, f"{action} {target}"):
            await message.reply("Cancelled.")
            return

        if action == "kick":
            await target.kick(reason="SZ Agent moderator command")
        else:
            await target.ban(reason="SZ Agent moderator command")

        await message.reply(f"✅ {target.mention} has been {action}ed.")
        return

    if action == "timeout":
        if not await moderate_check(message, target, "moderate_members"):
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

    if action in ("warn", "warnings", "secondchance"):
        if not await moderate_check(message, target, "moderate_members"):
            return

        if action == "warn":
            add_warning(message.guild.id, target.id)
            await message.reply(
                f"⚠️ {target.mention} now has "
                f"{get_count(message.guild.id, target.id)} warning(s)."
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
            await message.reply("❌ You need Manage Roles permission.")
            return

        if not target or not message.role_mentions:
            await message.reply("Mention the member and the role.")
            return

        role = message.role_mentions[0]
        me = message.guild.me

        if (
            me is None
            or target.top_role >= me.top_role
            or role >= me.top_role
            or role >= message.author.top_role
            or role.is_default()
            or role.managed
        ):
            await message.reply("❌ Role hierarchy does not allow this action.")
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
        "Use `/help` to see the available commands."
    )


bot.run(TOKEN)
