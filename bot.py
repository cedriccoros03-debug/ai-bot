import os
import re
import time
import sqlite3
import unicodedata
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord.ext import commands
from discord import app_commands

TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing from Railway Variables.")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(command_prefix="!", intents=intents)

# ---------------- DATABASE ----------------

DB = sqlite3.connect("warnings.db")
DB.execute("""
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
)
""")
DB.commit()

def add_warning(guild_id, user_id, moderator_id, reason):
    DB.execute(
        "INSERT INTO warnings (guild_id, user_id, moderator_id, reason) VALUES (?, ?, ?, ?)",
        (guild_id, user_id, moderator_id, reason)
    )
    DB.commit()
    return get_warning_count(guild_id, user_id)

def get_warning_count(guild_id, user_id):
    row = DB.execute(
        "SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ).fetchone()
    return row[0]

def get_warning_reasons(guild_id, user_id):
    return DB.execute(
        "SELECT reason, created_at FROM warnings WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 8",
        (guild_id, user_id)
    ).fetchall()

def clear_warnings(guild_id, user_id):
    DB.execute("DELETE FROM warnings WHERE guild_id=? AND user_id=?", (guild_id, user_id))
    DB.commit()

# ---------------- SETTINGS / FILTERS ----------------

# Palawakin ang listahang ito kapag may bagong salitang kailangang i-filter.
BAD_WORDS = [
    "putangina", "putang ina", "tangina", "tang ina", "gago", "tanga",
    "bobo", "ulol", "pakyu", "fuck", "fucking", "fuk", "fck", "shit",
    "bullshit", "bitch", "asshole", "bastard", "motherfucker", "dumbass",
    "stupid", "idiot", "nega", "piss off", "son of a bitch"
]

PROMO_WORDS = [
    "join my server", "join our server", "subscribe to my", "follow my",
    "check out my server", "promote", "promotion", "advertise", "advertisement",
    "use my code", "referral code", "discount code", "buy from me",
    "visit my website", "follow me on", "add me on"
]

URL_RE = re.compile(
    r"(https?://\S+|www\.\S+|discord\.gg/\S+|discord(?:app)?\.com/invite/\S+)",
    re.IGNORECASE
)

# Cache ng magkakaparehong sunod-sunod na messages.
spam_cache = defaultdict(lambda: deque(maxlen=3))
# Para hindi magbigay ng maraming warning sa iisang spam burst.
spam_warned_until = {}

# Para maalala ang kamakailang tanong at maiwasan ang paulit-ulit na sagot.
recent_questions = {}

def normalize_text(value):
    value = unicodedata.normalize("NFKC", value.lower())
    value = re.sub(r"<@!?\\d+>", " ", value)
    value = re.sub(r"[^a-z0-9]", "", value)
    return value

def contains_bad_word(content):
    normalized = normalize_text(content)
    for word in BAD_WORDS:
        candidate = normalize_text(word)
        if candidate and candidate in normalized:
            return True
    return False

def is_owner(member):
    return bool(member.guild and member.id == member.guild.owner_id)

def is_moderator(member):
    return (
        member.guild_permissions.administrator
        or member.guild_permissions.manage_messages
        or member.guild_permissions.moderate_members
    )

def can_manage_target(guild, actor, target):
    if target.id == guild.owner_id or target.id == actor.id:
        return False
    if actor.id != guild.owner_id and target.top_role >= actor.top_role:
        return False
    if guild.me and target.top_role >= guild.me.top_role:
        return False
    return True

async def send_warning_notice(message, reason):
    count = add_warning(
        message.guild.id, message.author.id,
        bot.user.id if bot.user else 0, reason
    )
    try:
        await message.channel.send(
            f"⚠️ {message.author.mention}, na-delete ang mensahe mo.\n"
            f"**Dahilan:** {reason}\n"
            f"**Kabuuang babala:** {count}\n"
            "Pakisunod ang mga patakaran ng server.",
            delete_after=12
        )
    except discord.Forbidden:
        pass

async def delete_and_warn(message, reason):
    try:
        await message.delete()
    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
        pass
    await send_warning_notice(message, reason)

def is_promotion(content):
    low = content.lower()
    return any(term in low for term in PROMO_WORDS)

async def automatic_moderation(message):
    if not message.guild or message.author.bot:
        return False

    # Walang exemption ang roles sa links at bad words.
    # Server owner lang ang exempted sa promotion rule.
    content = message.content or ""

    if URL_RE.search(content):
        await delete_and_warn(message, "Pagbabahagi ng hindi pinahihintulutang link")
        return True

    if contains_bad_word(content):
        await delete_and_warn(message, "Paggamit ng mura o nakasasakit na salita")
        return True

    if is_promotion(content) and not is_owner(message.author):
        await delete_and_warn(message, "Hindi pinahihintulutang promotion o advertisement")
        return True

    # Tatlong magkakaparehong sunod-sunod na mensahe sa loob ng 30 segundo.
    now = time.monotonic()
    key = (message.guild.id, message.author.id, message.channel.id)
    normalized = normalize_text(content)
    if normalized:
        items = spam_cache[key]
        items.append((normalized, now, message))
        while items and now - items[0][1] > 30:
            items.popleft()

        if len(items) == 3 and len({entry[0] for entry in items}) == 1:
            last_warn = spam_warned_until.get(key, 0)
            if now >= last_warn:
                spam_warned_until[key] = now + 60
                for _, _, spam_message in list(items):
                    try:
                        await spam_message.delete()
                    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                        pass
                items.clear()
                count = add_warning(
                    message.guild.id, message.author.id,
                    bot.user.id if bot.user else 0,
                    "Pagpapadala ng 3 magkakaparehong mensahe (spam)"
                )
                try:
                    await message.channel.send(
                        f"⚠️ {message.author.mention}, binura ang magkakaparehong mensahe mo.\n"
                        f"**Dahilan:** Spam (3 magkakaparehong mensahe)\n"
                        f"**Kabuuang babala:** {count}",
                        delete_after=12
                    )
                except discord.Forbidden:
                    pass
                return True

    return False

# ---------------- AI-STYLE TAGALOG ASSISTANT ----------------

def find_help_channel(guild, keywords):
    for channel in guild.text_channels:
        name = channel.name.lower().replace("-", " ").replace("_", " ")
        if any(word in name for word in keywords):
            return channel
    return None

def assistant_answer(message):
    text = message.lower().strip()
    guild = bot.guilds[0] if bot.guilds else None

    if any(word in text for word in ["larp", "website", "web site", "site", "link"]):
        channel = find_help_channel(
            message.guild,
            ["larp", "website", "web", "link", "information", "info", "resource"]
        )
        if channel:
            return f"Makikita mo ang impormasyon tungkol diyan sa {channel.mention}. Tingnan mo ang mga naka-pin na mensahe roon."
        return "Hindi ko pa alam kung saang channel nakalagay ang LARP website. Pakisabi sa server owner kung anong channel ang dapat kong ituro."

    if any(word in text for word in ["rules", "patakaran", "alituntunin"]):
        channel = find_help_channel(message.guild, ["rules", "patakaran"])
        if channel:
            return f"Basahin ang mga patakaran dito: {channel.mention}."
        return "Paki-check ang channel na may pangalan na #rules o magtanong sa moderator."

    if any(word in text for word in ["help", "tulong", "paano"]):
        return "Nandito ako para tumulong! Sabihin mo kung anong hinahanap mo, halimbawa: LARP website, rules, o kung saang channel magpo-post."

    return "Nandito ang SZ Agent para tumulong. Subukan mong itanong kung saan makikita ang LARP website, rules, o tamang channel."

async def assistant_reply(message, question):
    now = time.monotonic()
    key = (message.guild.id, message.author.id)
    normalized = normalize_text(question)

    previous = recent_questions.get(key)
    if previous and previous[0] == normalized and now - previous[1] < 300:
        answer = "Ulit-ulit ka, tanga yarn? 😂 Nasagot ko na nga eh! Balikan mo muna sa taas."
    else:
        answer = assistant_answer(question)

    recent_questions[key] = (normalized, now)
    await message.reply(answer, mention_author=False)

# ---------------- HELP EMBED ----------------

def make_help_embed():
    embed = discord.Embed(
        title="📘 SZ AGENT — COMMAND CENTER",
        description="Mga command at tulong sa Tagalog. I-mention ang bot o gamitin ang slash commands.",
        color=discord.Color.blurple()
    )
    embed.add_field(
        name="🤖 AI Assistant",
        value="`@SZ Agent help`\n`@SZ Agent commands`\n`@SZ Agent [tanong mo]`",
        inline=False
    )
    embed.add_field(
        name="🛡️ Moderation",
        value="`/warn` · `/warnings` · `/secondchance`\n`/kick` · `/ban` · `/timeout` · `/untimeout`\n`/clear`",
        inline=False
    )
    embed.add_field(
        name="🔒 Channel Control",
        value="`/lock` · `/unlock`",
        inline=False
    )
    embed.add_field(
        name="🎭 Role Control",
        value="`/addrole` · `/removerole`",
        inline=False
    )
    embed.add_field(
        name="🖼️ Image Permissions (Owner lang)",
        value="`@SZ Agent allow images @member`\n"
              "`@SZ Agent deny images @member`\n"
              "`@SZ Agent disable images`\n"
              "`@SZ Agent enable images`",
        inline=False
    )
    embed.add_field(
        name="👑 Owner Commands",
        value="`@SZ Agent kickbot @bot`\n"
              "`@SZ Agent allow images @member`\n"
              "`@SZ Agent deny images @member`\n"
              "`@SZ Agent disable images`\n"
              "`@SZ Agent enable images`",
        inline=False
    )
    embed.add_field(
        name="⚠️ Automatic Protection",
        value="Awtomatikong nagtatanggal at nagwa-warning sa detected na mura, links, promotion, at 3 magkakaparehong mensahe.",
        inline=False
    )
    embed.set_footer(text="SZ Agent • Sundin ang mga patakaran ng server")
    return embed

# ---------------- EVENTS ----------------

@bot.event
async def on_ready():
    print(f"SZ Agent online: {bot.user}")
    try:
        synced = await bot.tree.sync()
        print(f"Matagumpay na na-sync ang {len(synced)} slash commands.")
    except Exception as error:
        print(f"May error sa pag-sync ng commands: {error}")

@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    if await automatic_moderation(message):
        return

    if bot.user not in message.mentions:
        return

    # Tanggalin ang aktuwal na bot mention sa text.
    content = re.sub(r"<@!?%s>" % bot.user.id, "", message.content).strip()
    if not content:
        await message.reply("Nandito ako! I-type ang `help` para makita ang mga puwede kong gawin.")
        return

    parts = content.split()
    command = parts[0].lower()
    lower = content.lower()

    # Public help / assistant: puwedeng gamitin ng lahat.
    if command in ("help", "commands"):
        await message.reply(embed=make_help_embed())
        return

    if command == "ping":
        await message.reply("Pong! Online ang SZ Agent. ✅")
        return

    # Owner-only image controls and bot kick.
    if command in ("allow", "deny") and len(parts) >= 3 and parts[1].lower() == "images":
        if not is_owner(message.author):
            return await message.reply("Owner lang ang puwedeng magbago ng image access.")
        if len(message.mentions) < 2:
            return await message.reply("Gamitin: `@SZ Agent allow images @member`")
        target = message.mentions[1]
        overwrite = message.channel.overwrites_for(target)
        overwrite.attach_files = command == "allow"
        try:
            await message.channel.set_permissions(target, overwrite=overwrite)
            state = "pinayagan nang magpadala ng larawan" if command == "allow" else "hindi na pinapayagang magpadala ng larawan"
            await message.reply(f"{target.mention} ay {state} sa channel na ito.")
        except discord.Forbidden:
            await message.reply("Wala akong permission na baguhin ang channel permissions.")
        return

    if command in ("disable", "enable") and len(parts) >= 2 and parts[1].lower() == "images":
        if not is_owner(message.author):
            return await message.reply("Owner lang ang puwedeng magbago ng image access.")
        overwrite = message.channel.overwrites_for(message.guild.default_role)
        overwrite.attach_files = False if command == "disable" else None
        try:
            await message.channel.set_permissions(message.guild.default_role, overwrite=overwrite)
            # Ang explicit allow sa isang member ay nananatili kahit naka-disable sa @everyone.
            await message.reply(
                "Naka-off na ang pagpapadala ng larawan para sa normal members sa channel na ito."
                if command == "disable"
                else "Naibalik na ang default image permission sa channel na ito."
            )
        except discord.Forbidden:
            await message.reply("Wala akong permission na baguhin ang channel permissions.")
        return

    if command == "kickbot":
        if not is_owner(message.author):
            return await message.reply("Server owner lang ang puwedeng magpaalis ng bot.")
        if len(message.mentions) < 2:
            return await message.reply("Gamitin: `@SZ Agent kickbot @bot`")
        target = message.mentions[1]
        if not target.bot:
            return await message.reply("Bot account lang ang puwedeng alisin gamit ang command na ito.")
        if not can_manage_target(message.guild, message.author, target):
            return await message.reply("Hindi ko maaalis ang bot na iyon dahil sa role hierarchy.")
        try:
            await target.kick(reason=f"Hiniling ng server owner na si {message.author}")
            await message.reply(f"Naalis na ang bot na {target.mention}.")
        except discord.Forbidden:
            await message.reply("Wala akong Kick Members permission o mas mataas ang role ng target bot.")
        return

    # Moderation commands: moderator/admin only.
    if not is_moderator(message.author):
        await assistant_reply(message, content)
        return

    if command == "warn":
        if len(message.mentions) < 2:
            return await message.reply("Gamitin: `@SZ Agent warn @member dahilan`")
        target = message.mentions[1]
        reason = " ".join(parts[2:]) or "Walang ibinigay na dahilan"
        count = add_warning(message.guild.id, target.id, message.author.id, reason)
        await message.reply(f"Na-warningan si {target.mention}.\n**Dahilan:** {reason}\n**Kabuuang babala:** {count}")

    elif command == "warnings":
        if len(message.mentions) < 2:
            return await message.reply("Gamitin: `@SZ Agent warnings @member`")
        target = message.mentions[1]
        rows = get_warning_reasons(message.guild.id, target.id)
        if not rows:
            return await message.reply(f"Walang warning si {target.mention}.")
        details = "\n".join(f"• {reason} — {created}" for reason, created in rows)
        await message.reply(f"**Babala ni {target.display_name}: {get_warning_count(message.guild.id, target.id)}**\n{details}")

    elif command == "secondchance":
        if len(message.mentions) < 2:
            return await message.reply("Gamitin: `@SZ Agent secondchance @member`")
        target = message.mentions[1]
        clear_warnings(message.guild.id, target.id)
        await message.reply(f"Na-clear na ang warnings ni {target.mention}.")

    elif command == "clear":
        if not message.author.guild_permissions.manage_messages:
            return await message.reply("Kailangan mo ng Manage Messages permission.")
        if len(parts) < 2 or not parts[1].isdigit():
            return await message.reply("Gamitin: `@SZ Agent clear 10`")
        amount = min(int(parts[1]), 100)
        deleted = await message.channel.purge(limit=amount + 1)
        await message.channel.send(f"Na-delete ang {max(0, len(deleted)-1)} mensahe.", delete_after=5)

    elif command in ("kick", "ban", "timeout", "untimeout"):
        if len(message.mentions) < 2:
            return await message.reply(f"Gamitin: `@SZ Agent {command} @member`")
        target = message.mentions[1]
        if not can_manage_target(message.guild, message.author, target):
            return await message.reply("Hindi puwedeng i-moderate ang member na iyon dahil sa role hierarchy.")
        try:
            if command == "kick":
                if not message.author.guild_permissions.kick_members:
                    return await message.reply("Kailangan mo ng Kick Members permission.")
                await target.kick(reason=f"By {message.author}")
                await message.reply(f"Na-kick si {target}.")
            elif command == "ban":
                if not message.author.guild_permissions.ban_members:
                    return await message.reply("Kailangan mo ng Ban Members permission.")
                await target.ban(reason=f"By {message.author}")
                await message.reply(f"Na-ban si {target}.")
            elif command == "timeout":
                if not message.author.guild_permissions.moderate_members:
                    return await message.reply("Kailangan mo ng Moderate Members permission.")
                await target.timeout(timedelta(minutes=10), reason=f"By {message.author}")
                await message.reply(f"Na-timeout si {target.mention} nang 10 minuto.")
            else:
                if not message.author.guild_permissions.moderate_members:
                    return await message.reply("Kailangan mo ng Moderate Members permission.")
                await target.timeout(None, reason=f"By {message.author}")
                await message.reply(f"Inalis ang timeout ni {target.mention}.")
        except discord.Forbidden:
            await message.reply("Hindi ito nagawa. Tingnan ang bot permissions at role hierarchy.")

    elif command in ("lock", "unlock"):
        if not message.author.guild_permissions.manage_channels:
            return await message.reply("Kailangan mo ng Manage Channels permission.")
        overwrite = message.channel.overwrites_for(message.guild.default_role)
        overwrite.send_messages = False if command == "lock" else None
        await message.channel.set_permissions(message.guild.default_role, overwrite=overwrite)
        await message.reply("Naka-lock na ang channel." if command == "lock" else "Na-unlock na ang channel.")

    elif command in ("addrole", "removerole"):
        if len(message.mentions) < 2 or not message.role_mentions:
            return await message.reply(f"Gamitin: `@SZ Agent {command} @member @role`")
        if not message.author.guild_permissions.manage_roles:
            return await message.reply("Kailangan mo ng Manage Roles permission.")
        target = message.mentions[1]
        role = message.role_mentions[0]
        if role >= message.guild.me.top_role or (not is_owner(message.author) and role >= message.author.top_role):
            return await message.reply("Hindi puwedeng baguhin ang role na iyon dahil sa role hierarchy.")
        if command == "addrole":
            await target.add_roles(role)
            await message.reply(f"Naibigay ang role na {role.name} kay {target.mention}.")
        else:
            await target.remove_roles(role)
            await message.reply(f"Naalis ang role na {role.name} kay {target.mention}.")

    else:
        await assistant_reply(message, content)

# ---------------- SLASH COMMANDS ----------------

async def send_reply(interaction, content, ephemeral=True):
    if interaction.response.is_done():
        await interaction.followup.send(content, ephemeral=ephemeral)
    else:
        await interaction.response.send_message(content, ephemeral=ephemeral)

@bot.tree.command(name="help", description="Ipakita ang lahat ng SZ Agent commands")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(embed=make_help_embed(), ephemeral=True)

@bot.tree.command(name="ping", description="Tingnan kung online ang bot")
async def ping(interaction: discord.Interaction):
    await send_reply(interaction, "Pong! Online ang SZ Agent. ✅", False)

@bot.tree.command(name="warn", description="Bigyan ng warning ang member")
@app_commands.describe(member="Member na bibigyan ng warning", reason="Dahilan ng warning")
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str = "Walang ibinigay na dahilan"):
    if not is_moderator(interaction.user):
        return await send_reply(interaction, "Hindi ka awtorisadong gumamit nito.")
    count = add_warning(interaction.guild.id, member.id, interaction.user.id, reason)
    await send_reply(interaction, f"Na-warningan si {member.mention}.\n**Dahilan:** {reason}\n**Kabuuang babala:** {count}")

@bot.tree.command(name="warnings", description="Tingnan ang warnings ng member")
async def warnings(interaction: discord.Interaction, member: discord.Member):
    if not is_moderator(interaction.user):
        return await send_reply(interaction, "Hindi ka awtorisadong gumamit nito.")
    rows = get_warning_reasons(interaction.guild.id, member.id)
    if not rows:
        return await send_reply(interaction, f"Walang warning si {member.mention}.")
    details = "\n".join(f"• {reason} — {created}" for reason, created in rows)
    await send_reply(interaction, f"**Warnings ni {member.display_name}: {get_warning_count(interaction.guild.id, member.id)}**\n{details}")

@bot.tree.command(name="secondchance", description="I-clear ang warnings ng member")
async def secondchance(interaction: discord.Interaction, member: discord.Member):
    if not is_moderator(interaction.user):
        return await send_reply(interaction, "Hindi ka awtorisadong gumamit nito.")
    clear_warnings(interaction.guild.id, member.id)
    await send_reply(interaction, f"Na-clear na ang warnings ni {member.mention}.")

@bot.tree.command(name="clear", description="Mag-delete ng mga mensahe")
@app_commands.describe(amount="Bilang ng mensaheng buburahin (1 hanggang 100)")
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    if not interaction.user.guild_permissions.manage_messages:
        return await send_reply(interaction, "Kailangan mo ng Manage Messages permission.")
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"Na-delete ang {len(deleted)} mensahe.", ephemeral=True)

@bot.tree.command(name="kick", description="I-kick ang isang member")
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "Walang ibinigay na dahilan"):
    if not interaction.user.guild_permissions.kick_members or not can_manage_target(interaction.guild, interaction.user, member):
        return await send_reply(interaction, "Hindi ka awtorisado o may problema sa role hierarchy.")
    await member.kick(reason=reason)
    await send_reply(interaction, f"Na-kick si {member}.")

@bot.tree.command(name="ban", description="I-ban ang isang member")
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "Walang ibinigay na dahilan"):
    if not interaction.user.guild_permissions.ban_members or not can_manage_target(interaction.guild, interaction.user, member):
        return await send_reply(interaction, "Hindi ka awtorisado o may problema sa role hierarchy.")
    await member.ban(reason=reason)
    await send_reply(interaction, f"Na-ban si {member}.")

@bot.tree.command(name="timeout", description="I-timeout ang isang member")
async def timeout(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 40320]):
    if not interaction.user.guild_permissions.moderate_members or not can_manage_target(interaction.guild, interaction.user, member):
        return await send_reply(interaction, "Hindi ka awtorisado o may problema sa role hierarchy.")
    await member.timeout(timedelta(minutes=minutes))
    await send_reply(interaction, f"Na-timeout si {member.mention} nang {minutes} minuto.")

@bot.tree.command(name="untimeout", description="Alisin ang timeout ng member")
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    if not interaction.user.guild_permissions.moderate_members or not can_manage_target(interaction.guild, interaction.user, member):
        return await send_reply(interaction, "Hindi ka awtorisado o may problema sa role hierarchy.")
    await member.timeout(None)
    await send_reply(interaction, f"Inalis ang timeout ni {member.mention}.")

@bot.tree.command(name="lock", description="I-lock ang kasalukuyang channel")
async def lock(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_channels:
        return await send_reply(interaction, "Kailangan mo ng Manage Channels permission.")
    overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = False
    await interaction.channel.set_permissions(interaction.guild.default_role, overwrite=overwrite)
    await send_reply(interaction, "Naka-lock na ang channel.")

@bot.tree.command(name="unlock", description="I-unlock ang kasalukuyang channel")
async def unlock(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_channels:
        return await send_reply(interaction, "Kailangan mo ng Manage Channels permission.")
    overwrite = interaction.channel.overwrites_for(interaction.guild.default_role)
    overwrite.send_messages = None
    await interaction.channel.set_permissions(interaction.guild.default_role, overwrite=overwrite)
    await send_reply(interaction, "Na-unlock na ang channel.")

@bot.tree.command(name="addrole", description="Magbigay ng role sa member")
async def addrole(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    if not interaction.user.guild_permissions.manage_roles:
        return await send_reply(interaction, "Kailangan mo ng Manage Roles permission.")
    if role >= interaction.guild.me.top_role or (not is_owner(interaction.user) and role >= interaction.user.top_role):
        return await send_reply(interaction, "Hindi puwedeng baguhin ang role na iyon dahil sa role hierarchy.")
    await member.add_roles(role)
    await send_reply(interaction, f"Naibigay ang {role.name} kay {member.mention}.")

@bot.tree.command(name="removerole", description="Alisin ang role sa member")
async def removerole(interaction: discord.Interaction, member: discord.Member, role: discord.Role):
    if not interaction.user.guild_permissions.manage_roles:
        return await send_reply(interaction, "Kailangan mo ng Manage Roles permission.")
    if role >= interaction.guild.me.top_role or (not is_owner(interaction.user) and role >= interaction.user.top_role):
        return await send_reply(interaction, "Hindi puwedeng baguhin ang role na iyon dahil sa role hierarchy.")
    await member.remove_roles(role)
    await send_reply(interaction, f"Naalis ang {role.name} kay {member.mention}.")

bot.run(TOKEN)
